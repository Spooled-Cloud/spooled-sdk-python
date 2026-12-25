"""What all realtime clients share: filters, back-off, decoding, and one owner per connection."""

from __future__ import annotations

import codecs
import contextlib
import inspect
import json
import logging
import random
import socket
import ssl
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from typing import Any, Protocol

import httpx

from spooled.errors import (
    CircuitBreakerOpenError,
    SpooledError,
    create_error_from_response,
    is_foreign_answer,
)
from spooled.realtime.events import (
    RealtimeEvent,
    SubscribeCommand,
    UnsubscribeCommand,
)
from spooled.utils.threads import start_thread

logger = logging.getLogger(__name__)

# A connection that the server accepts and closes at once is no healthy session.
# It counts as a failed attempt until it has stayed up this long, the same rule as
# the Go client. An event is no proof: the API greets every WebSocket with a ping.
STABLE_CONNECTION_SECONDS = 10.0

# After so much silence a sync WebSocket asks the server for a sign of life, and so
# long it waits for one. The API sends a ping event every 30 seconds.
QUIET_SECONDS = 40.0
PONG_SECONDS = 20.0

# How long a WebSocket waits for the server's goodbye. One that vanished sends none.
CLOSE_SECONDS = 3.0

# How long disconnect() waits for the reader. It only takes that long when a
# handshake is on the wire; the reader then ends by itself.
_JOIN_SECONDS = 1.0


def backoff(failures: int, delay: float, max_delay: float) -> float:
    """Seconds to wait after the ``failures``-th failure in a row, with up to 25 % jitter."""
    pause = min(delay * 2 ** min(failures - 1, 30), max_delay)
    return pause + pause * 0.25 * random.random()


def is_final(error: BaseException) -> bool:
    """Every further try would end the same way.

    The API refused the token or the subscription, the address is wrong, or a
    package is missing. A page of something in front of the API is an outage.
    """
    if isinstance(error, CircuitBreakerOpenError):
        return False  # the client's own pause after an outage; it ends by itself
    if isinstance(error, SpooledError):
        return not error.is_retryable() and not is_foreign_answer(error)
    if isinstance(error, ssl.SSLError):
        return False  # a certificate can be renewed; its error is a ValueError, too
    return (
        isinstance(
            error,
            (ImportError, TypeError, ValueError, httpx.InvalidURL, httpx.UnsupportedProtocol),
        )
        or type(error).__name__ == "InvalidURI"  # websockets, which may not be installed
    )


def refusal(error: Exception) -> Exception:
    """The typed error for a WebSocket handshake that the server answered with a status."""
    # websockets.exceptions.InvalidStatus has the response, InvalidStatusCode (the
    # asyncio client before version 14) only the status.
    response = getattr(error, "response", None)
    status = getattr(error if response is None else response, "status_code", None)
    if not isinstance(status, int):
        return error
    # The asyncio client before version 14 does not keep the body.
    headers = getattr(error if response is None else response, "headers", None)
    try:
        body = json.loads(getattr(response, "body", None) or b"")
    except Exception:
        body = f"The server refused the WebSocket with HTTP {status}"
    typed = create_error_from_response(status, body, headers=headers)

    # Also an instance of the class that ``websockets`` raised, with its
    # attributes: programs written for the older clients catch that one.
    kind = type(typed)
    both: Any = type(
        kind.__name__, (kind, type(error)), {"__str__": lambda self: str(self.message)}
    )
    combined: SpooledError = both.__new__(both, typed.message)
    combined.__dict__.update({**vars(error), **vars(typed)})
    combined.__cause__ = error
    return combined


def entered(ws: Any) -> Any:
    """The connection of ``websockets.sync.client.connect()``, which wants a ``with`` block.

    Newer versions warn when its result is used directly. The connection outlives
    any block here, so it is entered by hand; ``close()`` is all that leaving does.
    """
    enter = getattr(type(ws), "__enter__", None)
    return ws if enter is None else enter(ws)


#: A fixed token, or a function that is asked for one before every connection.
Token = str | Callable[[], str]
#: The same for the async clients, whose function may be ``async def``.
AsyncToken = str | Callable[[], str | Awaitable[str]]


def current_token(token: AsyncToken) -> str:
    """The token for the next connection."""
    value = token() if callable(token) else token
    if isinstance(value, str):
        return value
    if inspect.iscoroutine(value):
        value.close()
    raise TypeError("the token function of a sync client must return a string")


async def current_token_async(token: AsyncToken) -> str:
    """The token for the next connection of an async client."""
    value = token() if callable(token) else token
    return value if isinstance(value, str) else await value


def without_token(url: str) -> str:
    """A WebSocket URL for logs."""
    return url.split("?", 1)[0]


def debug_hook(debug: Callable[[str, Any], None] | None) -> Callable[[str, Any], None]:
    """The debug function of the options. One that fails must not end a connection."""

    def call(message: str, data: Any) -> None:
        if debug is not None:
            with contextlib.suppress(Exception):
                debug(message, data)

    return call


def gave_up_event(error: Exception) -> RealtimeEvent:
    """The ``error`` event for the reason why a client has stopped reconnecting."""
    return RealtimeEvent(
        type="error",
        data={
            "message": str(error),
            "code": getattr(error, "code", None),
            "status_code": getattr(error, "status_code", None),
        },
        timestamp=datetime.now(timezone.utc),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Filters
# ─────────────────────────────────────────────────────────────────────────────


class Filter(Protocol):
    """``SubscriptionFilter`` of either client. Its fields are ANDed."""

    queue: str | None
    job_id: str | None


def filter_id(item: Filter) -> str:
    return json.dumps({"queue": item.queue, "job_id": item.job_id}, sort_keys=True)


class Filters:
    """The subscriptions of one client. Several are ORed.

    The client applies them too, because the server does not always: before the
    first ``subscribe`` has arrived it sends everything, servers up to 0.1.131 do
    so again once the last filter is gone, and an SSE stream takes one filter.
    """

    def __init__(self, items: dict[str, Any]) -> None:
        self.items = items
        # Once something was subscribed to, an empty list means "nothing".
        self._was_used = False

    def add(self, item: Filter) -> bool:
        key = filter_id(item)
        self._was_used = True
        if key in self.items:
            return False
        self.items[key] = item
        return True

    def remove(self, item: Filter) -> bool:
        return self.items.pop(filter_id(item), None) is not None

    def clear(self) -> None:
        self.items.clear()
        self._was_used = False

    def lost_with(self, item: Filter) -> list[Any]:
        """Filters that the server drops together with ``item``.

        A field that an ``unsubscribe`` omits is a wildcard to the server.
        """
        return [
            other
            for other in list(self.items.values())
            if item.queue in (None, "", other.queue) and item.job_id in (None, "", other.job_id)
        ]

    def match(self, event: RealtimeEvent) -> bool:
        """Whether to deliver ``event``: all but what belongs to another queue or job."""
        items = list(self.items.values())
        # A ping belongs to the connection. Programs take it as a sign of life.
        if event.type in ("error", "ping") or not (items or self._was_used):
            return True
        data = event.data if isinstance(event.data, dict) else {}
        queue = data.get("queue_name")
        job_id = data.get("job_id") or data.get("current_job_id")
        for item in items:
            if item.queue and queue not in (None, item.queue):
                continue
            if item.job_id and job_id != item.job_id and (job_id or queue):
                continue
            return True
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Decoding
# ─────────────────────────────────────────────────────────────────────────────


def event_from_frame(message: str | bytes) -> RealtimeEvent | None:
    """A WebSocket frame ``{"type": "<PascalCase>", "data": {...}}`` as an event.

    The backend sends no command acks. What is not a known event is dropped.
    """
    try:
        frame = json.loads(message)
    except ValueError:
        return None
    if not isinstance(frame, dict):
        return None
    return RealtimeEvent.from_server_event(
        str(frame.get("type", "")), frame.get("data", {}), timestamp=frame.get("timestamp")
    )


def event_from_sse(event_type: str, data: str) -> RealtimeEvent | None:
    """A server-sent event as an event.

    The backend serializes each event adjacently-tagged as
    ``{"type": "<PascalCase>", "data": {...}}`` in the SSE ``data:`` field, so
    unwrap that envelope and deliver the inner fields verbatim, preferring the
    PascalCase type over the (dotted) SSE ``event:`` name.
    """
    try:
        payload = json.loads(data)
    except ValueError:
        return None
    server_type = event_type or "message"
    if isinstance(payload, dict) and "type" in payload and isinstance(payload.get("data"), dict):
        server_type = str(payload["type"])
        payload = payload["data"]
    timestamp = payload.get("timestamp") if isinstance(payload, dict) else None
    return RealtimeEvent.from_server_event(server_type, payload, timestamp=timestamp)


class SseDecoder:
    """Splits an event stream into ``(event, data)`` pairs.

    Only CR, LF and CRLF end a line there. ``str.splitlines()``, and with it
    ``httpx``'s ``iter_lines()``, also splits at U+2028, U+2029 and U+0085, which
    the server sends raw inside JSON strings.
    """

    def __init__(self) -> None:
        self._text = codecs.getincrementaldecoder("utf-8")("replace")
        self._rest = ""
        self._event = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> Iterator[tuple[str, str]]:
        text = self._rest + self._text.decode(chunk)
        # A CR at the end may be the first half of a CRLF.
        held = "\r" if text.endswith("\r") else ""
        lines = text[: len(text) - len(held)].replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self._rest = lines.pop() + held
        for line in lines:
            if not line:
                if self._data:
                    yield self._event, "\n".join(self._data)
                self._event, self._data = "", []
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                self._event = value
            elif field == "data":
                self._data.append(value)


def end_stream(response: httpx.Response) -> None:
    """End a streamed response from any thread.

    Closing it does not wake a thread that waits in ``recv()``; shutting the
    socket down does. The reader then closes the response.
    """
    stream = response.extensions.get("network_stream")
    sock = stream.get_extra_info("socket") if stream is not None else None
    if isinstance(sock, socket.socket):
        with contextlib.suppress(OSError):
            # Not SSLSocket.shutdown(): that drops the TLS state under the reader.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        return
    with contextlib.suppress(Exception):
        response.close()


# ─────────────────────────────────────────────────────────────────────────────
# Links: one open connection
# ─────────────────────────────────────────────────────────────────────────────


class Link(Protocol):
    """One open connection of a sync client."""

    #: The server ended the stream because there is nothing more to come.
    finished: bool

    def events(self) -> Iterator[RealtimeEvent]:
        """Yield events until the connection ends (return) or breaks (raise)."""

    def close(self) -> None:
        """End the connection from any thread, and with it ``events()``."""


class WebSocketLink:
    """An open WebSocket and the filters the server knows about."""

    finished = False

    def __init__(self, ws: Any, filters: Filters) -> None:
        self._ws = ws
        self._filters = filters
        self._known: set[str] = set()
        self._lock = threading.Lock()

    def events(self) -> Iterator[RealtimeEvent]:
        heard_at = time.monotonic()
        pong: threading.Event | None = None
        while True:
            try:
                message = self._ws.recv(timeout=1.0)
            except TimeoutError:
                # The sync client of ``websockets`` looks for this itself only
                # from version 15 on.
                quiet = time.monotonic() - heard_at
                if pong is None:
                    if quiet > QUIET_SECONDS:
                        heard_at = time.monotonic()
                        pong = self._ws.ping()
                elif pong.is_set():
                    heard_at, pong = time.monotonic(), None
                elif quiet > PONG_SECONDS:
                    raise ConnectionError("The server does not answer any more") from None
                continue
            heard_at, pong = time.monotonic(), None
            event = event_from_frame(message)
            if event is not None:
                yield event

    def send(self, command: Any) -> None:
        self._ws.send(json.dumps(command.to_dict()))

    def subscribe(self) -> None:
        """Send the filters that the server does not know yet."""
        with self._lock:
            for key, item in list(self._filters.items.items()):
                if key not in self._known:
                    self.send(SubscribeCommand(queue=item.queue, job_id=item.job_id))
                    self._known.add(key)

    def unsubscribe(self, item: Filter) -> None:
        with self._lock:
            self.send(UnsubscribeCommand(queue=item.queue, job_id=item.job_id))
            self._known.discard(filter_id(item))
            self._known.difference_update(map(filter_id, self._filters.lost_with(item)))
        self.subscribe()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._ws.close()


# ─────────────────────────────────────────────────────────────────────────────
# Connection: from connect() to disconnect()
# ─────────────────────────────────────────────────────────────────────────────


class _Session:
    """The time from one ``connect()`` to its ``disconnect()``."""

    def __init__(self) -> None:
        self.closed = threading.Event()
        # Ends a back-off early.
        self.wake = threading.Event()
        # One attempt at a time.
        self.attempt = threading.Lock()
        self.link: Any = None
        self.thread: threading.Thread | None = None


class Connection:
    """Keeps a connection open from ``connect()`` to ``disconnect()``.

    A single thread reads and reconnects, and it belongs to one session: after
    ``disconnect()`` nothing of an old session can reach a new one.
    """

    def __init__(
        self,
        *,
        open_link: Callable[[], Any],
        update_filters: Callable[[], None],
        deliver: Callable[[RealtimeEvent], None],
        set_state: Callable[[str], None],
        gave_up: Callable[[Exception], None],
        debug: Callable[[str, Any], None],
        auto_reconnect: bool,
        retry_first: bool,
        max_attempts: int | None,
        delay: float,
        max_delay: float,
    ) -> None:
        self._open_link = open_link
        self._update_filters = update_filters
        self._deliver = deliver
        self._set_state = set_state
        self._gave_up = gave_up
        self._debug = debug
        self._retry_first = retry_first
        self._max_attempts = max_attempts if auto_reconnect else 0
        self._delay = delay
        self._max_delay = max_delay
        self._lock = threading.Lock()
        self._session: _Session | None = None
        #: Why the last session ended by itself; None after a normal end.
        self.failure: Exception | None = None

    @property
    def active(self) -> bool:
        """Connected, or going to be: neither disconnected nor given up."""
        return self._session is not None

    @property
    def link(self) -> Any:
        """The open link, or None."""
        session = self._session
        return session.link if session is not None else None

    def connect(self) -> None:
        """Connect now; raises when this attempt fails.

        That ends the session, too. With ``retry_first`` it goes on trying in the
        background instead, unless the API refused it for good.
        """
        with self._lock:
            session = self._session
            is_new = session is None
            if session is None:
                session = self._session = _Session()
                self.failure = None
            elif session.link is not None or session.thread is threading.current_thread():
                return
        if is_new:
            self._notify(session, "connecting")
        error: Exception | None = None
        try:
            self._try_to_connect(session)
        except Exception as e:
            error = e
        except BaseException:
            self.disconnect()
            raise
        if session.closed.is_set():
            raise error or ConnectionAbortedError("disconnect() was called while connecting")
        if is_new:
            if error is not None and (
                not self._retry_first or is_final(error) or self._max_attempts == 0
            ):
                self._end(session)
                raise error
            if error is not None:
                self._notify(session, "reconnecting")
            session.thread = threading.Thread(
                target=self._run, args=(session, error), name="spooled-realtime", daemon=True
            )
            start_thread(session.thread)
        session.wake.set()
        if error is not None:
            raise error

    def disconnect(self) -> None:
        """End the session. No event is delivered once this has returned."""
        with self._lock:
            session, self._session = self._session, None
            link = None
            if session is not None:
                session.closed.set()
                session.wake.set()
                link = session.link
        try:
            # First, because closing may have to wait for the server.
            self._set_state("disconnected")
        finally:
            if link is not None:
                link.close()
        if session is not None and session.thread not in (None, threading.current_thread()):
            session.thread.join(_JOIN_SECONDS)  # type: ignore[union-attr]

    def replace_link(self) -> None:
        """Open another link and then drop the current one, so that nothing is missed between."""
        session = self._session
        if session is None or session.link is None:
            return  # the next attempt picks up what changed
        link = self._open_link()
        with self._lock:
            old = session.link
            if session.closed.is_set() or old is None:
                old = link
            else:
                session.link = link
        old.close()

    # ── the session's thread ──

    def _run(self, session: _Session, error: Exception | None) -> None:
        failures = 0
        while not session.closed.is_set():
            session.wake.clear()
            if session.closed.is_set():
                return  # disconnect() came just before the clear()
            link = session.link
            if link is None:
                failures += 1
                error = error or ConnectionError("The server closed the connection")
                spent = self._max_attempts is not None and failures > self._max_attempts
                if spent or is_final(error):
                    self._debug(f"Not reconnecting: {error}", None)
                    self._outlive(self._end, session, error)
                    return
                self._outlive(self._notify, session, "reconnecting")
                pause = backoff(failures, self._delay, self._max_delay)
                self._debug(f"Reconnect attempt {failures} in {pause:.1f}s: {error}", None)
                session.wake.wait(pause)
                try:
                    self._try_to_connect(session)
                except Exception as e:
                    error = e
                continue

            connected_at = time.monotonic()
            error = None
            try:
                for event in link.events():
                    if session.closed.is_set() or session.link is not link:
                        break
                    self._outlive(self._deliver, event)
                    if link.finished:
                        break
            except Exception as e:
                error = e
            link.close()
            with self._lock:
                if session.closed.is_set():
                    return
                if session.link is not link:
                    continue  # replaced: go on with the new one
                session.link = None
            if link.finished:
                self._debug("The stream is finished", None)
                self._outlive(self._end, session)
                return
            if time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                failures = 0

    def _try_to_connect(self, session: _Session) -> None:
        with session.attempt:
            if session.closed.is_set() or session.link is not None:
                return
            link: Any = self._open_link()
            with self._lock:
                if not session.closed.is_set():
                    session.link = link
            if session.closed.is_set():
                link.close()  # disconnect() came first
                return
            try:
                self._update_filters()  # subscribe() may have come in between
            except Exception:
                link.close()  # the reader notices, and the next link has them all
            if threading.current_thread() is session.thread:
                self._outlive(self._notify, session, "connected")
            else:
                self._notify(session, "connected")

    def _end(self, session: _Session, failure: Exception | None = None) -> None:
        with self._lock:
            if self._session is not session:
                return
            self._session = None
            self.failure = failure
            session.closed.set()
        try:
            self._set_state("disconnected")
        finally:
            if failure is not None:
                self._gave_up(failure)

    def _outlive(self, call: Callable[..., None], *args: Any) -> None:
        """Run what may reach a handler on the session's thread.

        A ``sys.exit()`` in a handler would end only this thread, and the client
        would look connected for ever.
        """
        try:
            call(*args)
        except BaseException as e:
            logger.error("A realtime handler raised %s", type(e).__name__, exc_info=e)

    def _notify(self, session: _Session, state: str) -> None:
        if self._session is session:
            self._set_state(state)

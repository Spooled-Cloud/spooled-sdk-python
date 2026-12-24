"""
Server-Sent Events (SSE) client for real-time events.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncGenerator, Callable, Generator
from enum import Enum
from typing import Any
from urllib.parse import quote

import httpx

from spooled.errors import SpooledError
from spooled.realtime._core import (
    AsyncToken,
    SseDecoder,
    Token,
    backoff,
    current_token,
    current_token_async,
    end_stream,
    event_from_sse,
    is_final,
)
from spooled.realtime.events import RealtimeEvent, RealtimeEventType
from spooled.utils.http import _error_for
from spooled.utils.path import id_segment

# Deprecated, always true: server-sent events need no extra package.
HAS_SSE = True

# SSE streams are quiet between events, so httpx's default 5 s read timeout tore
# down healthy connections (and dropped events published in the reconnect gap).
# The server sends a keep-alive comment every 15 s (org streams also a health event
# every 10 s), so 60 s of silence means the connection is dead; connect/write/pool
# keep short timeouts.
SSE_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)

# Job statuses after which the server closes /events/jobs/{id}.
TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "deadletter", "cancelled"})


def closes_job_stream(event: RealtimeEvent) -> bool:
    """Whether the server ends a job stream right after sending ``event``.

    ``/events/jobs/{id}`` is closed by the server after the job reaches a terminal
    status (and after an ``error`` such as "Job not found"). Reconnecting would
    only replay that last event again, once per reconnect, forever.
    """
    if event.type == "error":
        return True
    data = event.data
    return (
        event.type == "job.status_changed"
        and isinstance(data, dict)
        and data.get("new_status") in TERMINAL_JOB_STATUSES
    )


def is_stream(response: httpx.Response) -> bool:
    """Whether the server opened the stream, instead of refusing it or showing a page."""
    return response.is_success and "text/html" not in response.headers.get("Content-Type", "")


def stream_error(response: httpx.Response) -> SpooledError:
    """Typed error for an answer that is no stream (its body is not read yet).

    A 401/403/404 of the API means the token or filter is wrong: the client must
    stop and say so instead of treating the JSON error body as an empty stream.
    """
    response.read()
    return _error_for(response)


async def stream_error_async(response: httpx.Response) -> SpooledError:
    """Async variant of :func:`stream_error`."""
    await response.aread()
    return _error_for(response)


# ─────────────────────────────────────────────────────────────────────────────
# Connection State
# ─────────────────────────────────────────────────────────────────────────────


class SSEConnectionState(str, Enum):
    """Connection state for SSE clients."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


# ─────────────────────────────────────────────────────────────────────────────
# Handler Types
# ─────────────────────────────────────────────────────────────────────────────

EventHandler = Callable[[dict[str, Any]], None]
GenericEventHandler = Callable[[RealtimeEvent], None]
StateChangeHandler = Callable[[SSEConnectionState], None]


def _stream_url(base_url: str, queue: str | None, job_id: str | None) -> str:
    """The SSE endpoint for a filter."""
    if job_id:
        return f"{base_url}/api/v1/events/jobs/{id_segment(job_id, 'job id')}"
    # A queue subscription uses /events?queue=: /events/queues/{name} carries
    # only queue.stats, so job events never arrived for a queue filter.
    # Requires API 0.1.114+.
    if queue:
        return f"{base_url}/api/v1/events?queue={quote(queue, safe='')}"
    return f"{base_url}/api/v1/events"


# Longest pause between two attempts to reconnect.
_MAX_RECONNECT_DELAY = 30.0


class SSEClient:
    """
    Server-Sent Events client for real-time events.

    Example:
        >>> # SSE for all events
        >>> sse = SSEClient(base_url="https://api.spooled.cloud", token="...")
        >>>
        >>> # Add event handlers
        >>> @sse.on("job.created")
        ... def on_job_created(data):
        ...     print(f"Job created: {data}")
        >>>
        >>> # Connect and iterate events
        >>> with sse:
        ...     for event in sse.events():
        ...         print(f"Event: {event.type}")
    """

    def __init__(
        self,
        base_url: str,
        token: Token,
        *,
        queue: str | None = None,
        job_id: str | None = None,
        auto_reconnect: bool = True,
        max_reconnect_attempts: int | None = None,
        reconnect_delay: float = 1.0,
        retry_first_connect: bool = False,
    ) -> None:
        """
        Initialize SSE client.

        Args:
            base_url: Base API URL
            token: Token for authentication, or a function that returns one. It is
                called before every connection attempt, so that a reconnect does
                not come with an expired JWT
            queue: Optional queue name to filter events
            job_id: Optional job ID to filter events
            auto_reconnect: Whether to auto-reconnect on disconnect
            max_reconnect_attempts: Failed attempts in a row after which the client
                gives up. By default it goes on until ``close()``
            reconnect_delay: Pause before the first reconnection attempt; it doubles
                with every failure, up to 30 seconds
            retry_first_connect: Let ``events()`` go on trying when the first attempt
                fails. Otherwise it raises then; only an open stream is reconnected
        """
        self._base_url = base_url
        self._token = token
        self._queue = queue
        self._job_id = job_id
        self._auto_reconnect = auto_reconnect
        self._max_reconnect_attempts = max_reconnect_attempts
        self._reconnect_delay = reconnect_delay
        self._retry_first_connect = retry_first_connect

        self._client: httpx.Client | None = None
        self._response: httpx.Response | None = None
        # Set by close(). Every connect() starts with a new one, so that nothing
        # of an old session can go on in a new one.
        self._closed = threading.Event()
        # The session (its ``_closed``) that has been connected at least once.
        self._opened: threading.Event | None = None
        # A thread waits for data in events().
        self._reading = False

        # State management
        self._state = SSEConnectionState.DISCONNECTED

        # Event handlers (matching Node.js API)
        self._event_handlers: dict[RealtimeEventType, list[EventHandler]] = {}
        self._all_events_handlers: list[GenericEventHandler] = []
        self._state_change_handlers: list[StateChangeHandler] = []
        self._lock = threading.Lock()

    @property
    def state(self) -> SSEConnectionState:
        """Get current connection state."""
        return self._state

    def get_state(self) -> SSEConnectionState:
        """Get current connection state (alias)."""
        return self._state

    # ─────────────────────────────────────────────────────────────────────────
    # Event Handlers (matching Node.js API)
    # ─────────────────────────────────────────────────────────────────────────

    def on(
        self,
        event_type: RealtimeEventType,
        handler: EventHandler | None = None,
    ) -> Callable[..., Any]:
        """
        Add an event listener for a specific event type.

        Can be used as a decorator or called directly.

        Example (decorator):
            >>> @sse.on("job.completed")
            ... def on_completed(data):
            ...     print(f"Job completed: {data}")

        Example (direct):
            >>> def handler(data):
            ...     print(data)
            >>> unsubscribe = sse.on("job.created", handler)
            >>> unsubscribe()  # Remove listener
        """

        def decorator(fn: EventHandler) -> EventHandler:
            with self._lock:
                if event_type not in self._event_handlers:
                    self._event_handlers[event_type] = []
                self._event_handlers[event_type].append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            # Return unsubscribe function
            return lambda: self.off(event_type, handler)
        return decorator

    def off(self, event_type: RealtimeEventType, handler: EventHandler) -> None:
        """
        Remove an event listener.

        Args:
            event_type: Event type to remove handler from
            handler: Handler function to remove
        """
        with self._lock:
            if event_type in self._event_handlers:
                with contextlib.suppress(ValueError):
                    self._event_handlers[event_type].remove(handler)

    def on_event(self, handler: GenericEventHandler) -> Callable[[], None]:
        """
        Add a listener for all events.

        Returns:
            Unsubscribe function

        Example:
            >>> unsubscribe = sse.on_event(lambda e: print(e.type))
            >>> unsubscribe()  # Remove listener
        """
        with self._lock:
            self._all_events_handlers.append(handler)
        return lambda: self._remove_all_events_handler(handler)

    def _remove_all_events_handler(self, handler: GenericEventHandler) -> None:
        """Remove all-events handler."""
        with self._lock:
            with contextlib.suppress(ValueError):
                self._all_events_handlers.remove(handler)

    def on_state_change(self, handler: StateChangeHandler | None = None) -> Callable[..., Any]:
        """
        Add a listener for connection state changes.

        Can be used as a decorator or called directly.

        Returns:
            Unsubscribe function (when called directly) or decorator

        Example:
            >>> @sse.on_state_change
            ... def on_state(state):
            ...     print(f"State: {state}")
        """

        def decorator(fn: StateChangeHandler) -> StateChangeHandler:
            with self._lock:
                self._state_change_handlers.append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return lambda: self._remove_state_change_handler(handler)
        return decorator

    def _remove_state_change_handler(self, handler: StateChangeHandler) -> None:
        """Remove state change handler."""
        with self._lock:
            with contextlib.suppress(ValueError):
                self._state_change_handlers.remove(handler)

    def _set_state(self, state: SSEConnectionState) -> None:
        """Update connection state and notify handlers."""
        if self._state != state:
            self._state = state
            for handler in list(self._state_change_handlers):
                with contextlib.suppress(Exception):
                    handler(state)

    def _emit_event(self, event: RealtimeEvent) -> None:
        """Emit event to handlers."""
        # Specific handlers
        with self._lock:
            handlers = list(self._event_handlers.get(event.type, []))
            all_handlers = list(self._all_events_handlers)

        for event_handler in handlers:
            with contextlib.suppress(Exception):
                event_handler(event.data)

        for generic_handler in all_handlers:
            with contextlib.suppress(Exception):
                generic_handler(event)

    # ─────────────────────────────────────────────────────────────────────────
    # Connection Management
    # ─────────────────────────────────────────────────────────────────────────

    def _build_url(self) -> str:
        """Build SSE endpoint URL."""
        return _stream_url(self._base_url, self._queue, self._job_id)

    def connect(self) -> None:
        """Connect to SSE stream; raises when that fails.

        :meth:`events` reconnects after a drop.

        Raises:
            AuthenticationError / AuthorizationError / NotFoundError: the server
                rejected the token or the subscription (non-2xx response).
        """
        if self._response is not None:
            return
        if self._closed.is_set():
            self._closed = threading.Event()
        self._set_state(SSEConnectionState.CONNECTING)
        try:
            self._open(self._closed)
        except BaseException:
            self._set_state(SSEConnectionState.DISCONNECTED)
            raise

    def _open(self, closed: threading.Event) -> None:
        """Open the stream once; a non-2xx response raises a typed error."""
        client = httpx.Client(timeout=SSE_TIMEOUT)
        try:
            # send(stream=True) keeps the response open until close(). Entering
            # client.stream(...) by hand dropped its context manager, which the
            # garbage collector then exited — closing the stream before any
            # event was read ("the stream has been closed").
            response = client.send(
                client.build_request(
                    "GET",
                    self._build_url(),
                    headers={
                        "Authorization": f"Bearer {current_token(self._token)}",
                        "Accept": "text/event-stream",
                    },
                ),
                stream=True,
            )
            # A 401/403/429 answers with a JSON error body. Parsed as a stream it
            # yields zero events and ends "cleanly", so a revoked token looked like
            # a healthy connection that kept reconnecting forever.
            if not is_stream(response):
                raise stream_error(response)
            if closed.is_set():
                raise ConnectionAbortedError("close() was called while connecting")
        except BaseException:
            client.close()
            raise
        self._client, self._response = client, response
        self._set_state(SSEConnectionState.CONNECTED)

    def _teardown(self, response: httpx.Response | None) -> None:
        """Drop ``response`` if it is still the current connection."""
        if response is None or self._response is not response:
            return
        client, self._client, self._response = self._client, None, None
        with contextlib.suppress(Exception):
            response.close()
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()

    def reconnect(
        self,
        *,
        queue: str | None = None,
        job_id: str | None = None,
    ) -> None:
        """
        Reconnect to the SSE stream, optionally with a new filter.

        Args:
            queue: Optional new queue filter
            job_id: Optional new job_id filter
        """
        self.close()

        # Update filter if provided
        if queue is not None:
            self._queue = queue
        if job_id is not None:
            self._job_id = job_id

        self.connect()

    def events(self) -> Generator[RealtimeEvent, None, None]:
        """
        Generator that yields events from the SSE stream.

        It connects first when that has not happened, and raises when that fails.
        From then on, with ``auto_reconnect`` (the default), it goes on over every
        drop, and when the server closes the stream (it does so every 30 minutes),
        until :meth:`close`. With ``retry_first_connect`` it goes on trying after a
        failed first attempt, too. A job stream (``job_id``) ends after the job's
        terminal status, as the server closes it there.

        Raises the reason when the API rejects the token or the subscription
        (401, 403, 404), or when ``max_reconnect_attempts`` attempts in a row
        have failed.

        Example:
            >>> for event in sse.events():
            ...     print(event)
        """
        if self._closed.is_set() and self._response is None:
            self._closed = threading.Event()
        closed = self._closed
        limit = self._max_reconnect_attempts if self._auto_reconnect else 0
        failures = 0

        while not closed.is_set():
            error: Exception | None = None
            response = self._response
            if response is None:
                try:
                    self._open(closed)
                    continue
                except Exception as e:
                    error = e
            else:
                self._opened = closed
                decoder = SseDecoder()
                try:
                    for chunk in self._chunks(response):
                        for name, data in decoder.feed(chunk):
                            event = event_from_sse(name, data)
                            if event is None:
                                continue
                            # A delivered event proves that the stream is healthy
                            # (a "connected" response alone proves nothing).
                            if event.type != "error":
                                failures = 0
                            self._emit_event(event)
                            yield event
                            if closed.is_set():
                                return
                            if self._job_id and closes_job_stream(event):
                                self.close()
                                return
                except Exception as e:
                    error = e
                self._teardown(response)

            if closed.is_set():
                return
            failures += 1
            may_go_on = self._opened is closed or self._retry_first_connect
            if (
                not may_go_on
                or (limit is not None and failures > limit)
                or (error is not None and is_final(error))
            ):
                self._set_state(SSEConnectionState.DISCONNECTED)
                if error is None:
                    return  # an orderly end, and no attempt is left
                raise error

            self._set_state(SSEConnectionState.RECONNECTING)
            pause = backoff(failures, self._reconnect_delay, _MAX_RECONNECT_DELAY)
            closed.wait(pause)

    def _chunks(self, response: httpx.Response) -> Generator[bytes, None, None]:
        chunks = response.iter_bytes()
        while True:
            self._reading = True
            try:
                chunk = next(chunks, None)
            finally:
                self._reading = False
            if chunk is None:
                return
            yield chunk

    def close(self) -> None:
        """Close the SSE connection; :meth:`events` ends, in whatever thread it runs."""
        self._closed.set()
        self._set_state(SSEConnectionState.DISCONNECTED)
        response = self._response
        if response is not None and self._reading:
            end_stream(response)  # wakes the reader, which then closes the rest
        else:
            self._teardown(response)

    def __enter__(self) -> SSEClient:
        try:
            self.connect()
        except Exception as e:
            if not self._retry_first_connect or is_final(e):
                raise
            # events() goes on trying.
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class AsyncSSEClient:
    """
    Async Server-Sent Events client for real-time events.

    Example:
        >>> async with AsyncSSEClient(base_url="...", token="...") as sse:
        ...     async for event in sse.events():
        ...         print(f"Event: {event.type}")
    """

    def __init__(
        self,
        base_url: str,
        token: AsyncToken,
        *,
        queue: str | None = None,
        job_id: str | None = None,
        auto_reconnect: bool = True,
        max_reconnect_attempts: int | None = None,
        reconnect_delay: float = 1.0,
        retry_first_connect: bool = False,
    ) -> None:
        """
        Initialize async SSE client.

        Args:
            base_url: Base API URL
            token: Token for authentication, or a function (also ``async def``) that
                returns one, such as ``client.get_jwt_token``. It is
                called before every connection attempt, so that a reconnect does
                not come with an expired JWT
            queue: Optional queue name to filter events
            job_id: Optional job ID to filter events
            auto_reconnect: Whether to auto-reconnect on disconnect
            max_reconnect_attempts: Failed attempts in a row after which the client
                gives up. By default it goes on until ``close()``
            reconnect_delay: Pause before the first reconnection attempt; it doubles
                with every failure, up to 30 seconds
            retry_first_connect: Let ``events()`` go on trying when the first attempt
                fails. Otherwise it raises then; only an open stream is reconnected
        """
        self._base_url = base_url
        self._token = token
        self._queue = queue
        self._job_id = job_id
        self._auto_reconnect = auto_reconnect
        self._max_reconnect_attempts = max_reconnect_attempts
        self._reconnect_delay = reconnect_delay
        self._retry_first_connect = retry_first_connect

        self._client: httpx.AsyncClient | None = None
        self._response: httpx.Response | None = None
        # Set by close(). Every connect() starts with a new one, so that nothing
        # of an old session can go on in a new one.
        self._closed = asyncio.Event()
        # The session (its ``_closed``) that has been connected at least once.
        self._opened: asyncio.Event | None = None

        # State management
        self._state = SSEConnectionState.DISCONNECTED

        # Event handlers (matching Node.js API)
        self._event_handlers: dict[RealtimeEventType, list[EventHandler]] = {}
        self._all_events_handlers: list[GenericEventHandler] = []
        self._state_change_handlers: list[StateChangeHandler] = []

    @property
    def state(self) -> SSEConnectionState:
        """Get current connection state."""
        return self._state

    def get_state(self) -> SSEConnectionState:
        """Get current connection state (alias)."""
        return self._state

    # ─────────────────────────────────────────────────────────────────────────
    # Event Handlers (matching Node.js API)
    # ─────────────────────────────────────────────────────────────────────────

    def on(
        self,
        event_type: RealtimeEventType,
        handler: EventHandler | None = None,
    ) -> Callable[..., Any]:
        """
        Add an event listener for a specific event type. It runs while :meth:`events`
        is iterated, which is what reads from the connection.

        Can be used as a decorator or called directly.

        Example (decorator):
            >>> @sse.on("job.completed")
            ... async def on_completed(data):
            ...     print(f"Job completed: {data}")

        Example (direct):
            >>> async def handler(data):
            ...     print(data)
            >>> unsubscribe = sse.on("job.created", handler)
            >>> unsubscribe()  # Remove listener
        """

        def decorator(fn: EventHandler) -> EventHandler:
            if event_type not in self._event_handlers:
                self._event_handlers[event_type] = []
            self._event_handlers[event_type].append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return lambda: self.off(event_type, handler)
        return decorator

    def off(self, event_type: RealtimeEventType, handler: EventHandler) -> None:
        """
        Remove an event listener.

        Args:
            event_type: Event type to remove handler from
            handler: Handler function to remove
        """
        if event_type in self._event_handlers:
            with contextlib.suppress(ValueError):
                self._event_handlers[event_type].remove(handler)

    def on_event(self, handler: GenericEventHandler) -> Callable[[], None]:
        """
        Add a listener for all events. It runs while :meth:`events` is iterated.

        Returns:
            Unsubscribe function

        Example:
            >>> unsubscribe = sse.on_event(lambda e: print(e.type))
            >>> unsubscribe()  # Remove listener
        """
        self._all_events_handlers.append(handler)
        return lambda: self._all_events_handlers.remove(handler)

    def on_state_change(self, handler: StateChangeHandler | None = None) -> Callable[..., Any]:
        """
        Add a listener for connection state changes.

        Can be used as a decorator or called directly.

        Returns:
            Unsubscribe function (when called directly) or decorator
        """

        def decorator(fn: StateChangeHandler) -> StateChangeHandler:
            self._state_change_handlers.append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return lambda: self._state_change_handlers.remove(handler)
        return decorator

    def _set_state(self, state: SSEConnectionState) -> None:
        """Update connection state and notify handlers."""
        if self._state != state:
            self._state = state
            for handler in list(self._state_change_handlers):
                with contextlib.suppress(Exception):
                    handler(state)

    def _emit_event(self, event: RealtimeEvent) -> None:
        """Emit event to handlers."""
        handlers = list(self._event_handlers.get(event.type, []))
        all_handlers = list(self._all_events_handlers)

        for event_handler in handlers:
            with contextlib.suppress(Exception):
                event_handler(event.data)

        for generic_handler in all_handlers:
            with contextlib.suppress(Exception):
                generic_handler(event)

    # ─────────────────────────────────────────────────────────────────────────
    # Connection Management
    # ─────────────────────────────────────────────────────────────────────────

    def _build_url(self) -> str:
        """Build SSE endpoint URL."""
        return _stream_url(self._base_url, self._queue, self._job_id)

    async def connect(self) -> None:
        """Connect to SSE stream; raises when that fails.

        :meth:`events` reconnects after a drop.

        Raises:
            AuthenticationError / AuthorizationError / NotFoundError: the server
                rejected the token or the subscription (non-2xx response).
        """
        if self._response is not None:
            return
        if self._closed.is_set():
            self._closed = asyncio.Event()
        self._set_state(SSEConnectionState.CONNECTING)
        try:
            await self._open(self._closed)
        except BaseException:
            self._set_state(SSEConnectionState.DISCONNECTED)
            raise

    async def _open(self, closed: asyncio.Event) -> None:
        """Open the stream once; a non-2xx response raises a typed error."""
        client = httpx.AsyncClient(timeout=SSE_TIMEOUT)
        try:
            # send(stream=True) keeps the response open until close(). Entering
            # client.stream(...) by hand dropped its context manager, which the
            # garbage collector then exited — closing the stream before any
            # event was read ("the stream has been closed").
            response = await client.send(
                client.build_request(
                    "GET",
                    self._build_url(),
                    headers={
                        "Authorization": f"Bearer {await current_token_async(self._token)}",
                        "Accept": "text/event-stream",
                    },
                ),
                stream=True,
            )
            # A 401/403/429 answers with a JSON error body. Parsed as a stream it
            # yields zero events and ends "cleanly", so a revoked token looked like
            # a healthy connection that kept reconnecting forever.
            if not is_stream(response):
                raise await stream_error_async(response)
            if closed.is_set():
                raise ConnectionAbortedError("close() was called while connecting")
        except BaseException:
            await client.aclose()
            raise
        self._client, self._response = client, response
        self._set_state(SSEConnectionState.CONNECTED)

    async def _teardown(self, response: httpx.Response | None) -> None:
        """Drop ``response`` if it is still the current connection."""
        if response is None or self._response is not response:
            return
        client, self._client, self._response = self._client, None, None
        with contextlib.suppress(Exception):
            await response.aclose()
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def reconnect(
        self,
        *,
        queue: str | None = None,
        job_id: str | None = None,
    ) -> None:
        """
        Reconnect to the SSE stream, optionally with a new filter.

        Args:
            queue: Optional new queue filter
            job_id: Optional new job_id filter
        """
        await self.close()

        # Update filter if provided
        if queue is not None:
            self._queue = queue
        if job_id is not None:
            self._job_id = job_id

        await self.connect()

    async def events(self) -> AsyncGenerator[RealtimeEvent, None]:
        """
        Async generator that yields events from the SSE stream.

        It connects first when that has not happened, and raises when that fails.
        From then on, with ``auto_reconnect`` (the default), it goes on over every
        drop, and when the server closes the stream (it does so every 30 minutes),
        until :meth:`close`. With ``retry_first_connect`` it goes on trying after a
        failed first attempt, too. A job stream (``job_id``) ends after the job's
        terminal status, as the server closes it there.

        Raises the reason when the API rejects the token or the subscription
        (401, 403, 404), or when ``max_reconnect_attempts`` attempts in a row
        have failed.

        Example:
            >>> async for event in sse.events():
            ...     print(event)
        """
        if self._closed.is_set() and self._response is None:
            self._closed = asyncio.Event()
        closed = self._closed
        limit = self._max_reconnect_attempts if self._auto_reconnect else 0
        failures = 0

        while not closed.is_set():
            error: Exception | None = None
            response = self._response
            if response is None:
                try:
                    await self._open(closed)
                    continue
                except Exception as e:
                    error = e
            else:
                self._opened = closed
                decoder = SseDecoder()
                try:
                    async for chunk in response.aiter_bytes():
                        for name, data in decoder.feed(chunk):
                            event = event_from_sse(name, data)
                            if event is None:
                                continue
                            # A delivered event proves that the stream is healthy
                            # (a "connected" response alone proves nothing).
                            if event.type != "error":
                                failures = 0
                            self._emit_event(event)
                            yield event
                            if closed.is_set():
                                return
                            if self._job_id and closes_job_stream(event):
                                await self.close()
                                return
                except Exception as e:
                    error = e
                await self._teardown(response)

            if closed.is_set():
                return
            failures += 1
            may_go_on = self._opened is closed or self._retry_first_connect
            if (
                not may_go_on
                or (limit is not None and failures > limit)
                or (error is not None and is_final(error))
            ):
                self._set_state(SSEConnectionState.DISCONNECTED)
                if error is None:
                    return  # an orderly end, and no attempt is left
                raise error

            self._set_state(SSEConnectionState.RECONNECTING)
            pause = backoff(failures, self._reconnect_delay, _MAX_RECONNECT_DELAY)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(closed.wait(), pause)

    async def close(self) -> None:
        """Close the SSE connection; :meth:`events` ends."""
        self._closed.set()
        self._set_state(SSEConnectionState.DISCONNECTED)
        await self._teardown(self._response)

    async def __aenter__(self) -> AsyncSSEClient:
        try:
            await self.connect()
        except Exception as e:
            if not self._retry_first_connect or is_final(e):
                raise
            # events() goes on trying.
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

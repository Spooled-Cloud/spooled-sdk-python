"""
Unified Realtime Client for Spooled SDK.

Provides a common interface for both WebSocket and SSE connections.
"""

from __future__ import annotations

import contextlib
import queue
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal
from urllib.parse import quote

import httpx

from spooled.errors import AuthenticationError
from spooled.realtime._core import (
    CLOSE_SECONDS,
    Connection,
    Filters,
    SseDecoder,
    WebSocketLink,
    debug_hook,
    end_stream,
    entered,
    event_from_frame,
    event_from_sse,
    filter_id,
    gave_up_event,
    refusal,
    without_token,
)
from spooled.realtime.events import RealtimeEvent, RealtimeEventType
from spooled.realtime.sse import SSE_TIMEOUT, closes_job_stream, is_stream, stream_error
from spooled.utils.path import id_segment

# Deprecated, always true.
HAS_SSE = True
HAS_HTTPX = True

# Optional imports
try:
    import websockets
    import websockets.sync.client as sync_ws

    HAS_WEBSOCKETS = True
except ImportError:
    HAS_WEBSOCKETS = False
    websockets = None  # type: ignore[assignment]
    sync_ws = None  # type: ignore[assignment]


# ─────────────────────────────────────────────────────────────────────────────
# Connection State
# ─────────────────────────────────────────────────────────────────────────────


class ConnectionState(str, Enum):
    """Connection state for realtime clients."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


# ─────────────────────────────────────────────────────────────────────────────
# Options
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class SpooledRealtimeOptions:
    """Options for SpooledRealtime client."""

    base_url: str
    ws_url: str | None = None
    token: str = ""
    type: Literal["websocket", "sse"] = "websocket"
    auto_reconnect: bool = True
    # Failed attempts in a row after which the client gives up. None: it goes on
    # until disconnect().
    max_reconnect_attempts: int | None = None
    reconnect_delay: float = 1.0
    max_reconnect_delay: float = 30.0
    debug: Callable[[str, Any], None] | None = None
    # Optional callable that mints a fresh token for each (re)connect. When set,
    # it is invoked before every connection attempt and its result replaces
    # ``token``. The client's implementation caches the JWT, so this does not
    # re-login on every reconnect -- it only refreshes once the token nears
    # expiry. When None, ``token`` is reused verbatim.
    token_provider: Callable[[], str] | None = None
    # Called when the server refused the token (401), before ``token_provider`` is
    # asked once more. It has to make sure that the provider returns a new one.
    on_token_refused: Callable[[], object] | None = None
    # Go on trying in the background when the first connect() fails. Otherwise that
    # one raises and the client stops; only an open connection is reconnected.
    retry_first_connect: bool = False


@dataclass
class SubscriptionFilter:
    """Filter for subscriptions."""

    queue: str | None = None
    job_id: str | None = None


# ─────────────────────────────────────────────────────────────────────────────
# Event Handler Types
# ─────────────────────────────────────────────────────────────────────────────

EventHandler = Callable[[dict[str, Any]], None]
GenericEventHandler = Callable[[RealtimeEvent], None]
StateChangeHandler = Callable[[ConnectionState], None]


# ─────────────────────────────────────────────────────────────────────────────
# Unified Realtime Client
# ─────────────────────────────────────────────────────────────────────────────


class _SseLink:
    """An open event stream."""

    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self.finished = False
        self._is_job_stream = "/events/jobs/" in url
        # SSE streams are quiet between events; httpx's default 5 s read
        # timeout would tear down healthy connections (see realtime/sse.py).
        self._client = httpx.Client(timeout=SSE_TIMEOUT)
        try:
            # send(stream=True) keeps the response open until it is closed; a
            # hand-entered client.stream(...) was closed by the GC (see sse.py).
            self._response = self._client.send(
                self._client.build_request(
                    "GET",
                    url,
                    headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
                ),
                stream=True,
            )
            # A 401/403/429 answers with a JSON error body, which would parse as
            # an empty stream that "ended cleanly": raise the typed error instead.
            if not is_stream(self._response):
                raise stream_error(self._response)
        except BaseException:
            self._client.close()
            raise

    def events(self) -> Iterator[RealtimeEvent]:
        decoder = SseDecoder()
        try:
            for chunk in self._response.iter_bytes():
                for name, data in decoder.feed(chunk):
                    event = event_from_sse(name, data)
                    if event is not None:
                        self.finished = self._is_job_stream and closes_job_stream(event)
                        yield event
        finally:
            with contextlib.suppress(Exception):
                self._response.close()
            self._client.close()

    def close(self) -> None:
        end_stream(self._response)


class SpooledRealtime:
    """
    Unified Realtime Client.

    Provides a common interface for both WebSocket and SSE connections,
    matching the Node.js SDK API.

    Example:
        >>> # Create realtime client
        >>> realtime = client.realtime(type="websocket")
        >>>
        >>> # Add event listeners
        >>> @realtime.on("job.created")
        ... def on_job_created(data):
        ...     print(f"Job created: {data}")
        >>>
        >>> # Connect and subscribe
        >>> realtime.connect()
        >>> realtime.subscribe(SubscriptionFilter(queue="emails"))
        >>>
        >>> # Disconnect when done
        >>> realtime.disconnect()
    """

    def __init__(self, options: SpooledRealtimeOptions) -> None:
        """
        Initialize unified realtime client.

        Args:
            options: Realtime connection options
        """
        self._options = options
        self._debug = debug_hook(options.debug)

        self._state = ConnectionState.DISCONNECTED
        self._subscriptions: dict[str, SubscriptionFilter] = {}
        self._filters = Filters(self._subscriptions)

        # Event handlers
        self._event_handlers: dict[RealtimeEventType, list[EventHandler]] = {}
        self._all_events_handlers: list[GenericEventHandler] = []
        self._state_change_handlers: list[StateChangeHandler] = []

        self._connection = Connection(
            open_link=self._open_link,
            update_filters=self._apply_filters,
            deliver=self._deliver,
            set_state=lambda state: self._set_state(ConnectionState(state)),
            gave_up=self._give_up,
            debug=self._debug,
            auto_reconnect=options.auto_reconnect,
            retry_first=options.retry_first_connect,
            max_attempts=options.max_reconnect_attempts,
            delay=options.reconnect_delay,
            max_delay=options.max_reconnect_delay,
        )
        # The error that stopped reconnecting for good (e.g. a revoked token).
        self.last_error: Exception | None = None
        # Lazily created when events() is first used: the single receive thread
        # feeds this queue and events() drains it, so the socket is never read
        # by two consumers at once. It stays None for handler-only usage so
        # events are not buffered (and leaked) when nobody drains them.
        self._event_queue: queue.Queue[RealtimeEvent] | None = None
        # reconnect() is between two connections: events() must not end there.
        self._restarting = False

    @property
    def state(self) -> ConnectionState:
        """Get current connection state."""
        return self._state

    def get_state(self) -> ConnectionState:
        """Get current connection state (alias for compatibility)."""
        return self._state

    # ─────────────────────────────────────────────────────────────────────────
    # Event Handlers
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
            >>> @realtime.on("job.completed")
            ... def on_completed(data):
            ...     print(f"Job completed: {data}")

        Example (direct):
            >>> def handler(data):
            ...     print(data)
            >>> unsubscribe = realtime.on("job.created", handler)
            >>> unsubscribe()  # Remove listener
        """

        def decorator(fn: EventHandler) -> EventHandler:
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
        if event_type in self._event_handlers:
            with contextlib.suppress(ValueError):
                self._event_handlers[event_type].remove(handler)

    def on_event(self, handler: GenericEventHandler) -> Callable[[], None]:
        """
        Add a listener for all events.

        Returns:
            Unsubscribe function

        Example:
            >>> unsubscribe = realtime.on_event(lambda e: print(e.type))
            >>> unsubscribe()  # Remove listener
        """
        self._all_events_handlers.append(handler)
        return lambda: self._all_events_handlers.remove(handler)

    def on_state_change(self, handler: StateChangeHandler | None = None) -> Callable[..., Any]:
        """
        Add a listener for connection state changes.

        Can be used as a decorator or called directly.

        Returns:
            Unsubscribe function (when called directly)

        Example:
            >>> @realtime.on_state_change
            ... def on_state(state):
            ...     print(f"State: {state}")
        """

        def decorator(fn: StateChangeHandler) -> StateChangeHandler:
            self._state_change_handlers.append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return lambda: self._state_change_handlers.remove(handler)
        return decorator

    # ─────────────────────────────────────────────────────────────────────────
    # Connection Management
    # ─────────────────────────────────────────────────────────────────────────

    def connect(self, filter: SubscriptionFilter | None = None) -> None:
        """
        Connect to the realtime server.

        Raises when that fails, and the client stops. With ``retry_first_connect``
        it raises as well, but goes on trying in the background (``state`` is
        ``reconnecting`` then).

        Once connected, the client stays so until :meth:`disconnect`: it reconnects
        after every drop. Only a token or a subscription that the API rejects (401,
        403, 404) ends it for good. The page of a proxy with such a status does not.

        Args:
            filter: Optional subscription filter, the same as :meth:`subscribe`
        """
        if filter is not None:
            self.subscribe(filter)
        if not self._connection.active:
            self.last_error = None
        self._connection.connect()

    def disconnect(self) -> None:
        """Disconnect from the realtime server and stop reconnecting.

        Subscriptions are kept, so a later :meth:`connect` restores them instead
        of falling back to the unfiltered "all events" stream.
        """
        self._connection.disconnect()
        if not self._subscriptions:
            self._filters.clear()

    def reconnect(self, filter: SubscriptionFilter | None = None) -> None:
        """
        Reconnect to the server, optionally with a new filter.

        Args:
            filter: Optional filter that replaces all current subscriptions
        """
        self._restarting = True
        try:
            self._connection.disconnect()
            if filter is not None:
                self._filters.clear()
                self._filters.add(filter)
            self.last_error = None
            self._connection.connect()
        finally:
            self._restarting = False

    # ─────────────────────────────────────────────────────────────────────────
    # Subscriptions
    # ─────────────────────────────────────────────────────────────────────────

    def subscribe(self, filter: SubscriptionFilter) -> None:
        """
        Subscribe to events matching a filter.

        Several subscriptions add up: an event is delivered when it matches one
        of them. May be called before :meth:`connect`. Without any subscription
        all events of the organization arrive.

        Args:
            filter: Subscription filter (queue and/or job_id)
        """
        if not self._filters.add(filter):
            return
        try:
            self._apply_filters()
        except Exception:
            if self._options.type == "sse":
                self._filters.remove(filter)
            raise

    def unsubscribe(self, filter: SubscriptionFilter) -> None:
        """
        Unsubscribe from events matching a filter.

        After the last one is gone no events arrive until the next
        :meth:`subscribe`.

        Args:
            filter: Subscription filter to remove
        """
        if not self._filters.remove(filter):
            return
        link = self._connection.link
        if isinstance(link, WebSocketLink):
            link.unsubscribe(filter)
        # An SSE stream stays as it is; what nobody asks for is dropped here.

    def _apply_filters(self) -> None:
        """Make the open connection carry what is subscribed to."""
        link = self._connection.link
        if isinstance(link, WebSocketLink):
            link.subscribe()
        elif link is not None and link.url != self._build_sse_url():
            # A stream has one filter in its URL, so another one takes a new stream.
            self._connection.replace_link()

    # ─────────────────────────────────────────────────────────────────────────
    # Event Generator (for iteration)
    # ─────────────────────────────────────────────────────────────────────────

    def events(self) -> Generator[RealtimeEvent, None, None]:
        """
        Generator that yields events.

        This is an alternative to using event handlers. Both mechanisms are fed
        by the single background receive thread, so using ``events()`` and
        registering handlers at the same time delivers every event to both;
        neither steals frames from the other.

        It connects first when that has not happened, raises when that fails, and
        goes on over reconnects. It ends after :meth:`disconnect`, and after the last event of
        a finished job when that job was the only subscription. When the client
        gives up (a rejected token, ``max_reconnect_attempts`` spent) it raises
        the reason.

        Example:
            >>> realtime.connect()
            >>> for event in realtime.events():
            ...     print(f"Event: {event.type}")
        """
        # Enable buffering for this consumer before (re)connecting so the
        # receive thread starts feeding the queue.
        if self._event_queue is None:
            self._event_queue = queue.Queue(maxsize=10000)
        event_queue = self._event_queue

        connection = self._connection
        if not connection.active and connection.failure is None:
            try:
                self.connect()
            except Exception:
                if not connection.active:
                    raise
                # Unreachable for now: the client goes on trying.

        while True:
            is_over = not connection.active and not self._restarting
            try:
                event = event_queue.get(timeout=0.0 if is_over else 0.25)
            except queue.Empty:
                if not is_over:
                    continue
                if connection.failure is not None:
                    raise connection.failure from None
                return
            yield event

    # ─────────────────────────────────────────────────────────────────────────
    # Opening a connection
    # ─────────────────────────────────────────────────────────────────────────

    def _refresh_token(self) -> None:
        """Refresh the connection token from the provider, if one is configured.

        Runs before every (re)connect. The provider caches the JWT, so this is a
        cheap no-op until the token nears expiry; on failure the last known token
        is kept and the normal connect/backoff path handles the error. Without one
        (the sign-in never got through), the attempt fails with the provider's error.
        """
        provider = self._options.token_provider
        if provider is None:
            return
        try:
            token = provider()
        except Exception as e:  # noqa: BLE001 - keep the old token and let connect retry
            self._debug(f"Token provider failed: {e}", None)
            if not self._options.token:  # no token yet: the attempt fails with this
                raise
            return
        if token:
            self._options.token = token

    def _open_link(self) -> Any:
        """Open one connection with the current token and filters."""
        self._refresh_token()
        open_link = self._open_sse if self._options.type == "sse" else self._open_websocket
        try:
            return open_link()
        except AuthenticationError:
            # The cached token may have been revoked before it expired.
            if self._options.on_token_refused is None:
                raise
            refused = self._options.token
            try:
                self._options.on_token_refused()
            except Exception as e:  # noqa: BLE001 - the refusal is what matters
                self._debug(f"Could not renew the refused token: {e}", None)
            self._refresh_token()
            if self._options.token == refused:
                raise
        return open_link()

    def _open_websocket(self) -> WebSocketLink:
        if not HAS_WEBSOCKETS:
            raise ImportError(
                'websockets package required. Install with: pip install "spooled[realtime]"'
            )
        url = self._build_ws_url()
        self._debug(f"Connecting to WebSocket: {without_token(url)}", None)
        try:
            ws = entered(sync_ws.connect(url, close_timeout=CLOSE_SECONDS))
        except Exception as e:
            self._debug(f"WebSocket connection failed: {e}", None)
            error = refusal(e)
            if error is e:
                raise
            raise error from e
        link = WebSocketLink(ws, self._filters)
        try:
            link.subscribe()
        except Exception:
            link.close()
            raise
        return link

    def _build_ws_url(self) -> str:
        """Build WebSocket URL."""
        ws_url = self._options.ws_url or self._options.base_url.replace("http://", "ws://").replace(
            "https://", "wss://"
        )
        return f"{ws_url}/api/v1/ws?token={quote(self._options.token, safe='')}"

    def _open_sse(self) -> _SseLink:
        while True:
            url = self._build_sse_url()
            self._debug(f"Connecting to SSE: {url}", None)
            link = _SseLink(url, self._options.token)
            if url == self._build_sse_url():
                return link
            link.close()  # subscribe() or unsubscribe() came in between

    def _build_sse_url(self) -> str:
        """The stream that carries everything subscribed to.

        A stream takes one filter. For several, the stream of all events is
        opened and the client picks out what was asked for.
        """
        base = f"{self._options.base_url}/api/v1/events"
        filters = list(self._subscriptions.values())
        if len(filters) != 1:
            return base
        if filters[0].job_id:
            return f"{base}/jobs/{id_segment(filters[0].job_id, 'job id')}"
        # /events/queues/{name} carries only queue.stats; job events for a
        # queue come from /events?queue= (API 0.1.114+).
        if filters[0].queue:
            return f"{base}?queue={quote(filters[0].queue, safe='')}"
        return base

    # ─────────────────────────────────────────────────────────────────────────
    # Delivery
    # ─────────────────────────────────────────────────────────────────────────

    def _deliver(self, event: RealtimeEvent) -> None:
        """Deliver an event of the connection if somebody asked for it."""
        if self._filters.match(event):
            self._dispatch_event(event)

    def _dispatch_event(self, event: RealtimeEvent) -> None:
        """Deliver an event to handlers and, if in use, the events() queue."""
        self._emit_event(event)
        event_queue = self._event_queue
        if event_queue is None:
            return
        try:
            event_queue.put_nowait(event)
        except queue.Full:
            # Consumer is falling behind; drop the oldest event to stay live
            # rather than growing without bound.
            with contextlib.suppress(queue.Empty):
                event_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                event_queue.put_nowait(event)

    # ─────────────────────────────────────────────────────────────────────────
    # Common Helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _set_state(self, state: ConnectionState) -> None:
        """Update connection state and notify handlers."""
        if self._state != state:
            self._state = state
            for handler in self._state_change_handlers:
                with contextlib.suppress(Exception):
                    handler(state)

    def _handle_message(self, message: str) -> None:
        """Handle incoming WebSocket message (deliver to handlers + queue)."""
        event = event_from_frame(message)
        if event is not None:
            self._deliver(event)

    def _emit_event(self, event: RealtimeEvent) -> None:
        """Emit event to handlers."""
        # Specific handlers
        handlers = self._event_handlers.get(event.type, [])
        for event_handler in handlers:
            with contextlib.suppress(Exception):
                event_handler(event.data)

        # All-events handlers
        for generic_handler in self._all_events_handlers:
            with contextlib.suppress(Exception):
                generic_handler(event)

    def _give_up(self, error: Exception) -> None:
        """Stop reconnecting for good and tell the application why.

        There is no caller to raise to (reconnects run on a timer thread), so the
        error is kept in ``last_error`` and delivered as an ``error`` event.
        """
        self.last_error = error
        self._dispatch_event(gave_up_event(error))

    @staticmethod
    def _filter_to_id(filter: SubscriptionFilter) -> str:
        """Generate unique ID for filter."""
        return filter_id(filter)

    # ─────────────────────────────────────────────────────────────────────────
    # Context Manager
    # ─────────────────────────────────────────────────────────────────────────

    def __enter__(self) -> SpooledRealtime:
        try:
            self.connect()
        except Exception:
            if not self._connection.active:
                raise
            # It goes on trying, as ``retry_first_connect`` asks for.
        except BaseException:
            self.disconnect()  # nobody else can: __exit__ is not called
            raise
        return self

    def __exit__(self, *args: Any) -> None:
        self.disconnect()

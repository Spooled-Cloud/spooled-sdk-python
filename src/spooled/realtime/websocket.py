"""
WebSocket client for real-time events with auto-reconnect support.

Provides full feature parity with the Node.js SDK WebSocket client,
including auto-reconnect with exponential backoff, connection state management,
and typed event handling.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import quote

from spooled.realtime._core import (
    CLOSE_SECONDS,
    STABLE_CONNECTION_SECONDS,
    AsyncToken,
    Connection,
    Filters,
    WebSocketLink,
    backoff,
    current_token,
    current_token_async,
    debug_hook,
    entered,
    event_from_frame,
    filter_id,
    gave_up_event,
    is_final,
    refusal,
    without_token,
)
from spooled.realtime.events import (
    PingCommand,
    RealtimeEvent,
    RealtimeEventType,
    SubscribeCommand,
    UnsubscribeCommand,
)
from spooled.utils.threads import start_thread

# Optional websockets import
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
    """WebSocket connection state."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"


# ─────────────────────────────────────────────────────────────────────────────
# Subscription Filter
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class SubscriptionFilter:
    """Filter for subscriptions."""

    queue: str | None = None
    job_id: str | None = None

    def to_id(self) -> str:
        """Generate unique ID for this filter."""
        return filter_id(self)


# ─────────────────────────────────────────────────────────────────────────────
# Connection Options
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class WebSocketConnectionOptions:
    """Options for WebSocket connection.

    ``token`` may be a function that returns one. It is then called before every
    connection attempt, so that a reconnect does not come with an expired JWT;
    for :class:`AsyncWebSocketClient` it may be ``async def``.
    ``max_reconnect_attempts`` is the number of failed attempts in a row after
    which the client gives up; by default it goes on until ``disconnect()``.
    That is about a connection that was open once. When the first attempt fails
    the client stops, unless ``retry_first_connect`` is set.
    """

    ws_url: str
    token: AsyncToken
    auto_reconnect: bool = True
    max_reconnect_attempts: int | None = None
    reconnect_delay: float = 1.0  # seconds
    max_reconnect_delay: float = 30.0  # seconds
    command_timeout: float = 10.0  # seconds
    debug: Callable[[str, Any], None] | None = None
    retry_first_connect: bool = False


def _ws_url(options: WebSocketConnectionOptions, token: str) -> str:
    """Build the WebSocket URL with the token."""
    return f"{options.ws_url}/api/v1/ws?token={quote(token, safe='')}"


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket Client
# ─────────────────────────────────────────────────────────────────────────────


class WebSocketClient:
    """
    Synchronous WebSocket client with auto-reconnect support.

    Provides full feature parity with the Node.js SDK WebSocket client.

    Note: Requires the 'realtime' extra: pip install "spooled[realtime]"

    Example:
        >>> ws = WebSocketClient(WebSocketConnectionOptions(
        ...     ws_url="wss://api.spooled.cloud",
        ...     token="sp_live_...",
        ... ))
        >>>
        >>> # Set up handlers
        >>> @ws.on("job.created")
        ... def on_job_created(event):
        ...     print(f"Job created: {event.data}")
        >>>
        >>> @ws.on_state_change
        ... def on_state(state):
        ...     print(f"State: {state}")
        >>>
        >>> # Connect and subscribe
        >>> ws.connect()
        >>> ws.subscribe(SubscriptionFilter(queue="emails"))
        >>>
        >>> # Run until interrupted
        >>> try:
        ...     while ws.state == ConnectionState.CONNECTED:
        ...         time.sleep(1)
        ... finally:
        ...     ws.disconnect()
    """

    def __init__(self, options: WebSocketConnectionOptions) -> None:
        """
        Initialize WebSocket client.

        Args:
            options: Connection options
        """
        if not HAS_WEBSOCKETS:
            raise ImportError(
                'websockets package required. Install with: pip install "spooled[realtime]"'
            )

        self._options = options
        self._debug = debug_hook(options.debug)

        self._state = ConnectionState.DISCONNECTED
        self._subscriptions: dict[str, SubscriptionFilter] = {}
        self._filters = Filters(self._subscriptions)
        self._connection = Connection(
            open_link=self._open_link,
            update_filters=self._update_filters,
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

        # Event handlers
        self._event_handlers: dict[RealtimeEventType, list[Callable[[RealtimeEvent], None]]] = {}
        self._all_events_handlers: list[Callable[[RealtimeEvent], None]] = []
        self._state_change_handlers: list[Callable[[ConnectionState], None]] = []

    @property
    def state(self) -> ConnectionState:
        """Get current connection state."""
        return self._state

    def on(
        self,
        event_type: RealtimeEventType,
        handler: Callable[[RealtimeEvent], None] | None = None,
    ) -> Callable[..., Any]:
        """
        Register event handler (decorator).

        Example:
            >>> @ws.on("job.created")
            ... def on_job_created(event):
            ...     print(f"Job created: {event.data}")
        """

        def decorator(fn: Callable[[RealtimeEvent], None]) -> Callable[[RealtimeEvent], None]:
            if event_type not in self._event_handlers:
                self._event_handlers[event_type] = []
            self._event_handlers[event_type].append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return handler
        return decorator

    def on_event(self, handler: Callable[[RealtimeEvent], None]) -> Callable[[], None]:
        """
        Add a listener for all events.

        Returns unsubscribe function.
        """
        self._all_events_handlers.append(handler)
        return lambda: self._all_events_handlers.remove(handler)

    def on_state_change(
        self, handler: Callable[[ConnectionState], None] | None = None
    ) -> Callable[..., Any]:
        """
        Register state change handler (decorator).

        Returns unsubscribe function if used directly.
        """

        def decorator(fn: Callable[[ConnectionState], None]) -> Callable[[ConnectionState], None]:
            self._state_change_handlers.append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            # Return unsubscribe function
            return lambda: self._state_change_handlers.remove(handler)
        return decorator

    def connect(self) -> None:
        """
        Connect to WebSocket server.

        Blocks until connected or raises an exception. The client then stays
        connected until :meth:`disconnect`: it reconnects after every drop. Only a
        token that the API rejects (401, 403) ends it for good. Then ``last_error``
        holds the reason and handlers get an ``error`` event.

        When this first attempt fails nothing goes on in the background. With
        ``retry_first_connect`` the client goes on trying after the exception.
        """
        if not self._connection.active:
            self.last_error = None
        self._connection.connect()

    def connect_async(self) -> None:
        """Connect to WebSocket server in background thread."""

        def run() -> None:
            try:
                self.connect()
            except Exception as e:
                self._debug(f"Background connection failed: {e}", None)
                if not self._connection.active:
                    self._give_up(e)

        thread = threading.Thread(target=run, daemon=True)
        start_thread(thread)

    def disconnect(self) -> None:
        """Disconnect from WebSocket server, stop reconnecting, and drop all subscriptions."""
        self._connection.disconnect()
        self._filters.clear()

    def subscribe(self, filter: SubscriptionFilter) -> None:
        """
        Subscribe to events matching a filter.

        Several subscriptions add up: an event is delivered when it matches one
        of them. May be called before :meth:`connect`.

        Args:
            filter: Subscription filter (queue and/or job_id)
        """
        if not self._filters.add(filter):
            return  # Already subscribed
        self._update_filters()

    def _update_filters(self) -> None:
        """Tell the open connection what it does not know yet."""
        link = self._connection.link
        if link is not None:
            link.subscribe()

    def unsubscribe(self, filter: SubscriptionFilter) -> None:
        """
        Unsubscribe from events matching a filter.

        After the last one is gone no events arrive until the next
        :meth:`subscribe`.

        Args:
            filter: Subscription filter to remove
        """
        if not self._filters.remove(filter):
            return  # Not subscribed
        link = self._connection.link
        if link is not None:
            link.unsubscribe(filter)

    def ping(self) -> None:
        """Send ping to keep connection alive."""
        link = self._connection.link
        if link is not None:
            link.send(PingCommand())

    # ─────────────────────────────────────────────────────────────────────────
    # Private methods
    # ─────────────────────────────────────────────────────────────────────────

    def _build_ws_url(self) -> str:
        """Build WebSocket URL with token."""
        return _ws_url(self._options, current_token(self._options.token))

    def _open_link(self) -> WebSocketLink:
        """Open one connection and tell the server what is subscribed to."""
        url = self._build_ws_url()
        self._debug(f"Connecting to {without_token(url)}", None)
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

    def _set_state(self, state: ConnectionState) -> None:
        """Update connection state and notify handlers."""
        if self._state != state:
            self._state = state
            for handler in list(self._state_change_handlers):
                with contextlib.suppress(Exception):
                    handler(state)

    def _give_up(self, error: Exception) -> None:
        """Reconnecting has stopped for good. There is no caller to raise to."""
        self.last_error = error
        self._debug(f"Gave up: {error}", None)
        _emit(gave_up_event(error), self._event_handlers, self._all_events_handlers)

    def _handle_message(self, message: str) -> None:
        """Handle incoming WebSocket message."""
        event = event_from_frame(message)
        if event is not None:
            self._deliver(event)

    def _deliver(self, event: RealtimeEvent) -> None:
        """Hand an event to the handlers if somebody asked for it."""
        if self._filters.match(event):
            self._debug(f"Received event: {event.type}", event.data)
            _emit(event, self._event_handlers, self._all_events_handlers)


def _emit(
    event: RealtimeEvent,
    handlers: dict[RealtimeEventType, list[Callable[[RealtimeEvent], None]]],
    all_handlers: list[Callable[[RealtimeEvent], None]],
) -> None:
    for handler in [*handlers.get(event.type, []), *all_handlers]:
        with contextlib.suppress(Exception):
            handler(event)


# ─────────────────────────────────────────────────────────────────────────────
# Async WebSocket Client
# ─────────────────────────────────────────────────────────────────────────────


class _SecondReaderError(RuntimeError):
    """Another events() loop reads from the client."""


class AsyncWebSocketClient:
    """
    Asynchronous WebSocket client with auto-reconnect support.

    Provides full feature parity with the Node.js SDK WebSocket client.

    Note: Requires the 'realtime' extra: pip install "spooled[realtime]"

    Example:
        >>> async with AsyncWebSocketClient(WebSocketConnectionOptions(
        ...     ws_url="wss://api.spooled.cloud",
        ...     token="sp_live_...",
        ... )) as ws:
        ...     await ws.subscribe(SubscriptionFilter(queue="emails"))
        ...     async for event in ws.events():
        ...         print(f"Event: {event.type}")
    """

    def __init__(self, options: WebSocketConnectionOptions) -> None:
        """
        Initialize async WebSocket client.

        Args:
            options: Connection options
        """
        if not HAS_WEBSOCKETS:
            raise ImportError(
                'websockets package required. Install with: pip install "spooled[realtime]"'
            )

        self._options = options
        self._debug = debug_hook(options.debug)

        self._ws: Any = None
        # Every connection that may still be open: a second events() opens its own.
        self._open_sockets: set[Any] = set()
        self._closing: asyncio.Future[Any] | None = None
        self._state = ConnectionState.DISCONNECTED
        self._subscriptions: dict[str, SubscriptionFilter] = {}
        self._filters = Filters(self._subscriptions)
        # Set by disconnect(). Every connect() starts with a new one, so that
        # nothing of an old session can go on in a new one.
        self._closed = asyncio.Event()
        # The session (its ``_closed``) that has been connected at least once.
        self._opened: asyncio.Event | None = None
        # An events() loop is connecting, waiting or reading.
        self._is_reading = False

        # Event handlers
        self._event_handlers: dict[RealtimeEventType, list[Callable[[RealtimeEvent], None]]] = {}
        self._all_events_handlers: list[Callable[[RealtimeEvent], None]] = []
        self._state_change_handlers: list[Callable[[ConnectionState], None]] = []

    @property
    def state(self) -> ConnectionState:
        """Get current connection state."""
        return self._state

    def on(
        self,
        event_type: RealtimeEventType,
        handler: Callable[[RealtimeEvent], None] | None = None,
    ) -> Callable[..., Any]:
        """Register event handler (decorator).

        Handlers run while :meth:`events` is iterated, which is what reads from the
        connection.
        """

        def decorator(fn: Callable[[RealtimeEvent], None]) -> Callable[[RealtimeEvent], None]:
            if event_type not in self._event_handlers:
                self._event_handlers[event_type] = []
            self._event_handlers[event_type].append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return handler
        return decorator

    def on_event(self, handler: Callable[[RealtimeEvent], None]) -> Callable[[], None]:
        """Add a listener for all events; it runs while :meth:`events` is iterated."""
        self._all_events_handlers.append(handler)
        return lambda: self._all_events_handlers.remove(handler)

    def on_state_change(
        self, handler: Callable[[ConnectionState], None] | None = None
    ) -> Callable[..., Any]:
        """Register state change handler (decorator)."""

        def decorator(fn: Callable[[ConnectionState], None]) -> Callable[[ConnectionState], None]:
            self._state_change_handlers.append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return lambda: self._state_change_handlers.remove(handler)
        return decorator

    async def connect(self) -> None:
        """Connect to WebSocket server; raises when that fails.

        :meth:`events` reconnects after a drop.
        """
        if self._state in (ConnectionState.CONNECTED, ConnectionState.CONNECTING):
            return
        if self._closed.is_set():
            self._closed = asyncio.Event()
        self._set_state(ConnectionState.CONNECTING)
        try:
            await self._open(self._closed)
        except BaseException:
            self._set_state(ConnectionState.DISCONNECTED)
            raise

    async def _open(self, closed: asyncio.Event) -> None:
        """Open one connection and tell the server what is subscribed to."""
        url = _ws_url(self._options, await current_token_async(self._options.token))
        self._debug(f"Connecting to {without_token(url)}", None)
        try:
            ws = await websockets.connect(url, close_timeout=CLOSE_SECONDS)
        except Exception as e:
            self._debug(f"WebSocket connection failed: {e}", None)
            error = refusal(e)
            if error is e:
                raise
            raise error from e
        if closed.is_set():  # disconnect() came first
            with contextlib.suppress(Exception):
                await ws.close()
            raise ConnectionAbortedError("disconnect() was called while connecting")
        self._ws = ws
        self._open_sockets.add(ws)
        self._set_state(ConnectionState.CONNECTED)
        await self._resubscribe_all()
        self._debug("WebSocket connected", None)

    async def disconnect(self) -> None:
        """Disconnect from WebSocket server; :meth:`events` ends."""
        self._closed.set()
        sockets = self._open_sockets | ({self._ws} - {None})
        self._ws, self._open_sockets = None, set()
        self._set_state(ConnectionState.DISCONNECTED)
        self._filters.clear()
        if sockets:
            # Versions of ``websockets`` before 14 take several times ``close_timeout``
            # and cannot be cancelled. The rest of the closing goes on by itself.
            closings = (ws.close() for ws in sockets)
            self._closing = asyncio.gather(*closings, return_exceptions=True)
            self._closing.add_done_callback(lambda task: task.cancelled() or task.exception())
            await asyncio.wait({self._closing}, timeout=CLOSE_SECONDS)

    async def subscribe(self, filter: SubscriptionFilter) -> None:
        """Subscribe to events matching a filter (also before :meth:`connect`)."""
        if self._filters.add(filter) and self._state == ConnectionState.CONNECTED:
            await self._send_command(SubscribeCommand(queue=filter.queue, job_id=filter.job_id))

    async def unsubscribe(self, filter: SubscriptionFilter) -> None:
        """Unsubscribe from events matching a filter.

        After the last one is gone no events arrive until the next :meth:`subscribe`.
        """
        if not self._filters.remove(filter) or self._state != ConnectionState.CONNECTED:
            return
        await self._send_command(UnsubscribeCommand(queue=filter.queue, job_id=filter.job_id))
        for other in self._filters.lost_with(filter):
            await self._send_command(SubscribeCommand(queue=other.queue, job_id=other.job_id))

    async def ping(self) -> None:
        """Send ping to keep connection alive."""
        if self._ws:
            await self._send_command(PingCommand())

    def _start_reading(self) -> None:
        if self._is_reading:
            raise _SecondReaderError(
                "Another events() loop is reading from this client. Use one loop (and on() or "
                "on_event() for several handlers), or a client for each loop."
            )
        self._is_reading = True

    async def events(self) -> AsyncGenerator[RealtimeEvent, None]:
        """
        Async generator that yields events.

        It connects first when that has not happened, and raises when that fails.
        From then on, with ``auto_reconnect``, it goes on over every drop, also when
        the server closes the connection in an orderly way (it does so once an
        hour), until :meth:`disconnect`. With ``retry_first_connect`` it goes on
        trying after a failed first attempt, too.

        Raises the reason when the API rejects the token (401, 403), or when
        ``max_reconnect_attempts`` attempts in a row have failed.

        One loop reads from a client at a time: a second one, running beside it,
        raises ``RuntimeError``. A loop that was left (``break``) is no longer
        in the way.

        Example:
            >>> async for event in ws.events():
            ...     print(f"Event: {event.type}")
        """
        if self._closed.is_set() and self._ws is None:
            self._closed = asyncio.Event()
        closed = self._closed
        limit = self._options.max_reconnect_attempts if self._options.auto_reconnect else 0
        failures = 0

        self._start_reading()
        holds = True
        try:
            while not closed.is_set():
                error: Exception | None = None
                ws = self._ws
                if ws is None:
                    try:
                        await self._open(closed)
                        continue
                    except Exception as e:
                        error = e
                else:
                    self._opened = closed
                    connected_at = time.monotonic()
                    is_healthy = False
                    try:
                        async for message in ws:
                            event = event_from_frame(message)
                            if event is None:
                                continue
                            is_healthy = is_healthy or event.type != "error"
                            if self._filters.match(event):
                                _emit(event, self._event_handlers, self._all_events_handlers)
                                # While the caller has the event, nothing is being read.
                                self._is_reading = holds = False
                                yield event
                                self._start_reading()
                                holds = True
                            if closed.is_set():
                                return
                    except _SecondReaderError:
                        raise
                    except Exception as e:
                        error = e
                    # A socket that stayed up starts a fresh budget. One the server
                    # accepted and closed at once does not.
                    if is_healthy or time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS:
                        failures = 0
                    if self._ws is ws:
                        self._ws = None
                    # A RuntimeError: another events() reads from it, so it stays open.
                    if not isinstance(error, RuntimeError):
                        self._open_sockets.discard(ws)

                if closed.is_set():
                    return
                failures += 1
                self._debug(f"WebSocket error: {error or 'closed by the server'}", None)
                may_go_on = self._opened is closed or self._options.retry_first_connect
                if (
                    not may_go_on
                    or (limit is not None and failures > limit)
                    or (error is not None and is_final(error))
                ):
                    self._set_state(ConnectionState.DISCONNECTED)
                    if error is None:
                        return  # an orderly end, and no attempt is left
                    raise error

                self._set_state(ConnectionState.RECONNECTING)
                delay = backoff(
                    failures, self._options.reconnect_delay, self._options.max_reconnect_delay
                )
                self._debug(f"Reconnecting in {delay:.1f}s (attempt {failures})", None)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(closed.wait(), delay)
        finally:
            # Not when another loop took over while this one was at its event.
            if holds:
                self._is_reading = False

    # ─────────────────────────────────────────────────────────────────────────
    # Private methods
    # ─────────────────────────────────────────────────────────────────────────

    def _build_ws_url(self) -> str:
        """Build WebSocket URL with token."""
        return _ws_url(self._options, current_token(self._options.token))

    def _set_state(self, state: ConnectionState) -> None:
        """Update connection state and notify handlers."""
        if self._state != state:
            self._state = state
            for handler in self._state_change_handlers:
                with contextlib.suppress(Exception):
                    handler(state)

    async def _send_command(
        self, command: SubscribeCommand | UnsubscribeCommand | PingCommand
    ) -> None:
        """Send a command to the server.

        The backend sends no command ack, so this fires and returns.
        """
        if not self._ws or self._state != ConnectionState.CONNECTED:
            raise RuntimeError("WebSocket not connected")

        await self._ws.send(json.dumps(command.to_dict()))

    async def _resubscribe_all(self) -> None:
        """Resubscribe to all subscriptions after reconnect."""
        for filter in list(self._subscriptions.values()):
            try:
                await self._send_command(SubscribeCommand(queue=filter.queue, job_id=filter.job_id))
            except Exception as e:
                self._debug(f"Failed to resubscribe: {e}", filter)

    async def __aenter__(self) -> AsyncWebSocketClient:
        try:
            await self.connect()
        except Exception as e:
            if not self._options.retry_first_connect or is_final(e):
                raise
            # events() goes on trying.
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.disconnect()

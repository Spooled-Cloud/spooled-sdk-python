"""Realtime clients against servers on this machine: drops, refusals, filters, disconnect."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from spooled.errors import AuthenticationError
from spooled.realtime import (
    AsyncSSEClient,
    AsyncWebSocketClient,
    SpooledRealtime,
    SpooledRealtimeOptions,
    SSEClient,
    SubscriptionFilter,
    WebSocketClient,
    WebSocketConnectionOptions,
    _core,
    sse,
    unified,
)

websockets = pytest.importorskip("websockets")
from websockets.datastructures import Headers  # noqa: E402
from websockets.http11 import Response  # noqa: E402
from websockets.sync.server import serve  # noqa: E402


def wait_for(predicate: Callable[[], Any], what: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"did not happen: {what}")


def created(job_id: str, queue: str = "a") -> str:
    data = {"job_id": job_id, "queue_name": queue, "priority": 0}
    return json.dumps({"type": "JobCreated", "data": data}, ensure_ascii=False)


def finished(job_id: str) -> str:
    data = {"job_id": job_id, "queue_name": "a", "old_status": "", "new_status": "completed"}
    return json.dumps({"type": "JobStatusChange", "data": data})


class Stream:
    """One accepted connection of a server below."""

    def __init__(self, url: str, send: Callable[[str], None], close: Callable[[], None]) -> None:
        self.path = urlsplit(url).path
        self.query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.authorization = ""
        self.commands: list[dict[str, Any]] = []
        self.send = send
        self.close = close
        self.is_gone = threading.Event()


class SseServer:
    """Speaks just enough HTTP to stream events."""

    scheme = "http"

    def __init__(self) -> None:
        self.streams: list[Stream] = []
        #: Status codes for the next requests; 200 when empty.
        self.answers: list[int] = []
        #: The refusals come from a proxy in front of the API.
        self.is_proxy = False
        #: Runs before a request is answered.
        self.before: Callable[[], None] = lambda: None
        self.start(0)

    def refusal(self) -> tuple[dict[str, str], str]:
        """Headers and body of an answer that is no success."""
        if self.is_proxy:
            return {"Content-Type": "text/html"}, "<html><h1>No route</h1></html>"
        body = json.dumps({"code": "INVALID_TOKEN", "message": "Token expired"})
        return {"Content-Type": "application/json", "X-Api-Version": "1"}, body

    def start(self, port: int) -> None:
        self.listener = socket.create_server(("127.0.0.1", port))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = connection.recv(4096)
            if not chunk:
                return
            head += chunk
        self.before()
        lines = head.decode().split("\r\n")
        status = self.answers.pop(0) if self.answers else 200
        if status != 200:
            headers, body = self.refusal()
            head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
            connection.sendall(
                f"HTTP/1.1 {status} No\r\n{head}"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode()
            )
            connection.close()
            return
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
        )

        def end() -> None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        stream = Stream(
            lines[0].split(" ")[1],
            lambda message: connection.sendall(f"event: x\ndata: {message}\n\n".encode()),
            end,
        )
        stream.authorization = next(
            (line.split(" ")[-1] for line in lines if line.lower().startswith("authorization:")), ""
        )
        self.streams.append(stream)
        try:
            while connection.recv(4096):
                pass
        except OSError:
            pass
        stream.is_gone.set()
        connection.close()

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}"

    @property
    def open_streams(self) -> list[Stream]:
        return [stream for stream in self.streams if not stream.is_gone.is_set()]

    def stop(self) -> None:
        try:
            # On Linux close() alone leaves accept() waiting, and it takes one more client.
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:  # macOS: a listening socket is "not connected"
            pass
        self.listener.close()
        for stream in self.streams:
            stream.close()


class WsServer(SseServer):
    """The WebSocket route."""

    scheme = "ws"

    def start(self, port: int) -> None:
        self.server = serve(
            self._handle, "127.0.0.1", port, process_request=self._refuse, close_timeout=1
        )
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _refuse(self, _connection: Any, _request: Any) -> Any:
        self.before()
        status = self.answers.pop(0) if self.answers else 200
        if status == 200:
            return None
        headers, body = self.refusal()
        return Response(
            status, "No", Headers({**headers, "Content-Length": str(len(body))}), body.encode()
        )

    def _handle(self, connection: Any) -> None:
        if connection.response.status_code != 101:
            return  # refused above; websockets 12 comes here all the same
        stream = Stream(connection.request.path, connection.send, connection.close)
        stream.authorization = stream.query.get("token", "")
        self.streams.append(stream)
        try:
            for message in connection:
                stream.commands.append(json.loads(message))
        except Exception:  # noqa: BLE001
            pass
        stream.is_gone.set()

    def stop(self) -> None:
        self.server.shutdown()
        for stream in self.streams:
            stream.close()


class Listener:
    """A client of either kind whose events() runs in a thread and fills ``seen``."""

    def __init__(self, kind: str, server: SseServer, **options: Any) -> None:
        settings: dict[str, Any] = {"token": "t", "reconnect_delay": 0.02, **options}
        self.is_async = kind.startswith("async")
        self.client: Any
        if kind in ("sse", "async-sse"):
            cls: Any = AsyncSSEClient if self.is_async else SSEClient
            self.client = cls(server.url, settings.pop("token"), **settings)
        elif kind in ("ws", "async-ws"):
            cls = AsyncWebSocketClient if self.is_async else WebSocketClient
            self.client = cls(
                WebSocketConnectionOptions(ws_url=server.url, max_reconnect_delay=0.1, **settings)
            )
        else:
            self.client = SpooledRealtime(
                SpooledRealtimeOptions(
                    base_url=server.url.replace("ws:", "http:"),
                    type="sse" if kind == "unified-sse" else "websocket",
                    max_reconnect_delay=0.1,
                    **settings,
                )
            )
        self.kind = kind
        self.seen: list[Any] = []
        self.error: BaseException | None = None
        self.loop = asyncio.new_event_loop() if self.is_async else None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            if self.loop is not None:
                try:
                    self.loop.run_until_complete(self._drain())
                finally:
                    # Let the close() that a test waits for return as well.
                    self.loop.run_until_complete(asyncio.sleep(0.1))
            elif self.kind == "ws":  # handlers only, there is no events()
                self.client.on_event(self.seen.append)
                self.client.connect()
            else:
                for event in self.client.events():
                    self.seen.append(event)
        except BaseException as error:  # noqa: BLE001 - the tests look at it
            self.error = error

    async def _drain(self) -> None:
        async for event in self.client.events():
            self.seen.append(event)

    def start(self) -> Listener:
        self.thread.start()
        return self

    def call(self, name: str, *args: Any) -> Any:
        method = getattr(self.client, name)
        if self.loop is None:
            return method(*args)
        return asyncio.run_coroutine_threadsafe(method(*args), self.loop).result(10)

    def end(self) -> None:
        name = "close" if "sse" in self.kind and not self.kind.startswith("unified") else None
        if self.loop is None:
            getattr(self.client, name or "disconnect")()
        elif self.loop.is_running():
            self.call(name or "disconnect")

    def jobs(self) -> list[str]:
        return [event.data["job_id"] for event in list(self.seen) if event.type == "job.created"]


ALL = ["sse", "async-sse", "ws", "async-ws", "unified-sse", "unified-ws"]
UNIFIED = ["unified-sse", "unified-ws"]


@pytest.fixture
def connect() -> Iterator[Callable[..., tuple[Any, Listener]]]:
    made: list[tuple[Any, Listener]] = []

    def build(kind: str, **options: Any) -> tuple[Any, Listener]:
        server = WsServer() if kind.endswith("ws") else SseServer()
        listener = Listener(kind, server, **options)
        made.append((server, listener))
        return server, listener

    yield build
    for server, listener in made:
        listener.end()
        server.stop()


# ─────────────────────────────────────────────────────────────────────────────
# Staying connected
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ALL)
def test_an_orderly_close_by_the_server_is_a_drop(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    for number in range(3):
        wait_for(lambda n=number: len(server.streams) == n + 1, "the client connects again")
        server.streams[-1].send(created(f"j{number}"))
        wait_for(lambda n=number: len(listener.jobs()) == n + 1, "the event arrives")
        server.streams[-1].close()
    assert listener.jobs() == ["j0", "j1", "j2"]


@pytest.mark.parametrize("kind", ALL)
def test_reconnecting_goes_on_until_the_server_is_back(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.stop()
    time.sleep(1.5)  # more than ten attempts at these delays
    server.start(server.port)
    wait_for(lambda: len(server.streams) == 2, "connected again")
    server.streams[-1].send(created("after"))
    wait_for(lambda: listener.jobs() == ["after"], "the event arrives")


@pytest.mark.parametrize("answer", ["nobody", "proxy"])
@pytest.mark.parametrize("kind", ALL)
def test_a_first_attempt_that_fails_is_the_last(connect: Any, kind: str, answer: str) -> None:
    server, listener = connect(kind)
    states: list[str] = []
    listener.client.on_state_change(lambda state: states.append(state.value))
    if answer == "nobody":
        server.stop()
    else:
        server.is_proxy, server.answers = True, [502]
    listener.start()
    listener.thread.join(15)
    assert not listener.thread.is_alive(), "events() goes on"
    assert listener.error is not None
    assert "reconnecting" not in states
    assert listener.client.state.value == "disconnected"
    if answer == "nobody":
        server.start(server.port)
    # A program that falls back to polling now must not get events as well.
    time.sleep(0.4)
    assert server.streams == []
    assert not [t for t in threading.enumerate() if t.name == "spooled-realtime" and t.is_alive()]


@pytest.mark.parametrize("kind", ["ws", "unified-ws", "unified-sse"])
def test_connect_raises_and_stops(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    server.is_proxy, server.answers = True, [502]
    with pytest.raises(Exception, match=r".+"):
        listener.client.connect()
    assert listener.client.state.value == "disconnected"
    time.sleep(0.3)
    assert server.streams == []
    listener.client.connect()
    wait_for(lambda: server.streams, "a second connect() starts anew")


def test_a_connection_in_the_background_reports_its_failure(connect: Any) -> None:
    server, listener = connect("ws")
    server.is_proxy, server.answers = True, [502]
    listener.client.on_event(listener.seen.append)
    listener.client.connect_async()
    wait_for(lambda: listener.client.last_error is not None, "last_error")
    assert listener.client.state.value == "disconnected"
    wait_for(lambda: [event.type for event in listener.seen] == ["error"], "the error event")
    assert listener.seen[0].data["status_code"] == 502


@pytest.mark.parametrize("kind", ALL)
def test_going_on_after_a_failed_first_attempt_is_an_option(connect: Any, kind: str) -> None:
    server, listener = connect(kind, retry_first_connect=True)
    server.stop()
    listener.start()
    time.sleep(0.3)
    server.start(server.port)
    wait_for(lambda: server.streams, "connected after all")
    server.streams[-1].send(created("late"))
    wait_for(lambda: listener.jobs() == ["late"], "the event arrives")
    if kind == "ws":  # connect() still says that its own attempt failed
        assert isinstance(listener.error, OSError)
    else:
        assert listener.error is None


@pytest.mark.parametrize("kind", ALL)
def test_giving_up_is_reported(connect: Any, kind: str) -> None:
    server, listener = connect(kind, max_reconnect_attempts=2)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.stop()
    if kind == "ws":
        wait_for(lambda: listener.client.last_error is not None, "last_error")
    else:
        listener.thread.join(15)
        assert not listener.thread.is_alive(), "events() still blocks"
        assert listener.error is not None
    assert listener.client.state.value == "disconnected"


@pytest.mark.parametrize("kind", ["ws", "async-ws", *UNIFIED])
def test_a_greeting_does_not_make_a_connection_healthy(connect: Any, kind: str) -> None:
    """The API sends a ping with every new connection, also when it closes it at once."""
    server, listener = connect(kind, max_reconnect_attempts=2)
    listener.start()
    for number in range(3):
        wait_for(lambda n=number: len(server.streams) == n + 1, "the client connects")
        server.streams[-1].send(json.dumps({"type": "Ping", "data": {}}))
        wait_for(
            lambda n=number: [event.type for event in listener.seen].count("ping") == n + 1,
            "the ping arrives",
        )
        server.streams[-1].close()
    wait_for(lambda: listener.client.state.value == "disconnected", "it gives up", 3)
    assert len(server.streams) == 3


def test_a_certificate_that_is_not_valid_now_is_an_outage() -> None:
    assert not _core.is_final(ssl.SSLCertVerificationError(1, "certificate has expired"))
    assert _core.is_final(ValueError("not an address"))


@pytest.mark.parametrize("kind", ALL)
def test_a_refused_token_ends_it(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.answers = [401] * 10
    server.streams[-1].close()
    if kind == "ws":
        wait_for(lambda: listener.client.last_error is not None, "last_error")
        error = listener.client.last_error
        assert [event.type for event in listener.seen] == ["error"]
    else:
        listener.thread.join(15)
        assert not listener.thread.is_alive(), "events() still blocks"
        error = listener.error
    assert isinstance(error, AuthenticationError)
    assert len(server.answers) == 9  # asked once, not again and again


@pytest.mark.parametrize("status", [404, 403, 401])
@pytest.mark.parametrize("kind", ALL)
def test_the_page_of_a_proxy_is_an_outage(connect: Any, kind: str, status: int) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.is_proxy = True
    server.answers = [status] * 3
    server.streams[-1].close()
    wait_for(lambda: len(server.streams) == 2 or not listener.thread.is_alive(), "again", 5)
    wait_for(lambda: len(server.streams) == 2, "connected again")
    server.streams[-1].send(created("after"))
    wait_for(lambda: listener.jobs() == ["after"], "the event arrives")
    assert listener.error is None


@pytest.mark.parametrize("kind", ["ws", "unified-ws", "async-ws"])
def test_a_refused_handshake_is_caught_as_before(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    server.answers = [401]
    listener.start()
    wait_for(lambda: listener.error is not None, "connect() raises")
    assert isinstance(listener.error, AuthenticationError)
    # What a program for older versions of the SDK catches.
    assert isinstance(listener.error, websockets.exceptions.InvalidHandshake)
    assert listener.error.status_code == 401
    assert "refused" in str(listener.error) or "Token expired" in str(listener.error)


@pytest.mark.parametrize("kind", ["sse", "async-sse", "ws", "async-ws"])
def test_a_token_function_is_asked_for_every_connection(connect: Any, kind: str) -> None:
    tokens = iter(["one", "two", "three"])
    server, listener = connect(kind, token=lambda: next(tokens))
    listener.start()
    wait_for(lambda: len(server.streams) == 1, "connected")
    server.streams[-1].close()
    wait_for(lambda: len(server.streams) == 2, "connected again")
    assert [stream.authorization for stream in server.streams] == ["one", "two"]


@pytest.mark.parametrize("kind", ["async-sse", "async-ws"])
def test_the_token_function_of_an_async_client_may_be_async(connect: Any, kind: str) -> None:
    tokens = iter(["one", "two", "three"])

    async def token() -> str:
        await asyncio.sleep(0)
        return next(tokens)

    server, listener = connect(kind, token=token)
    listener.start()
    wait_for(lambda: len(server.streams) == 1, "connected")
    server.streams[-1].close()
    wait_for(lambda: len(server.streams) == 2, "connected again")
    assert [stream.authorization for stream in server.streams] == ["one", "two"]


@pytest.mark.parametrize("kind", UNIFIED)
def test_a_failed_connect_says_that_it_goes_on(connect: Any, kind: str) -> None:
    server, listener = connect(kind, retry_first_connect=True)
    server.stop()
    with pytest.raises(Exception, match=r".+"):
        listener.client.connect()
    assert listener.client.state.value == "reconnecting"
    with listener.client:  # no error here: it was asked to go on
        assert listener.client.state.value == "reconnecting"
    assert listener.client.state.value == "disconnected"


@pytest.mark.parametrize("kind", UNIFIED)
def test_a_refused_token_is_renewed_once(connect: Any, kind: str) -> None:
    current = ["old"]
    server, listener = connect(
        kind,
        token_provider=lambda: current[0],
        on_token_refused=lambda: current.__setitem__(0, "new"),
    )
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.answers = [401]
    server.streams[-1].close()
    wait_for(lambda: len(server.streams) == 2, "connected with the new token")
    assert server.streams[-1].authorization == "new"


# ─────────────────────────────────────────────────────────────────────────────
# Disconnecting
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ALL)
def test_disconnect_leaves_nothing_behind(connect: Any, kind: str) -> None:
    before = set(threading.enumerate())
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    time.sleep(0.1)  # the reader waits for data now
    began = time.monotonic()
    listener.end()
    wait_for(lambda: server.streams[0].is_gone.is_set(), "the server sees it", timeout=5)
    listener.thread.join(5)
    assert not listener.thread.is_alive()
    assert time.monotonic() - began < 5
    assert listener.error is None
    left = [
        thread
        for thread in set(threading.enumerate()) - before
        if "spooled" in thread.name or "_receive_loop" in thread.name
    ]
    assert left == []
    time.sleep(0.3)
    assert len(server.streams) == 1


@pytest.mark.parametrize("kind", ALL)
def test_disconnect_during_a_reconnect_attempt_sticks(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    answering, release = threading.Event(), threading.Event()

    def before() -> None:
        answering.set()
        release.wait(10)

    server.before = before
    server.streams[-1].close()
    assert answering.wait(10)
    listener.end()
    release.set()
    time.sleep(0.5)
    assert listener.client.state.value == "disconnected"
    assert server.open_streams == []


@pytest.mark.parametrize("kind", [*UNIFIED, "ws"])
def test_a_new_connection_is_not_touched_by_the_old_one(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    client = listener.client
    seen: list[Any] = []
    client.on_event(seen.append)
    for number in range(5):
        client.connect()
        wait_for(lambda n=number: len(server.streams) == n + 1, "connected")
        if number < 4:
            client.disconnect()
    time.sleep(0.3)
    assert len(server.open_streams) == 1
    server.open_streams[0].send(created("once"))
    wait_for(lambda: seen, "the event arrives")
    time.sleep(0.1)
    assert len(seen) == 1


@pytest.mark.parametrize("kind", ["ws", "unified-ws", "unified-sse", "sse"])
def test_disconnect_says_so_before_the_socket_is_closed(
    connect: Any, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    wait_for(lambda: listener.client.state.value == "connected", "the state")
    release = threading.Event()
    owner, name = {
        "ws": (_core.WebSocketLink, "close"),
        "unified-ws": (_core.WebSocketLink, "close"),
        "unified-sse": (unified, "end_stream"),
        "sse": (sse, "end_stream"),
    }[kind]
    close = getattr(owner, name)

    def slow(*args: Any) -> None:
        release.wait(10)
        close(*args)

    monkeypatch.setattr(owner, name, slow)
    ending = threading.Thread(target=listener.end, daemon=True)
    ending.start()
    try:
        wait_for(lambda: listener.client.state.value == "disconnected", "the state", timeout=5)
        assert ending.is_alive()
    finally:
        release.set()
    ending.join(10)


@pytest.fixture
def vanishing() -> Iterator[Any]:
    """A server that accepts every WebSocket and never says another word."""
    listener = socket.create_server(("127.0.0.1", 0))
    accepted: list[socket.socket] = []

    def serve_all() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            head = connection.recv(4096).decode().split("\r\n")
            key = next(v for v in head if v.lower().startswith("sec-websocket-key")).split(": ")[1]
            proof = hashlib.sha1(  # what the protocol asks for
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()
            connection.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade"
                b"\r\nSec-WebSocket-Accept: " + base64.b64encode(proof) + b"\r\n\r\n"
            )
            accepted.append(connection)

    threading.Thread(target=serve_all, daemon=True).start()
    url = f"ws://127.0.0.1:{listener.getsockname()[1]}"
    yield SimpleNamespace(url=url, accepted=accepted)
    listener.close()
    for connection in accepted:
        connection.close()


@pytest.mark.parametrize("kind", ["ws", "async-ws"])
def test_disconnect_does_not_wait_long_for_a_server_that_vanished(
    connect: Any, vanishing: Any, kind: str
) -> None:
    _, listener = connect(kind)
    listener.client._options.ws_url = vanishing.url
    listener.start()
    wait_for(lambda: listener.client.state.value == "connected", "connected")
    began = time.monotonic()
    listener.end()
    assert time.monotonic() - began < 6  # the package waits 10 seconds by default


@pytest.mark.parametrize("kind", ["ws", "unified-ws"])
def test_a_server_that_vanished_is_noticed(
    connect: Any, vanishing: Any, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_core, "QUIET_SECONDS", 0.2)
    monkeypatch.setattr(_core, "PONG_SECONDS", 0.2)
    _, listener = connect(kind)
    listener.client._options.ws_url = vanishing.url
    listener.start()
    wait_for(lambda: len(vanishing.accepted) == 2, "connected again")


@pytest.mark.parametrize("kind", ["ws", "unified-ws"])
def test_a_quiet_server_keeps_its_connection(
    connect: Any, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_core, "QUIET_SECONDS", 0.1)
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    time.sleep(3.5)  # three looks at the clock
    assert len(server.streams) == 1
    server.streams[0].send(created("late"))
    wait_for(lambda: "late" in [e.data.get("job_id") for e in listener.seen], "the event arrives")


@pytest.mark.parametrize("kind", ["ws", "unified-ws", "unified-sse"])
def test_a_subscription_made_while_connecting_reaches_the_server(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    client = listener.client
    client.subscribe(SubscriptionFilter(queue="a"))
    connection = client._connection
    open_link = connection._open_link

    def open_and_subscribe() -> Any:
        link = open_link()
        client.subscribe(SubscriptionFilter(queue="b"))
        return link

    connection._open_link = open_and_subscribe
    client.connect()
    if kind == "unified-sse":  # two filters take the stream of all events
        wait_for(lambda: [s.query for s in server.open_streams] == [{}], "the right stream")
    else:
        wait_for(lambda: server.streams, "connected")
        wait_for(
            lambda: [c["queue"] for c in server.streams[0].commands] == ["a", "b"], "the command"
        )


def test_a_disconnect_just_before_a_pause_ends_the_thread(connect: Any) -> None:
    server, listener = connect("unified-ws", reconnect_delay=30.0)
    client = listener.client
    client._connection._max_delay = 30.0
    client.connect()
    session = client._connection._session
    clear = session.wake.clear

    def disconnect_first() -> None:
        session.wake.clear = clear
        threading.Thread(target=client.disconnect, daemon=True).start()
        assert session.closed.wait(10)
        time.sleep(0.1)  # its wake.set() came before this clear()
        clear()

    session.wake.clear = disconnect_first
    server.stop()
    wait_for(lambda: not session.thread.is_alive(), "the thread ends", timeout=5)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("kind", ["ws", *UNIFIED])
def test_a_handler_cannot_end_the_connection_by_an_exception(connect: Any, kind: str) -> None:
    broken = threading.Event()

    def debug(_text: str, _data: Any) -> None:
        if broken.is_set():
            raise ValueError("debug")

    server, listener = connect(kind, debug=debug)
    client = listener.client
    client.on("job.created", lambda _data: sys.exit(1))
    client.on_event(listener.seen.append)
    client.connect()
    wait_for(lambda: server.streams, "connected")
    broken.set()

    def exit_there(_state: Any) -> None:
        if threading.current_thread().name == "spooled-realtime":
            sys.exit(1)

    client.on_state_change(exit_there)
    server.streams[0].send(created("one"))
    server.streams[0].send(frame("Ping"))
    wait_for(lambda: listener.seen, "the reader goes on")
    server.streams[0].close()
    wait_for(lambda: len(server.streams) == 2, "connected again")


def test_a_handler_may_disconnect(connect: Any) -> None:
    server, listener = connect("unified-ws")
    client = listener.client
    client.on("job.created", lambda _data: client.disconnect())
    listener.start()
    wait_for(lambda: server.streams, "connected")
    server.streams[0].send(created("j"))
    listener.thread.join(5)
    assert not listener.thread.is_alive()
    assert client.state.value == "disconnected"


# ─────────────────────────────────────────────────────────────────────────────
# Filters
# ─────────────────────────────────────────────────────────────────────────────


def publish(server: Any, *queues: str) -> None:
    """An old server: it sends every event on every stream without a filter."""
    for stream in server.open_streams:
        for queue in queues:
            if stream.query.get("queue", queue) == queue:
                stream.send(created(f"job-{queue}", queue))


@pytest.mark.parametrize("kind", UNIFIED)
def test_several_filters_and_an_empty_list(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    client = listener.client
    client.connect()
    client.on_event(listener.seen.append)
    a, b = SubscriptionFilter(queue="a"), SubscriptionFilter(queue="b")

    def round_of(expected: list[str], streams: int) -> None:
        # A second filter takes a new SSE stream; on a WebSocket it is a command.
        wait_for(lambda: len(server.streams) == streams, f"stream {streams} is open")
        wait_for(lambda: server.open_streams == [server.streams[-1]], "the others are closed")
        listener.seen.clear()
        publish(server, "a", "b", "c")
        time.sleep(0.2)
        assert listener.jobs() == expected

    is_sse = kind == "unified-sse"
    round_of(["job-a", "job-b", "job-c"], 1)
    client.subscribe(a)
    round_of(["job-a"], 2 if is_sse else 1)
    client.subscribe(b)
    round_of(["job-a", "job-b"], 3 if is_sse else 1)
    server.streams[-1].close()
    last = 4 if is_sse else 2
    round_of(["job-a", "job-b"], last)
    client.unsubscribe(a)
    round_of(["job-b"], last)
    client.unsubscribe(b)
    round_of([], last)


@pytest.mark.parametrize("kind", UNIFIED)
def test_the_filter_of_connect_survives_a_reconnect(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.client.on_event(listener.seen.append)
    listener.client.connect(SubscriptionFilter(queue="a"))
    wait_for(lambda: server.streams, "connected")
    server.streams[0].close()
    wait_for(lambda: len(server.open_streams) == 1 and len(server.streams) == 2, "again")
    if kind == "unified-ws":
        wait_for(lambda: server.streams[1].commands, "subscribed again")
        assert server.streams[1].commands == [{"cmd": "subscribe", "queue": "a"}]
    else:
        assert server.streams[1].query == {"queue": "a"}
    publish(server, "a", "b")
    wait_for(lambda: listener.seen, "the event arrives")
    time.sleep(0.1)
    assert listener.jobs() == ["job-a"]


def frame(name: str, **data: Any) -> str:
    return json.dumps({"type": name, "data": {"timestamp": "2026-12-24T01:02:03Z", **data}})


@pytest.mark.parametrize("kind", [*UNIFIED, "ws", "async-ws"])
def test_a_filter_drops_only_what_belongs_to_something_else(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    if kind == "async-ws":  # nothing can be awaited on its loop before the start
        listener.client._filters.add(SubscriptionFilter(queue="a"))
    else:
        listener.client.subscribe(SubscriptionFilter(queue="a"))
    if kind.startswith("unified"):
        listener.client.subscribe(SubscriptionFilter(job_id="j"))
    listener.start()
    wait_for(lambda: server.streams, "connected")
    for message in [
        frame("Ping"),
        frame("SystemHealth", database=True, redis=True),
        frame("WorkerHeartbeat", worker_id="w", status="healthy", current_job_id="other"),
        frame("WorkerDeregistered", worker_id="w"),
        frame("QueueStats", queue_name="b", pending=1),
        created("other", "b"),
        created("last"),
    ]:
        server.streams[-1].send(message)
    wait_for(lambda: listener.jobs()[-1:] == ["last"], "the events arrive")
    assert [event.type for event in listener.seen] == [
        "ping",
        "system.health",
        "worker.heartbeat",
        "worker.deregistered",
        "job.created",
    ]


@pytest.mark.parametrize("kind", UNIFIED)
def test_a_ping_arrives_without_any_filter_left(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.client.subscribe(SubscriptionFilter(queue="a"))
    listener.start()
    wait_for(lambda: server.streams, "connected")
    listener.client.unsubscribe(SubscriptionFilter(queue="a"))
    server.streams[-1].send(created("a"))
    server.streams[-1].send(frame("Ping"))
    wait_for(lambda: listener.seen, "the ping arrives")
    assert [event.type for event in listener.seen] == ["ping"]


def test_a_second_sse_subscription_keeps_one_stream_and_one_reader(connect: Any) -> None:
    server, listener = connect("unified-sse")
    client = listener.client
    client.connect()
    for name in "abcd":
        client.subscribe(SubscriptionFilter(queue=name))
    wait_for(lambda: len(server.open_streams) == 1, "the older streams are closed")
    readers = [t for t in threading.enumerate() if t.name == "spooled-realtime" and t.is_alive()]
    assert len(readers) == 1
    assert client.state.value == "connected"


@pytest.mark.parametrize("kind", ["ws", "unified-ws", "async-ws"])
def test_an_unsubscribe_leaves_the_other_filters_on_the_server(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    commands = server.streams[0].commands
    queue, both = SubscriptionFilter(queue="a"), SubscriptionFilter(queue="a", job_id="j")
    listener.call("subscribe", queue)
    listener.call("subscribe", both)
    listener.call("unsubscribe", queue)
    # The server reads the unsubscribe as "everything with queue a".
    wait_for(lambda: len(commands) == 4, "the other filter is sent again")
    assert commands[2:] == [
        {"cmd": "unsubscribe", "queue": "a"},
        {"cmd": "subscribe", "queue": "a", "job_id": "j"},
    ]


@pytest.mark.parametrize("kind", ["unified-sse", "sse", "async-sse"])
def test_a_finished_job_ends_the_iterator(connect: Any, kind: str) -> None:
    options = {} if kind == "unified-sse" else {"job_id": "j 1"}
    server, listener = connect(kind, **options)
    if kind == "unified-sse":
        listener.client.subscribe(SubscriptionFilter(job_id="j 1"))
    listener.start()
    wait_for(lambda: server.streams, "connected")
    assert server.streams[0].path == "/api/v1/events/jobs/j%201"
    server.streams[0].send(finished("j 1"))
    listener.thread.join(5)
    assert not listener.thread.is_alive()
    assert listener.error is None
    assert [event.data["new_status"] for event in listener.seen] == ["completed"]


# ─────────────────────────────────────────────────────────────────────────────
# Details
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["sse", "async-sse", "unified-sse"])
def test_unusual_line_separators_inside_an_event(connect: Any, kind: str) -> None:
    server, listener = connect(kind)
    listener.start()
    wait_for(lambda: server.streams, "connected")
    name = "a\u2028b\u2029c\u0085d"
    server.streams[0].send(created(name))
    wait_for(lambda: listener.jobs() == [name], "the event arrives whole")


@pytest.mark.parametrize("kind", ["ws", "unified-ws"])
def test_the_debug_hook_does_not_see_the_token(connect: Any, kind: str) -> None:
    lines: list[str] = []
    server, listener = connect(
        kind, token="secret-token", debug=lambda text, data: lines.append(f"{text} {data}")
    )
    listener.client.connect()
    wait_for(lambda: server.streams, "connected")
    assert lines
    assert "secret-token" not in "".join(lines)


def test_a_timestamp_with_nine_digits() -> None:
    from spooled.realtime import RealtimeEvent

    event = RealtimeEvent.from_server_event(
        "JobCreated", {"timestamp": "2026-12-24T01:02:03.123456789+00:00"}
    )
    assert event is not None
    assert event.timestamp is not None
    assert event.timestamp.isoformat() == "2026-12-24T01:02:03.123456+00:00"
    short = RealtimeEvent.from_server_event("Ping", {"timestamp": "2026-12-24T01:02:03.5Z"})
    assert short is not None
    assert short.timestamp is not None
    assert short.timestamp.microsecond == 500000


def test_a_second_iterator_of_one_async_client_is_refused(connect: Any) -> None:
    server, listener = connect("async-ws")

    async def count(seen: list[Any]) -> None:
        async for event in listener.client.events():
            seen.append(event)

    async def main() -> None:
        await listener.client.connect()
        seen: list[Any] = []
        reader = asyncio.ensure_future(count(seen))
        await asyncio.sleep(0.1)
        with pytest.raises(RuntimeError, match="Another events"):
            await count([])
        for number in range(200):
            server.streams[-1].send(created(f"job-{number}"))
            if seen:
                break
            await asyncio.sleep(0.05)
        assert seen
        assert len(server.streams) == 1
        await listener.client.disconnect()
        await asyncio.wait_for(reader, 5)

    asyncio.run(main())

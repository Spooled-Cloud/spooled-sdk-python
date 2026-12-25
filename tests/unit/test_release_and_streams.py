"""REST ``release``, gRPC ``release`` and ``on_connected``, worker pages, first sign-in,
two ``events()`` loops."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from concurrent import futures
from typing import Any, get_args

import grpc
import httpx
import pytest
import respx

from spooled import AsyncSpooledClient, SpooledClient
from spooled.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NetworkError,
)
from spooled.grpc import StreamOptions
from spooled.grpc.stubs import spooled_pb2 as pb
from spooled.grpc.stubs import spooled_pb2_grpc as pb_grpc
from spooled.types import JobSummary, Schedule, WebhookEvent
from spooled.worker import SpooledWorker

KEY = "sp_test_xxxxxxxxxxxxxxxxxxxx"
API = "https://api.spooled.cloud/api/v1"
LEASE = {"worker_id": "w", "lease_id": "l"}


@respx.mock
def test_release_sends_the_worker_and_the_lease() -> None:
    route = respx.post(f"{API}/jobs/j/release").respond(200, json={"success": True})
    with SpooledClient(api_key=KEY) as client:
        assert client.jobs.release("j", LEASE).success
    assert json.loads(route.calls[0].request.content) == LEASE


@respx.mock
def test_a_refusal_after_a_lost_answer_is_a_success() -> None:
    respx.post(f"{API}/jobs/j/release").mock(
        side_effect=[
            httpx.ReadError("dropped"),
            httpx.Response(409, json={"code": "LEASE_EXPIRED", "message": "Job lease expired"}),
        ]
    )
    with SpooledClient(api_key=KEY, retry={"base_delay": 0.01}) as client:
        assert client.jobs.release("j", LEASE).success


@respx.mock
def test_a_second_release_is_a_conflict() -> None:
    respx.post(f"{API}/jobs/j/release").respond(
        409, json={"code": "LEASE_EXPIRED", "message": "Job lease expired"}
    )

    async def run() -> None:
        async with AsyncSpooledClient(api_key=KEY) as client:
            with pytest.raises(ConflictError):
                await client.jobs.release("j", LEASE)

    asyncio.run(run())


@respx.mock
def test_workers_list_pages() -> None:
    route = respx.get(f"{API}/workers").respond(200, json=[], headers={"X-Has-More": "true"})
    with SpooledClient(api_key=KEY) as client:
        page = client.workers.list({"limit": 2, "offset": 4})
    assert page.has_more is True
    assert dict(route.calls[0].request.url.params) == {"limit": "2", "offset": "4"}


# ── gRPC ──


class Server(pb_grpc.QueueServiceServicer):  # type: ignore[misc]
    def __init__(self) -> None:
        self.released: list[Any] = []
        self.answer = threading.Event()
        self.done = threading.Event()
        self.refuse = False

    def Release(self, request: Any, context: Any) -> Any:  # noqa: N802
        self.released.append(request)
        return pb.ReleaseResponse(success=True)

    def StreamJobs(self, request: Any, context: Any) -> Iterator[Any]:  # noqa: N802
        self.answer.wait(10)
        if self.refuse:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "no")
        context.send_initial_metadata(())  # as the real server does at once
        self.done.wait(10)
        yield pb.Job(id="one", queue_name="q")


@pytest.fixture
def server() -> Iterator[tuple[Server, Any]]:
    service = Server()
    running = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    pb_grpc.add_QueueServiceServicer_to_server(service, running)
    port = running.add_insecure_port("127.0.0.1:0")
    running.start()
    with SpooledClient(api_key=KEY, grpc_address=f"127.0.0.1:{port}") as client:
        yield service, client.grpc.queue
    service.answer.set()
    service.done.set()
    running.stop(0).wait()


def test_grpc_release(server: tuple[Server, Any]) -> None:
    service, queue = server
    assert queue.release("j", "w", lease_id="l").success
    assert service.released[0] == pb.ReleaseRequest(job_id="j", worker_id="w", lease_id="l")


def test_on_connected_waits_for_the_answer_of_the_server(server: tuple[Server, Any]) -> None:
    service, queue = server
    connected = threading.Event()
    stream = queue.stream_jobs("q", "w", options=StreamOptions(on_connected=connected.set))
    assert not connected.wait(0.3)  # opened, not answered
    service.answer.set()
    assert connected.wait(20)  # and no job has come yet
    service.done.set()
    assert next(iter(stream)).id == "one"


def test_on_connected_is_not_called_for_a_refused_stream(server: tuple[Server, Any]) -> None:
    service, queue = server
    service.refuse = True
    connected = threading.Event()
    stream = queue.stream_jobs("q", "w", options=StreamOptions(on_connected=connected.set))
    service.answer.set()
    with pytest.raises(AuthenticationError):
        next(iter(stream))
    assert not connected.wait(1)


# ── realtime ──


@respx.mock
def test_realtime_with_retry_first_connect_survives_an_outage_at_sign_in() -> None:
    respx.post(f"{API}/auth/login").mock(side_effect=httpx.ConnectError("away"))
    with SpooledClient(api_key=KEY, retry={"max_retries": 0}) as client:
        assert client.realtime(retry_first_connect=True) is not None
        with pytest.raises(NetworkError):
            client.realtime()

    async def run() -> None:
        async with AsyncSpooledClient(api_key=KEY, retry={"max_retries": 0}) as client:
            assert await client.realtime(retry_first_connect=True) is not None

    asyncio.run(run())


@respx.mock
def test_realtime_with_retry_first_connect_still_rejects_a_refused_key() -> None:
    respx.post(f"{API}/auth/login").respond(401, json={"code": "UNAUTHORIZED", "message": "no"})
    with SpooledClient(api_key=KEY) as client, pytest.raises(AuthenticationError):
        client.realtime(retry_first_connect=True)


def test_a_second_events_loop_is_refused() -> None:
    websockets = pytest.importorskip("websockets")
    from spooled.realtime import AsyncWebSocketClient, WebSocketConnectionOptions

    connections: list[Any] = []

    async def serve(ws: Any, *_path: Any) -> None:
        connections.append(ws)
        await ws.wait_closed()

    async def event() -> None:
        for ws in connections:
            await ws.send(
                json.dumps({"type": "Ping", "data": {"timestamp": "2026-01-01T00:00:00Z"}})
            )

    async def run() -> None:
        async with websockets.serve(serve, "127.0.0.1", 0) as running:
            port = running.sockets[0].getsockname()[1]
            client = AsyncWebSocketClient(
                WebSocketConnectionOptions(ws_url=f"ws://127.0.0.1:{port}", token="t")
            )
            seen: list[str] = []
            client.on_event(lambda e: seen.append(e.type))
            await client.connect()
            first = client.events()
            waiting = asyncio.ensure_future(first.__anext__())
            await asyncio.sleep(0.05)
            with pytest.raises(RuntimeError, match="Another events"):
                await client.events().__anext__()
            await event()
            await asyncio.wait_for(waiting, 10)
            # The first loop holds its event: another may take over, on the same
            # connection, and the first one is then the second reader.
            taking = asyncio.ensure_future(client.events().__anext__())
            await asyncio.sleep(0.05)
            with pytest.raises(RuntimeError, match="Another events"):
                await first.__anext__()
            await event()
            await asyncio.wait_for(taking, 10)
            assert len(seen) == 2
            assert len(connections) == 1
            await client.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("is_async", [False, True])
def test_realtime_connects_once_the_api_is_back(is_async: bool) -> None:
    pytest.importorskip("websockets")
    from tests.unit.test_realtime_connection import WsServer, created, wait_for

    server = WsServer()
    server.stop()
    up = threading.Event()

    def login(_request: Any) -> httpx.Response:
        if not up.is_set():
            raise httpx.ConnectError("away")
        return httpx.Response(
            200,
            json={
                "access_token": "jwt",
                "refresh_token": "r",
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_expires_in": 86400,
            },
        )

    seen: list[str] = []

    def listen(realtime: Any) -> None:
        with pytest.raises(NetworkError):
            realtime.connect()  # the first attempt, which the client follows up
        for event in realtime.events():
            if event.type == "job.created":
                seen.append(event.data["job_id"])
                return

    def bring_up() -> None:
        time.sleep(0.3)
        server.start(server.port)
        up.set()
        wait_for(lambda: server.streams, "connected after all", 30)
        assert server.streams[-1].authorization == "jwt"
        server.streams[-1].send(created("late"))

    options: dict[str, Any] = {
        "api_key": KEY,
        "ws_url": server.url,
        "retry": {"max_retries": 0},
        "circuit_breaker": {"enabled": False},
    }
    realtimes: list[Any] = []
    with respx.mock:
        respx.post(f"{API}/auth/login").mock(side_effect=login)
        helper = threading.Thread(target=bring_up, daemon=True)
        if is_async:

            async def run() -> None:
                async with AsyncSpooledClient(**options) as client:
                    realtime = await client.realtime(
                        retry_first_connect=True, reconnect_delay=0.05, max_reconnect_delay=0.1
                    )
                    realtimes.append(realtime)
                    helper.start()
                    await asyncio.wait_for(asyncio.to_thread(listen, realtime), 40)

            asyncio.run(run())
        else:
            with SpooledClient(**options) as client:
                realtime = client.realtime(
                    retry_first_connect=True, reconnect_delay=0.05, max_reconnect_delay=0.1
                )
                realtimes.append(realtime)
                helper.start()
                listening = threading.Thread(target=listen, args=(realtime,), daemon=True)
                listening.start()
                listening.join(40)
    for realtime in realtimes:
        realtime.disconnect()
    server.stop()
    assert seen == ["late"]


@respx.mock
def test_a_stopping_worker_sends_the_release_over_the_real_client() -> None:
    """The worker joined to ``client.jobs.release``: what reaches the wire."""
    asked, answer = threading.Event(), threading.Event()
    job = {
        "id": "job-1",
        "queue_name": "q",
        "payload": {},
        "retry_count": 0,
        "max_retries": 3,
        "timeout_seconds": 60,
        "lease_id": "lease-abc",
    }

    def claim(_request: Any) -> httpx.Response:
        if asked.is_set():
            return httpx.Response(200, json={"jobs": []})
        asked.set()
        answer.wait(10)
        return httpx.Response(200, json={"jobs": [job]})

    respx.post(f"{API}/workers/register").respond(
        200,
        json={
            "id": "w-1",
            "queue_name": "q",
            "heartbeat_interval_secs": 30,
            "lease_duration_secs": 30,
        },
    )
    respx.post(f"{API}/jobs/claim").mock(side_effect=claim)
    release = respx.post(f"{API}/jobs/job-1/release").respond(200, json={"success": True})
    respx.post(f"{API}/workers/w-1/deregister").respond(200, json={})
    ran: list[str] = []
    with SpooledClient(api_key=KEY) as client:
        worker = SpooledWorker(client, "q", poll_interval=0.02)
        worker.process(lambda ctx: ran.append(ctx.job_id))
        running = threading.Thread(target=worker.start, daemon=True)
        running.start()
        assert asked.wait(10)
        stopper = threading.Thread(target=worker.stop, daemon=True)
        stopper.start()
        deadline = time.monotonic() + 10
        while worker.state != "stopping" and time.monotonic() < deadline:
            time.sleep(0.01)
        answer.set()
        stopper.join(20)
        running.join(20)
    assert ran == []
    assert json.loads(release.calls[0].request.content) == {
        "worker_id": "w-1",
        "lease_id": "lease-abc",
    }


@pytest.mark.parametrize("status,raises", [(503, None), (429, None), (403, AuthorizationError)])
@respx.mock
def test_which_sign_in_failures_retry_first_connect_takes(
    status: int, raises: type[Exception] | None
) -> None:
    respx.post(f"{API}/auth/login").respond(status, json={"code": "NO", "message": "no"})
    with SpooledClient(api_key=KEY, retry={"max_retries": 0}) as client:
        if raises is None:
            assert client.realtime(retry_first_connect=True) is not None
        else:
            with pytest.raises(raises):
                client.realtime(retry_first_connect=True)


def test_the_new_fields_are_read() -> None:
    at = "2026-01-01T00:00:00Z"
    schedule = Schedule.model_validate(
        {
            "id": "s",
            "organization_id": "o",
            "name": "n",
            "cron_expression": "0 * * * * *",
            "timezone": "UTC",
            "queue_name": "q",
            "payload_template": {},
            "priority": 0,
            "max_retries": 3,
            "timeout_seconds": 60,
            "is_active": True,
            "run_count": 1,
            "created_at": at,
            "updated_at": at,
            "last_run_status": "failed",
        }
    )
    assert schedule.last_run_status == "failed"
    summary = JobSummary.model_validate(
        {
            "id": "j",
            "queue_name": "q",
            "status": "pending",
            "priority": 0,
            "retry_count": 0,
            "created_at": at,
            "updated_at": at,
        }
    )
    assert summary.updated_at is not None
    assert "workflow.cancelled" in get_args(WebhookEvent)

"""The gRPC client against a server on this machine, and how ``client.grpc`` is set up."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent import futures
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from spooled import AsyncSpooledClient, SpooledClient
from spooled.errors import SpooledError, UnsupportedOperationError

grpc = pytest.importorskip("grpc")

from spooled.grpc import client as module  # noqa: E402
from spooled.grpc.stubs import spooled_pb2 as pb  # noqa: E402
from spooled.grpc.stubs import spooled_pb2_grpc as pb_grpc  # noqa: E402

KEY = "sp_test_xxxxxxxxxxxxxxxxxxxx"


class QueueServer(pb_grpc.QueueServiceServicer):  # type: ignore[misc]
    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.keys: list[Any] = []

    def _record(self, request: Any, context: Any) -> None:
        self.requests.append(request)
        self.keys.append(dict(context.invocation_metadata()).get("x-api-key"))

    def Enqueue(self, request: Any, context: Any) -> Any:  # noqa: N802
        self._record(request, context)
        return pb.EnqueueResponse(job_id="j1", created=True)

    def RenewLease(self, request: Any, context: Any) -> Any:  # noqa: N802
        self._record(request, context)
        return pb.RenewLeaseResponse(success=True)

    def Dequeue(self, request: Any, context: Any) -> Any:  # noqa: N802
        self._record(request, context)
        done = pb.Job(id="done", queue_name="q")
        done.result.SetInParent()
        return pb.DequeueResponse(jobs=[pb.Job(id="new", queue_name="q"), done])

    def StreamJobs(self, request: Any, context: Any) -> Iterator[Any]:  # noqa: N802
        yield pb.Job(id="one", queue_name="q")
        context.abort(grpc.StatusCode.UNAVAILABLE, "restarting")

    def ProcessJobs(self, request_iterator: Any, context: Any) -> Iterator[Any]:  # noqa: N802
        next(request_iterator)
        yield pb.ProcessResponse(job=pb.Job(id="one", queue_name="q"))
        # The server ends the stream here, whatever the client still wants.


@pytest.fixture
def server() -> Iterator[tuple[QueueServer, str]]:
    service = QueueServer()
    running = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    pb_grpc.add_QueueServiceServicer_to_server(service, running)
    port = running.add_insecure_port("127.0.0.1:0")
    running.start()
    yield service, f"127.0.0.1:{port}"
    running.stop(0).wait()


@pytest.fixture
def client(server: tuple[QueueServer, str]) -> Iterator[Any]:
    with SpooledClient(api_key=KEY, grpc_address=server[1]) as rest:
        yield rest.grpc


def request() -> Any:
    return module.ProcessRequest(
        dequeue=module.GrpcDequeueRequest(queue_name="q", worker_id="w", batch_size=1)
    )


def test_a_stream_the_server_ended_leaves_no_thread_and_takes_no_request(
    client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def count() -> int:
        # Without those of the server above, which lives in the same process.
        return sum(1 for t in threading.enumerate() if "ThreadPoolExecutor" not in t.name)

    client.wait_for_ready()
    before = count()
    for _ in range(6):
        stream = client.queue.process_jobs()
        stream.send(request())
        assert [answer.job.id for answer in stream.receive()] == ["one"]
        caplog.clear()
        stream.send(request())  # no error, as ever: a loop around the stream goes on
        assert "ended the stream" in caplog.text
    deadline = time.monotonic() + 10
    # grpc keeps one thread of its own per channel.
    while count() > before + 1 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert count() <= before + 1


def test_leaving_a_receive_loop_early_does_not_end_the_stream(client: Any) -> None:
    stream = client.queue.process_jobs()
    stream.send(request())
    for answer in stream.receive():
        assert answer.job.id == "one"
        break
    stream.send(request())
    stream.cancel()


def test_a_job_stream_reports_its_end_after_an_error(client: Any) -> None:
    seen: list[str] = []
    options = module.StreamOptions(
        on_error=lambda _error: seen.append("error"), on_end=lambda: seen.append("end")
    )
    stream = client.queue.stream_jobs("q", "w", options=options)
    with pytest.raises(SpooledError, match="restarting"):
        for job in stream:
            seen.append(job.id)
    assert seen == ["one", "error", "end"]


def test_a_job_without_a_result_has_an_empty_one(client: Any) -> None:
    new, done = client.queue.dequeue("q", "w").jobs
    assert new.result == {}
    assert done.result == {}


def test_a_renewal_without_a_length_leaves_it_to_the_server(
    server: tuple[QueueServer, str], client: Any
) -> None:
    client.queue.renew_lease("j", "w", lease_id="l")
    client.queue.renew_lease("j", "w", 60, lease_id="l")
    assert [sent.extension_secs for sent in server[0].requests] == [0, 60]


def test_a_job_can_be_scheduled(server: tuple[QueueServer, str], client: Any) -> None:
    at = datetime(2027, 1, 1, 9, tzinfo=timezone(timedelta(hours=-5)))
    client.queue.enqueue("q", {}, scheduled_at=at)
    client.queue.enqueue("q", {})
    first, second = server[0].requests
    assert first.scheduled_at.ToDatetime(tzinfo=timezone.utc) == at
    assert not second.HasField("scheduled_at")
    with pytest.raises(ValueError, match="no time zone"):
        client.queue.enqueue("q", {}, scheduled_at=datetime(2027, 1, 1))


@pytest.mark.parametrize("kind", [SpooledClient, AsyncSpooledClient])
def test_client_grpc_takes_the_settings_of_the_client(
    kind: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[dict[str, Any]] = []
    monkeypatch.setattr(module, "SpooledGrpcClient", lambda **options: made.append(options) or "g")
    client = kind(
        api_key=KEY,
        grpc_address="spooled.internal:50051",
        grpc_use_tls=False,
        grpc_root_certificates=b"PEM",
        timeout=7.0,
    )
    assert client.grpc == "g"
    assert client.with_options(timeout=8.0).grpc == "g"
    expected = {
        "address": "spooled.internal:50051",
        "api_key": KEY,
        "use_tls": False,
        "root_certificates": b"PEM",
    }
    assert made == [{**expected, "timeout": 7.0}, {**expected, "timeout": 8.0}]


@pytest.mark.parametrize("kind", [SpooledClient, AsyncSpooledClient])
def test_client_grpc_says_that_it_needs_an_api_key(kind: Any) -> None:
    with pytest.raises(UnsupportedOperationError, match="API key"):
        _ = kind(access_token="a.b.c").grpc

"""What both workers do when a job, the server or the shutdown does not go as planned.

Every case runs against the sync and the async worker: they promise the same.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from spooled.errors import (
    AuthenticationError,
    ConflictError,
    NetworkError,
    NotFoundError,
    PayloadTooLargeError,
    RateLimitError,
    ServerError,
    SpooledError,
    create_error_from_response,
)
from spooled.types.jobs import ClaimedJob
from spooled.worker import AsyncSpooledWorker, SpooledWorker, _common
from spooled.worker._common import claim_pause

LEASE = 5  # seconds, the shortest the API grants


def job(job_id: str = "job-1", timeout: int = 0, retries: int = 0) -> ClaimedJob:
    return ClaimedJob(
        id=job_id,
        queue_name="q",
        payload={},
        retry_count=retries,
        max_retries=3,
        timeout_seconds=timeout,
        lease_id=f"lease-{retries}",
    )


def unreachable() -> NetworkError:
    return NetworkError("connection refused", cause=httpx.ConnectError("refused"))


def lost_answer() -> NetworkError:
    return NetworkError("connection dropped", cause=httpx.ReadError("dropped"))


class Server:
    """The API as a worker sees it: hands out jobs, records calls, raises on demand."""

    def __init__(self, *batches: list[ClaimedJob]) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.batches = list(batches)
        self.claim_limits: list[int] = []
        #: Called with the operation and its running number; may raise or block.
        self.hook: Callable[[str, int], None] = lambda _operation, _number: None
        self.lock = threading.Lock()
        #: False: an older server, which cannot take a claimed job back.
        self.releases = False

    def handle(self, operation: str, args: tuple[Any, ...]) -> Any:
        with self.lock:
            self.calls.append((operation, args))
            number = self.count(operation)
        self.hook(operation, number)
        if operation == "release" and not self.releases:
            raise NotFoundError("Not Found")
        if operation == "register":
            return SimpleNamespace(id=f"worker-{number}", heartbeat_interval_secs=30)
        if operation == "claim":
            limit = args[0]["limit"]
            with self.lock:
                self.claim_limits.append(limit)
                batch = self.batches.pop(0) if self.batches else []
                if len(batch) > limit:
                    self.batches.insert(0, batch[limit:])
                return SimpleNamespace(jobs=batch[:limit])
        return None

    def count(self, operation: str) -> int:
        return sum(1 for name, _ in self.calls if name == operation)

    def of(self, operation: str) -> list[Any]:
        return [args for name, args in self.calls if name == operation]

    def acks(self) -> list[tuple[str, str]]:
        """``(operation, job id)`` of every complete and fail, in order."""
        return [(name, args[0]) for name, args in self.calls if name in ("complete", "fail")]


class Harness:
    """Runs one worker in the background and drives it from a plain test function."""

    def __init__(self, server: Server, *, is_async: bool, **options: Any) -> None:
        self.server = server
        self.is_async = is_async
        self.events: list[tuple[str, Any]] = []
        self.start_error: BaseException | None = None
        options = {
            "poll_interval": 0.02,
            "shutdown_timeout": 5.0,
            "lease_duration": LEASE,
            **options,
        }
        client: Any = SimpleNamespace(
            get_config=lambda: SimpleNamespace(debug_fn=None),
            workers=SimpleNamespace(
                register=self._route("register"),
                heartbeat=self._route("worker_heartbeat"),
                deregister=self._route("deregister"),
            ),
            jobs=SimpleNamespace(
                claim=self._route("claim"),
                complete=self._route("complete"),
                fail=self._route("fail"),
                heartbeat=self._route("heartbeat"),
                retry=self._route("retry"),
                release=self._route("release"),
            ),
        )
        kind = AsyncSpooledWorker if is_async else SpooledWorker
        self.worker: Any = kind(client, "q", **options)
        for name in [
            "started",
            "stopped",
            "error",
            "job:claimed",
            "job:started",
            "job:completed",
            "job:failed",
            "job:lease_lost",
        ]:
            self.worker.on(name, lambda data, name=name: self.events.append((name, data)))
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.second_start: Any = None

    def _route(self, operation: str) -> Callable[..., Any]:
        if not self.is_async:
            return lambda *args: self.server.handle(operation, args)

        async def call(*args: Any) -> Any:
            # A thread, so that a hook may block without blocking the worker.
            return await asyncio.get_running_loop().run_in_executor(
                None, self.server.handle, operation, args
            )

        return call

    def handler(self, body: Callable[[Any], Any]) -> None:
        """``body`` is a plain function; for the async worker it runs in a thread."""
        if not self.is_async:
            self.worker.process(body)
            return

        async def handle(ctx: Any) -> Any:
            return await asyncio.get_running_loop().run_in_executor(None, body, ctx)

        self.worker.process(handle)

    def start(self) -> Harness:
        def run() -> None:
            try:
                if self.is_async:
                    self.loop = asyncio.new_event_loop()
                    self.loop.run_until_complete(self._start_async())
                    # Let the stop() that a test waits for return as well.
                    self.loop.run_until_complete(asyncio.sleep(0.1))
                else:
                    self.worker.start()
            except BaseException as error:  # noqa: BLE001 - the test looks at it
                self.start_error = error

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return self

    async def _start_async(self) -> None:
        await self.worker.start()
        if self.second_start is not None:
            await asyncio.wrap_future(self.second_start)

    def start_again(self) -> None:
        """Call ``start()`` while the first call may not have returned yet."""
        if self.is_async:
            assert self.loop is not None
            self.second_start = asyncio.run_coroutine_threadsafe(self.worker.start(), self.loop)
        else:
            self.second_start = threading.Thread(target=self.worker.start, daemon=True)
            self.second_start.start()

    def stop(self, timeout: float = 10) -> None:
        if self.is_async:
            assert self.loop is not None
            if self.loop.is_running():
                asyncio.run_coroutine_threadsafe(self.worker.stop(), self.loop).result(timeout)
        else:
            self.worker.stop()

    def join(self, timeout: float = 10) -> None:
        assert self.thread is not None
        self.thread.join(timeout)
        assert not self.thread.is_alive(), f"start() did not return, state {self.worker.state}"

    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    def data(self, name: str) -> list[Any]:
        return [data for event, data in self.events if event == name]


def wait_for(predicate: Callable[[], Any], what: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"did not happen: {what}")


@pytest.fixture(params=["sync", "async"])
def make(request: pytest.FixtureRequest) -> Iterator[Callable[..., Harness]]:
    harnesses: list[Harness] = []

    def build(server: Server, **options: Any) -> Harness:
        harness = Harness(server, is_async=request.param == "async", **options)
        harnesses.append(harness)
        return harness

    yield build
    for harness in harnesses:
        harness.server.hook = lambda _operation, _number: None
        if harness.thread is not None and harness.thread.is_alive():
            harness.stop()
            harness.thread.join(10)


# ─────────────────────────────────────────────────────────────────────────────
# Concurrency slots
# ─────────────────────────────────────────────────────────────────────────────


def test_a_handler_that_obeys_a_timeout_gives_its_slot_back(make: Any) -> None:
    server = Server([job("slow", timeout=1)])
    # The answer to `fail` takes a moment: the handler has returned before it.
    server.hook = lambda operation, _n: time.sleep(0.3) if operation == "fail" else None
    harness = make(server, concurrency=1)
    harness.handler(lambda ctx: _wait_signal(ctx) if ctx.job_id == "slow" else {"ok": True})
    harness.start()

    wait_for(lambda: harness.data("job:failed"), "the timeout is reported")
    time.sleep(0.2)
    server.batches.append([job("next")])
    wait_for(lambda: ("complete", "next") in server.acks(), "the next job runs")
    assert server.acks()[0] == ("fail", "slow")
    assert set(server.claim_limits) == {1}


def _wait_signal(ctx: Any) -> None:
    signal = ctx.signal
    if isinstance(signal, threading.Event):
        signal.wait(10)
        return
    deadline = time.monotonic() + 10
    while not signal.is_set() and time.monotonic() < deadline:
        time.sleep(0.01)


def test_a_handler_that_ignores_a_timeout_keeps_its_slot(make: Any) -> None:
    server = Server([job("stubborn", timeout=1)], [job("next")])
    release = threading.Event()
    running: list[str] = []
    most: list[int] = []

    def body(ctx: Any) -> dict[str, Any]:
        running.append(ctx.job_id)
        most.append(len(running))
        if ctx.job_id == "stubborn":
            release.wait(10)
        running.remove(ctx.job_id)
        return {}

    harness = make(server, concurrency=1)
    if harness.is_async:

        async def handle(ctx: Any) -> Any:
            work = asyncio.get_running_loop().run_in_executor(None, body, ctx)
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    pass  # what a broad `except` or a retry library does
            return work.result()

        harness.worker.process(handle)
    else:
        harness.handler(body)
    harness.start()

    wait_for(lambda: ("fail", "stubborn") in server.acks(), "the timeout is reported")
    time.sleep(0.3)  # fifteen polls
    assert running == ["stubborn"]
    release.set()
    wait_for(lambda: ("complete", "next") in server.acks(), "the slot is free again")
    assert max(most) == 1


# ─────────────────────────────────────────────────────────────────────────────
# Results and exceptions
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value", [object(), float("nan"), [{"deep": float("-inf")}]], ids=["object", "nan", "inf"]
)
def test_a_result_without_a_json_form_fails_the_job(make: Any, value: Any) -> None:
    server = Server([job()])
    harness = make(server)
    harness.handler(lambda _ctx: {"value": value})
    harness.start()

    wait_for(lambda: server.acks(), "the job is settled")
    assert server.acks() == [("fail", "job-1")]
    assert "cannot be written as JSON" in server.of("fail")[0][1]["error"]
    wait_for(lambda: harness.data("job:failed"), "the event")


def test_a_result_the_server_refuses_fails_the_job(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "complete":
            raise PayloadTooLargeError("length limit exceeded")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {"big": "x"})
    harness.start()

    wait_for(lambda: ("fail", "job-1") in server.acks(), "the job is failed")
    assert server.count("complete") == 1
    assert "length limit exceeded" in server.of("fail")[0][1]["error"]


@pytest.mark.parametrize("is_async", [False, True])
def test_an_exception_that_is_no_ordinary_one_fails_the_job(is_async: bool) -> None:
    server = Server([job()], [job("next")])
    harness = Harness(server, is_async=is_async)
    if is_async:

        async def handle(ctx: Any) -> dict[str, Any]:
            if ctx.job_id == "job-1":
                inner = asyncio.ensure_future(asyncio.sleep(30))
                inner.cancel()
                await inner
            return {}

        harness.worker.process(handle)
    else:

        @harness.worker.process
        def _(ctx: Any) -> dict[str, Any]:
            if ctx.job_id == "job-1":
                sys.exit(3)
            return {}

    harness.start()
    try:
        wait_for(lambda: ("complete", "next") in server.acks(), "the worker goes on")
        wait_for(lambda: ("fail", "job-1") in server.acks(), "the job is failed")
        text = server.of("fail")[0][1]["error"]
        assert ("CancelledError" if is_async else "SystemExit: 3") in text
    finally:
        harness.stop()


def test_sys_exit_in_an_async_handler_fails_the_job() -> None:
    server = Server([job()], [job("next")])
    harness = Harness(server, is_async=True)

    @harness.worker.process
    async def _(ctx: Any) -> dict[str, Any]:
        if ctx.job_id == "job-1":
            sys.exit(3)
        return {}

    harness.start()
    wait_for(lambda: len(server.acks()) == 2 or harness.start_error, "both jobs are settled")
    assert harness.start_error is None
    assert sorted(server.acks()) == [("complete", "next"), ("fail", "job-1")]
    assert server.of("fail")[0][1]["error"] == "SystemExit: 3"
    harness.stop()


def test_a_handler_failure_is_logged_with_its_traceback(
    make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server = Server([job()])
    harness = make(server)

    def body(_ctx: Any) -> None:
        raise KeyError("missing")

    harness.handler(body)
    with caplog.at_level(logging.WARNING, logger="spooled.worker"):
        harness.start()
        wait_for(lambda: harness.data("job:failed"), "the job is failed")
    records = [record for record in caplog.records if "job-1" in record.getMessage()]
    assert records
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is KeyError


# ─────────────────────────────────────────────────────────────────────────────
# A server that is away
# ─────────────────────────────────────────────────────────────────────────────


def test_a_result_survives_an_outage_shorter_than_the_lease(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "complete" and number < 3:
            raise unreachable()

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {"answer": 42})
    harness.start()

    wait_for(lambda: harness.data("job:completed"), "the result arrives")
    assert server.count("complete") == 3
    assert server.count("fail") == 0
    assert server.of("complete")[-1][1]["result"] == {"answer": 42}


def test_the_lease_is_renewed_while_an_ack_waits_for_the_server(make: Any) -> None:
    server = Server([job()])
    renewed_during_ack = threading.Event()
    acking = threading.Event()

    def hook(operation: str, _number: int) -> None:
        if operation == "complete" and not renewed_during_ack.is_set():
            acking.set()
            raise unreachable()
        if operation == "heartbeat" and acking.is_set():
            renewed_during_ack.set()

    server.hook = hook
    harness = make(server, heartbeat_fraction=0.1)
    harness.handler(lambda _ctx: {})
    harness.start()

    wait_for(lambda: harness.data("job:completed"), "the job completes after a renewal")
    assert renewed_during_ack.is_set()


@pytest.mark.parametrize(
    "answer",
    [
        ConflictError("Job lease expired", code="LEASE_EXPIRED"),
        NotFoundError("Resource not found", code="NOT_FOUND"),
    ],
)
def test_a_failure_whose_answer_got_lost_counts_as_reported(make: Any, answer: Exception) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "fail":
            raise lost_answer() if number == 1 else answer

    server.hook = hook
    harness = make(server)

    def body(_ctx: Any) -> None:
        raise ValueError("broken")

    harness.handler(body)
    harness.start()
    wait_for(lambda: harness.data("job:failed"), "job:failed")
    assert harness.data("job:lease_lost") == []
    assert harness.data("job:failed")[0].error == "broken"


@pytest.mark.parametrize("operation", ["complete", "fail"])
def test_a_slow_answer_to_an_ack_is_waited_for(make: Any, operation: str) -> None:
    server = Server([job()])
    server.hook = lambda name, _n: time.sleep(3) if name == operation else None

    def body(_ctx: Any) -> dict[str, Any]:
        if operation == "fail":
            raise ValueError("broken")
        return {}

    harness = make(server)
    harness.handler(body)
    harness.start()
    event = "job:completed" if operation == "complete" else "job:failed"
    wait_for(lambda: harness.data(event), event)
    assert server.count(operation) == 1


@pytest.mark.parametrize(
    "first", [unreachable(), RateLimitError("slow down", retry_after=0), None], ids=str
)
def test_a_conflict_is_no_proof_when_no_earlier_try_can_have_arrived(
    make: Any, first: Exception | None
) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "complete":
            if first is not None and number == 1:
                raise first
            raise ConflictError("Job is already completed", code="CONFLICT")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {"mine": True})
    harness.start()
    wait_for(lambda: harness.data("job:lease_lost"), "job:lease_lost")
    assert harness.data("job:completed") == []
    assert server.count("fail") == 0


def test_a_conflict_after_a_lost_answer_is_the_proof(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "complete":
            if number == 1:
                raise lost_answer()
            raise ConflictError("Job is already completed", code="CONFLICT")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {"mine": True})
    harness.start()
    wait_for(lambda: harness.data("job:completed"), "job:completed")
    assert harness.data("job:lease_lost") == []


def test_a_rate_limited_claim_waits_as_long_as_asked() -> None:
    limited = create_error_from_response(429, {}, None, {"Retry-After": "120"})
    assert claim_pause(limited, 1, 1.0) == 120
    # Without a Retry-After there is only the plain pause, not a guess of a minute.
    assert claim_pause(create_error_from_response(429, {}), 1, 1.0) == 1.0
    # A maintenance page may name hours.
    down = create_error_from_response(503, {}, None, {"Retry-After": "7200"})
    assert claim_pause(down, 1, 1.0) == 60


@pytest.mark.parametrize("poll_interval", [2.0, 0.5])
def test_the_poll_interval_stays_a_brake(make: Any, poll_interval: float) -> None:
    server = Server(*[[job(f"job-{n}")] for n in range(5)])
    claims: list[float] = []

    def hook(operation: str, _number: int) -> None:
        if operation == "claim":
            claims.append(time.monotonic())

    server.hook = hook
    harness = make(server, concurrency=1, poll_interval=poll_interval)
    harness.handler(lambda _ctx: {})
    harness.start()
    wait_for(lambda: len(claims) >= 3, "three claims")
    gaps = [later - earlier for earlier, later in zip(claims, claims[1:], strict=False)]
    assert min(gaps) >= poll_interval - 0.05


@pytest.mark.parametrize(("limited", "reported"), [(3, 0), (5, 2)])
def test_a_rate_limit_that_passes_is_no_error(make: Any, limited: int, reported: int) -> None:
    server = Server()

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number <= limited:
            raise RateLimitError("slow down", retry_after=0)

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    wait_for(lambda: server.count("claim") > limited + 1, "claiming goes on")
    assert len(harness.data("error")) == reported


def test_polling_slows_down_and_speaks_up_while_claims_fail(
    make: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server = Server()

    def hook(operation: str, _number: int) -> None:
        if operation == "claim":
            raise AuthenticationError("API key revoked")

    server.hook = hook
    harness = make(server, poll_interval=0.05)
    harness.handler(lambda _ctx: {})
    with caplog.at_level(logging.WARNING, logger="spooled.worker"):
        harness.start()
        wait_for(lambda: server.count("claim") >= 3, "the worker keeps trying")
        time.sleep(1.0)  # twenty polls at the plain interval
    assert server.count("claim") < 10
    warnings = [record for record in caplog.records if "API key revoked" in record.getMessage()]
    assert len(warnings) == 1  # said once, not with every poll


# ─────────────────────────────────────────────────────────────────────────────
# The lease
# ─────────────────────────────────────────────────────────────────────────────


def test_a_404_on_a_heartbeat_means_the_job_is_gone(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "heartbeat":
            raise NotFoundError("Resource not found", code="NOT_FOUND")

    server.hook = hook
    harness = make(server, heartbeat_fraction=0.05)
    signalled = threading.Event()

    def body(ctx: Any) -> dict[str, Any]:
        _wait_signal(ctx)
        signalled.set()
        return {}

    harness.handler(body)
    harness.start()
    wait_for(lambda: harness.data("job:lease_lost"), "job:lease_lost")
    assert signalled.wait(5)
    harness.stop()
    assert server.acks() == []


def test_a_404_that_is_not_from_the_api_is_no_lost_lease(make: Any) -> None:
    server = Server([job()])
    release = threading.Event()

    def hook(operation: str, number: int) -> None:
        if operation == "heartbeat" and number <= 2:
            raise NotFoundError("404 page of a proxy", code="unknown_error")

    server.hook = hook
    harness = make(server, heartbeat_fraction=0.05)
    harness.handler(lambda _ctx: {"done": release.wait(10)})
    harness.start()
    wait_for(lambda: server.count("heartbeat") >= 3, "the lease is renewed after all")
    release.set()
    wait_for(lambda: harness.data("job:completed"), "the job completes")
    assert harness.data("job:lease_lost") == []


# What a proxy, a firewall or a login page answers in place of the API.
FOREIGN_ANSWERS = {
    "404 page": create_error_from_response(404, "HTTP 404 Not Found"),
    "403 page": create_error_from_response(403, "HTTP 403 Forbidden"),
    "401 page": create_error_from_response(401, "HTTP 401 Unauthorized"),
    "409 page": create_error_from_response(409, "HTTP 409 Conflict"),
    "500 page": create_error_from_response(500, "HTTP 500 Internal Server Error"),
    "404 with a number": create_error_from_response(404, {"code": 404, "message": "No app"}),
    "409 with a number": create_error_from_response(409, {"code": 409, "message": "No app"}),
    "200 page": SpooledError("A web page", status_code=200, code="INVALID_RESPONSE"),
    "redirect": SpooledError("To the login", status_code=302, code="REDIRECT"),
}


@pytest.mark.parametrize("answer", FOREIGN_ANSWERS.values(), ids=FOREIGN_ANSWERS.keys())
@pytest.mark.parametrize("operation", ["complete", "fail"])
def test_an_answer_that_is_not_from_the_api_is_no_verdict_on_an_ack(
    make: Any, operation: str, answer: Exception
) -> None:
    server = Server([job()])

    def hook(name: str, number: int) -> None:
        if name in ("complete", "fail", "heartbeat") and number < 2:
            raise answer

    server.hook = hook
    harness = make(server)

    def body(_ctx: Any) -> dict[str, Any]:
        if operation == "fail":
            raise ValueError("boom")
        return {}

    harness.handler(body)
    harness.start()
    event = "job:completed" if operation == "complete" else "job:failed"
    wait_for(lambda: harness.data(event) or harness.data("job:lease_lost"), "an end")
    assert harness.data("job:lease_lost") == []
    assert server.acks() == [(operation, "job-1")] * 2


def test_a_proxy_that_finds_the_result_too_large_is_believed(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "complete":
            raise create_error_from_response(413, "HTTP 413 Request Entity Too Large")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {"big": "x"})
    harness.start()
    wait_for(lambda: ("fail", "job-1") in server.acks(), "the job is failed")
    assert server.count("complete") == 1


def test_a_page_of_a_proxy_is_no_refusal_of_the_result(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_common, "SLOW_ANSWER_SECONDS", 0.0)  # tried for one lease
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "complete":
            raise create_error_from_response(400, "HTTP 400 Bad Request")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    wait_for(lambda: harness.data("error"), "the result is given up")
    harness.stop()
    assert server.count("complete") > 1
    assert server.count("fail") == 0


def test_an_answer_cut_short_may_have_been_a_success(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "complete" and number == 1:
            raise SpooledError("Broken JSON", status_code=200, code="INVALID_RESPONSE")
        if operation == "complete":
            raise ConflictError("Job is already completed", code="CONFLICT")

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    wait_for(lambda: harness.data("job:completed") or harness.data("job:lease_lost"), "an end")
    assert harness.data("job:lease_lost") == []


def test_a_heartbeat_that_never_gets_an_answer_ends_in_a_lost_lease(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "heartbeat":
            raise unreachable()

    server.hook = hook
    harness = make(server, heartbeat_fraction=0.1)
    signalled = threading.Event()

    def body(ctx: Any) -> None:
        _wait_signal(ctx)
        signalled.set()

    harness.handler(body)
    began = time.monotonic()
    harness.start()
    wait_for(lambda: harness.data("job:lease_lost"), "job:lease_lost", timeout=20)
    assert time.monotonic() - began >= LEASE - 0.5
    assert signalled.wait(5)
    assert server.count("heartbeat") >= 3


class LeasingServer(Server):
    """Keeps the lease as the API does: it acts at once and takes its time to answer."""

    def __init__(self, lease: int, *, slow: dict[str, float]) -> None:
        super().__init__([job()])
        self.lease = lease
        self.slow = slow
        self.lease_until = 0.0
        self.is_completed = False

    def handle(self, operation: str, args: tuple[Any, ...]) -> Any:
        error: Exception | None = None
        with self.lock:
            now = time.monotonic()
            if operation == "claim" and self.batches:
                self.lease_until = now + self.lease
            elif operation in ("complete", "heartbeat") and self.is_completed:
                error = ConflictError("Job is already completed", code="CONFLICT")
            elif operation in ("complete", "heartbeat"):
                if now >= self.lease_until:
                    error = ConflictError("Job lease expired", code="LEASE_EXPIRED")
                elif operation == "heartbeat":
                    self.lease_until = now + self.lease
                else:
                    self.is_completed = True
        answer = super().handle(operation, args)
        if self.count(operation) == 1 or operation != "claim":
            time.sleep(self.slow.get(operation, 0))
        if error is not None:
            raise error
        return answer


def test_a_slow_server_costs_no_job(make: Any) -> None:
    """A heartbeat of 9 seconds and a ``complete`` of 12, side by side with several leases."""
    slow = {"heartbeat": 9.0, "complete": 12.0}
    harnesses = [
        make(LeasingServer(lease, slow=slow), lease_duration=lease) for lease in (5, 10, 16)
    ]
    for harness in harnesses:
        harness.handler(lambda _ctx: {"done": time.sleep(13)})
        harness.start()
    for harness in harnesses:
        wait_for(
            lambda harness=harness: (
                {"job:completed", "job:lease_lost", "error"} & set(harness.names())
            ),
            "the job ends",
            timeout=60,
        )
    ends = [
        [name for name in harness.names() if name not in ("started", "job:claimed", "job:started")]
        for harness in harnesses
    ]
    assert ends == [["job:completed"]] * 3


def test_the_first_renewal_is_counted_from_the_claim(make: Any) -> None:
    server = LeasingServer(LEASE, slow={"claim": LEASE - 1.0})
    harness = make(server)
    harness.handler(lambda _ctx: {"done": time.sleep(3)})
    harness.start()
    wait_for(lambda: harness.data("job:completed") or harness.data("job:lease_lost"), "an end")
    assert harness.data("job:lease_lost") == []
    assert server.is_completed


@pytest.mark.parametrize("operation", ["heartbeat", "complete", "fail"])
def test_a_request_without_an_answer_gets_company(make: Any, operation: str) -> None:
    """On a connection that died without a word."""
    server = Server([job()])
    end, renewed = threading.Event(), threading.Event()

    def hook(name: str, number: int) -> None:
        if name == operation and number == 1:
            end.wait(60)
        elif name == "heartbeat":
            renewed.set()

    def body(_ctx: Any) -> dict[str, Any]:
        if operation == "heartbeat":
            assert renewed.wait(LEASE)
        if operation == "fail":
            raise ValueError("broken")
        return {}

    server.hook = hook
    harness = make(server)
    harness.handler(body)
    harness.start()
    event = "job:failed" if operation == "fail" else "job:completed"
    try:
        wait_for(lambda: harness.data(event) or harness.data("job:lease_lost"), event)
        assert harness.data("job:lease_lost") == []
        assert server.acks() == [(event[4:-1].replace("faile", "fail"), "job-1")] * (
            1 if operation == "heartbeat" else 2
        )
    finally:
        end.set()


def test_a_job_claimed_again_replaces_and_signals_the_old_run(make: Any) -> None:
    server = Server([job()], [job(retries=1)])
    signalled = threading.Event()

    def body(ctx: Any) -> dict[str, Any]:
        if ctx.retry_count == 0:
            _wait_signal(ctx)
            signalled.set()
            return {"run": "old"}
        assert signalled.wait(10)
        return {"run": "new"}

    harness = make(server, concurrency=2)
    harness.handler(body)
    harness.start()
    wait_for(lambda: harness.data("job:completed"), "the new run completes")
    assert [args[1]["result"] for args in server.of("complete")] == [{"run": "new"}]
    assert len(harness.data("job:lease_lost")) == 1


# ─────────────────────────────────────────────────────────────────────────────
# Start and stop
# ─────────────────────────────────────────────────────────────────────────────


def test_stop_while_the_worker_registers_is_honoured(make: Any) -> None:
    server = Server([job()])
    registering, release = threading.Event(), threading.Event()

    def hook(operation: str, _number: int) -> None:
        if operation == "register":
            registering.set()
            release.wait(10)

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    assert registering.wait(5)
    stopper = threading.Thread(target=harness.stop, daemon=True)
    stopper.start()
    time.sleep(0.2)
    release.set()
    harness.join()
    stopper.join(5)
    assert harness.worker.state == "stopped"
    assert server.count("claim") == 0
    assert server.count("deregister") == 1


def run_until_signal(server: Server, on_signal: Callable[[Any], None], **options: Any) -> Harness:
    """Run the sync worker on this thread, the main one, with a handler for SIGTERM."""
    harness = Harness(server, is_async=False, **options)
    harness.handler(lambda _ctx: time.sleep(0.2))
    before = signal.signal(signal.SIGTERM, lambda *_args: on_signal(harness.worker))
    try:
        harness.worker.start()
    except BaseException as error:  # noqa: BLE001 - the test looks at it
        harness.start_error = error
    finally:
        signal.signal(signal.SIGTERM, before)
    return harness


def stop_and_exit(server: Server) -> Callable[[Any], None]:
    def on_signal(worker: Any) -> None:
        worker.stop()
        server.hook = lambda operation, _n: pytest.fail(f"{operation} after client.close()")
        sys.exit(0)

    return on_signal


@pytest.mark.parametrize("ending", ["stop", "stop, close, exit", "exit", "interrupt"])
@pytest.mark.parametrize("when", ["claim", "job"])
def test_a_signal_loses_no_job(ending: str, when: str) -> None:
    server = Server([job("a", retries=3), job("b", retries=3)])

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1 and when == "claim":
            signal.raise_signal(signal.SIGTERM)  # the server has handed the jobs out
            time.sleep(0.1)

    server.hook = hook
    workers: list[Any] = []

    def press() -> None:
        # Python drops an exception that is raised while a finished thread is tidied
        # up. The main thread does that at every poll here, because this server answers
        # at once. So press again while the worker goes on as if nothing had happened.
        time.sleep(0.1)
        signal.raise_signal(signal.SIGTERM)
        while not workers or workers[0].state == "running":
            time.sleep(1)
            if workers and workers[0].state == "running":
                signal.raise_signal(signal.SIGTERM)

    if when == "job":
        threading.Thread(target=press, daemon=True).start()

    def interrupt(_worker: Any) -> None:
        raise KeyboardInterrupt

    on_signal: dict[str, Callable[[Any], None]] = {
        "stop": lambda worker: worker.stop(),
        "stop, close, exit": stop_and_exit(server),
        "exit": lambda _worker: sys.exit(0),
        "interrupt": interrupt,
    }

    def handle(worker: Any) -> None:
        workers.append(worker)
        on_signal[ending](worker)

    harness = run_until_signal(server, handle)
    error = {"stop": type(None), "interrupt": KeyboardInterrupt}.get(ending, SystemExit)
    assert isinstance(harness.start_error, error)
    assert sorted(server.acks()) == [("complete", "a"), ("complete", "b")]
    assert harness.worker.state == "stopped"
    assert server.count("deregister") == 1


def test_an_interrupt_while_a_job_is_being_started_loses_no_job() -> None:
    server = Server([job("a", retries=3), job("b", retries=3)])
    harness = Harness(server, is_async=False, shutdown_timeout=2.0)
    harness.handler(lambda _ctx: {})
    schedule = harness.worker._schedule_job_heartbeat
    pressed: list[bool] = []

    def interrupted(*args: Any) -> None:
        schedule(*args)
        if not pressed:
            pressed.append(True)
            raise KeyboardInterrupt

    harness.worker._schedule_job_heartbeat = interrupted
    with pytest.raises(KeyboardInterrupt):
        harness.worker.start()
    assert sorted(server.acks()) == [("complete", "a"), ("complete", "b")]
    assert harness.worker.state == "stopped"


def test_a_claim_that_outlasts_the_shutdown_gives_its_jobs_back(make: Any) -> None:
    server = Server([job("last-try", retries=3), job("first-try")])
    asked, answer = threading.Event(), threading.Event()

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1:
            asked.set()
            answer.wait(10)

    server.hook = hook
    harness = make(server, shutdown_timeout=0.2)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))
    harness.start()
    assert asked.wait(10)
    harness.stop()
    answer.set()
    harness.join()
    assert ran == []
    # `fail` puts a job back while it has retries left. One without is dead-lettered
    # by it, and has to be fetched from there.
    assert sorted(server.acks()) == [("fail", "first-try"), ("fail", "last-try")]
    assert server.of("retry") == [("last-try",)]
    assert [data.will_retry for data in harness.data("job:failed")] == [True, True]


class LateServer(Server):
    """Hands out the first batch at once, and answers that claim when told to."""

    def __init__(self, *batches: list[ClaimedJob], on_claim: Callable[[], None]) -> None:
        super().__init__(*batches)
        self.on_claim = on_claim
        self.answer = threading.Event()

    def handle(self, operation: str, args: tuple[Any, ...]) -> Any:
        if operation == "claim" and self.count("claim") == 0:
            with self.lock:
                self.calls.append((operation, args))
                batch = self.batches.pop(0)
            self.on_claim()
            self.answer.wait(20)
            return SimpleNamespace(jobs=batch)
        return super().handle(operation, args)


def test_a_claim_of_an_earlier_run_is_given_back(make: Any) -> None:
    """``stop()`` did not wait for the claim any longer, and ``start()`` came before its answer."""
    asked = threading.Event()
    server = LateServer([job("late")], [job("new")], on_claim=asked.set)
    harness = make(server, shutdown_timeout=0.2)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))
    harness.start()
    assert asked.wait(10)
    harness.stop()
    harness.start_again()
    try:
        wait_for(lambda: ("complete", "new") in server.acks(), "the second run works")
        server.answer.set()
        wait_for(lambda: len(server.acks()) == 2, "the late job is settled")
        assert ran == ["new"]
        assert server.acks()[1] == ("fail", "late")
        assert server.of("fail")[0][1]["worker_id"] == "worker-1"
        if not harness.is_async:
            harness.join()  # the first start() does not go on polling beside the second
        assert harness.worker.state == "running"
    finally:
        server.answer.set()
        harness.stop()
        harness.join()


def test_a_late_claim_is_given_back_after_an_interrupt() -> None:
    """Ctrl+C ended ``start()``, and the program goes on."""

    def interrupt(_worker: Any) -> None:
        raise KeyboardInterrupt

    server = LateServer([job()], on_claim=lambda: signal.raise_signal(signal.SIGTERM))
    harness = run_until_signal(server, interrupt, shutdown_timeout=0.2)
    assert isinstance(harness.start_error, KeyboardInterrupt)
    assert server.acks() == []
    server.answer.set()
    wait_for(lambda: server.acks() == [("fail", "job-1")], "the job is given back")


@pytest.mark.parametrize("ending", ["interrupt", "exit", "cancel"])
def test_an_interrupted_registration_leaves_no_worker_behind(ending: str) -> None:
    server = Server()

    def on_signal(_worker: Any) -> None:
        if ending == "exit":
            sys.exit(0)
        raise KeyboardInterrupt

    async def cancelled() -> None:
        harness = Harness(server, is_async=True)
        harness.handler(lambda _ctx: {})
        task = asyncio.ensure_future(harness.worker.start())
        while not server.count("register"):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    def hook(operation: str, _number: int) -> None:
        if operation == "register":
            if ending != "cancel":
                signal.raise_signal(signal.SIGTERM)
            time.sleep(0.5)

    server.hook = hook
    if ending == "cancel":
        asyncio.run(cancelled())
    else:
        harness = run_until_signal(server, on_signal)
        assert isinstance(harness.start_error, (KeyboardInterrupt, SystemExit))
        assert harness.worker.state == "error"
    assert server.of("deregister") == [("worker-1",)]


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs an alarm to end a hang")
def test_a_signal_at_any_moment_of_the_pause_stops_the_worker() -> None:
    """Also when it lands inside the very wait that the stop has to end."""

    def hang(*_args: Any) -> None:
        raise TimeoutError("the signal handler hangs")

    def run(moment: int) -> bool:
        """Signal at the given line of the pause; whether it is that long."""
        server = Server()
        lines = 0

        def trace(frame: Any, event: str, _arg: Any) -> Any:
            nonlocal lines
            if "/spooled/" not in frame.f_code.co_filename and frame.f_code.co_name != "wait":
                return None
            if event == "line" and frame.f_code.co_name == "wait" and server.count("claim") > 1:
                lines += 1
                if lines == moment:
                    signal.raise_signal(signal.SIGTERM)
            return trace

        timer = threading.Timer(1.0, signal.raise_signal, [signal.SIGTERM])
        timer.daemon = True
        signal.setitimer(signal.ITIMER_REAL, 5)
        timer.start()
        sys.settrace(trace)
        try:
            harness = run_until_signal(server, lambda worker: worker.stop())
        finally:
            sys.settrace(None)
            signal.setitimer(signal.ITIMER_REAL, 0)
            timer.cancel()
        assert harness.start_error is None, f"at line {moment} of the pause"
        assert harness.worker.state == "stopped"
        return lines >= moment

    before = signal.signal(signal.SIGALRM, hang)
    try:
        assert all(run(moment) for moment in range(1, 25))
    finally:
        signal.signal(signal.SIGALRM, before)


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs an alarm to end a hang")
def test_an_exit_at_any_moment_of_a_thread_start_stays_an_exit() -> None:
    """``Thread.start()`` turns some of them into "RuntimeError: release unlocked lock"."""

    def hang(*_args: Any) -> None:
        raise TimeoutError("the signal handler hangs")

    def run(moment: int) -> bool:
        """Signal at the given line while the claim's thread starts; whether it is that long."""
        server = Server()
        is_claiming = False
        lines = 0

        def trace(frame: Any, event: str, _arg: Any) -> Any:
            nonlocal lines, is_claiming
            is_claiming = is_claiming or frame.f_code.co_name == "_poll"
            if frame.f_code.co_filename != threading.__file__:
                return trace if "/spooled/" in frame.f_code.co_filename else None
            # Only its wait: before it a tracer, unlike a real signal, can leave a lock
            # of the whole interpreter closed.
            waits = frame.f_code.co_name in ("wait", "_release_save", "_acquire_restore")
            if event == "line" and is_claiming and waits:
                lines += 1
                if lines == moment:
                    signal.raise_signal(signal.SIGTERM)
            return trace

        timer = threading.Timer(1.0, signal.raise_signal, [signal.SIGTERM])
        timer.daemon = True
        signal.setitimer(signal.ITIMER_REAL, 5)
        timer.start()
        sys.settrace(trace)
        try:
            harness = run_until_signal(server, lambda _worker: sys.exit(0), poll_interval=60)
        finally:
            sys.settrace(None)
            signal.setitimer(signal.ITIMER_REAL, 0)
            timer.cancel()
        assert isinstance(harness.start_error, SystemExit), f"at line {moment}"
        assert harness.worker.state == "stopped"
        assert server.count("claim") <= 1
        return lines >= moment

    before = signal.signal(signal.SIGALRM, hang)
    try:
        moment = 1
        while run(moment):
            moment += 1
        assert moment > 10
    finally:
        signal.signal(signal.SIGALRM, before)


def test_stop_from_a_listener_for_claimed_jobs_runs_them_all(make: Any) -> None:
    server = Server([job("a", retries=3), job("b", retries=3), job("c", retries=3)])
    harness = make(server, shutdown_timeout=3.0)
    harness.handler(lambda _ctx: {})
    calls: list[Any] = []

    def on_claimed(_data: Any) -> None:
        calls.append(
            asyncio.ensure_future(harness.worker.stop())
            if harness.is_async
            else harness.worker.stop()
        )

    harness.worker.on("job:claimed", on_claimed)
    began = time.monotonic()
    harness.start()
    harness.join()
    assert sorted(server.acks()) == [("complete", "a"), ("complete", "b"), ("complete", "c")]
    assert time.monotonic() - began < 3
    assert len(harness.data("job:claimed")) == 3


def test_an_async_worker_that_is_cancelled_during_a_claim_runs_its_jobs() -> None:
    server = Server([job("a", retries=3)])
    harness = Harness(server, is_async=True)
    harness.handler(lambda _ctx: {})

    async def main() -> None:
        task = asyncio.create_task(harness.worker.start())
        loop = asyncio.get_running_loop()

        def hook(operation: str, number: int) -> None:
            if operation == "claim" and number == 1:
                loop.call_soon_threadsafe(task.cancel)
                time.sleep(0.2)

        server.hook = hook
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert server.acks() == [("complete", "a")]
    assert server.count("deregister") == 1


def test_a_job_whose_thread_cannot_start_is_given_back(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server([job("a", retries=3)])
    harness = Harness(server, is_async=False)
    harness.handler(lambda _ctx: {})
    start = threading.Thread.start

    def refuse(thread: threading.Thread) -> None:
        if thread.name.startswith("spooled-job-"):
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", refuse)
    harness.start()
    wait_for(lambda: server.count("retry"), "it is given back")
    harness.stop()
    harness.join()
    assert server.acks() == [("fail", "a")]


def test_a_job_that_never_got_its_turn_is_given_back() -> None:
    server = Server([job("a", retries=3)])
    harness = Harness(server, is_async=True, shutdown_timeout=0.1)
    harness.handler(lambda _ctx: {})

    async def main() -> None:
        # stop() is called in the same step that registers the job.
        harness.worker.on("job:claimed", lambda _d: asyncio.ensure_future(harness.worker.stop()))
        create_task = asyncio.create_task
        with pytest.MonkeyPatch.context() as patch:

            def late(coroutine: Any, **options: Any) -> Any:
                if getattr(coroutine, "__name__", "") != "_process_job":
                    return create_task(coroutine, **options)

                async def wait_first() -> None:
                    try:
                        await asyncio.sleep(1)
                    except asyncio.CancelledError:
                        coroutine.close()
                        raise
                    await coroutine

                return create_task(wait_first(), **options)

            patch.setattr(asyncio, "create_task", late)
            await harness.worker.start()

    asyncio.run(main())
    assert server.acks() == [("fail", "a")]
    assert server.of("retry") == [("a",)]


def test_stop_from_inside_a_handler_ends_the_worker(make: Any) -> None:
    server = Server([job()])
    harness = make(server)
    if harness.is_async:

        async def handle(_ctx: Any) -> dict[str, Any]:
            await harness.worker.stop()
            return {"last": True}

        harness.worker.process(handle)
    else:

        @harness.worker.process
        def _(_ctx: Any) -> dict[str, Any]:
            harness.worker.stop()
            return {"last": True}

    began = time.monotonic()
    harness.start()
    harness.join()
    assert time.monotonic() - began < 4  # shutdown_timeout is 5
    assert server.acks() == [("complete", "job-1")]
    assert server.calls[-1][0] == "deregister"
    assert harness.names()[-1] == "stopped"
    assert harness.worker.state == "stopped"


def test_leases_are_renewed_after_a_stop_from_an_error_listener() -> None:
    server = Server([job()])
    release = threading.Event()

    def hook(operation: str, number: int) -> None:
        if operation == "heartbeat" and number == 1:
            raise unreachable()

    server.hook = hook
    harness = Harness(server, is_async=False, heartbeat_fraction=0.05, shutdown_timeout=20)
    # The listener runs on the thread that renews the lease.
    harness.worker.on("error", lambda _event: harness.worker.stop())
    harness.handler(lambda _ctx: {"done": release.wait(15)})
    harness.start()
    try:
        wait_for(lambda: harness.worker.state == "stopping", "stopping")
        wait_for(lambda: server.count("heartbeat") >= 4, "the lease is renewed", timeout=5)
    finally:
        release.set()
    harness.join()
    assert server.acks() == [("complete", "job-1")]


def test_a_second_stop_waits_for_the_first(make: Any) -> None:
    server = Server([job()])
    release = threading.Event()
    harness = make(server)
    harness.handler(lambda _ctx: {"done": release.wait(10)})
    harness.start()
    wait_for(lambda: harness.data("job:started"), "the handler runs")
    first = threading.Thread(target=harness.stop, daemon=True)
    first.start()
    wait_for(lambda: harness.worker.state == "stopping", "stopping")
    threading.Timer(0.3, release.set).start()
    harness.stop()
    assert harness.worker.state == "stopped"
    assert server.acks() == [("complete", "job-1")]


def test_a_worker_can_start_again_after_a_failed_registration(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, number: int) -> None:
        if operation == "register" and number == 1:
            raise unreachable()

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    harness.join()
    assert isinstance(harness.start_error, NetworkError)
    assert harness.worker.state == "error"

    harness.start_error = None
    harness.start()
    wait_for(lambda: harness.data("job:completed"), "the second start works")
    assert harness.start_error is None


def test_a_server_error_on_complete_is_not_repeated_for_ever(make: Any) -> None:
    server = Server([job()])

    def hook(operation: str, _number: int) -> None:
        if operation == "complete":
            raise ServerError("boom", status_code=500)

    server.hook = hook
    harness = make(server)
    harness.handler(lambda _ctx: {})
    harness.start()
    wait_for(lambda: server.count("fail") == 1, "the job is failed with the reason")
    assert 2 <= server.count("complete") <= 7
    assert "boom" in server.of("fail")[0][1]["error"]


# ─────────────────────────────────────────────────────────────────────────────
# Only one of the two
# ─────────────────────────────────────────────────────────────────────────────


def test_auto_start_begins_once_a_handler_is_registered() -> None:
    server = Server([job()])
    harness = Harness(server, is_async=False, auto_start=True)
    time.sleep(0.1)
    assert harness.worker.state == "idle"
    harness.worker.process(lambda _ctx: {})
    wait_for(lambda: harness.data("job:completed"), "the job runs")
    # Code that called start() by hand, because auto_start never worked, goes on working.
    waiting = threading.Thread(target=harness.worker.start, daemon=True)
    waiting.start()
    time.sleep(0.1)
    assert waiting.is_alive()
    harness.worker.stop()
    waiting.join(5)
    assert not waiting.is_alive()


def test_the_sync_worker_refuses_a_coroutine_function() -> None:
    harness = Harness(Server(), is_async=False)

    async def handle(_ctx: Any) -> None: ...

    with pytest.raises(TypeError, match="AsyncSpooledWorker"):
        harness.worker.process(handle)


def test_the_async_worker_accepts_the_result_of_a_plain_function() -> None:
    server = Server([job()])
    harness = Harness(server, is_async=True)
    harness.worker.process(lambda _ctx: {"plain": True})
    harness.start()
    try:
        wait_for(lambda: server.acks(), "the job is settled")
        assert server.of("complete")[0][1]["result"] == {"plain": True}
    finally:
        harness.stop()


def test_the_async_worker_awaits_async_listeners() -> None:
    server = Server([job()])
    harness = Harness(server, is_async=True)
    heard: list[str] = []

    async def listener(event: Any) -> None:
        await asyncio.sleep(0)
        heard.append(event.job_id)

    harness.worker.on("job:completed", listener)
    harness.handler(lambda _ctx: {})
    harness.start()
    try:
        wait_for(lambda: heard == ["job-1"], "the async listener ran")
    finally:
        harness.stop()


def test_a_blocked_event_loop_is_named(caplog: pytest.LogCaptureFixture) -> None:
    server = Server([job()])
    harness = Harness(server, is_async=True)

    async def handler(_ctx: Any) -> None:
        await asyncio.sleep(0.05)  # the first renewal is planned by now
        time.sleep(LEASE + 1.5)
        await asyncio.sleep(0.05)

    harness.worker.process(handler)
    harness.start()
    wait_for(lambda: harness.names().count("job:claimed") and server.acks(), "the job ends")
    harness.stop()
    harness.join()
    assert "event loop was blocked" in caplog.text
    assert "job-1" in caplog.text


def test_a_cancelled_async_stop_still_finishes() -> None:
    server = Server([job()])
    release = threading.Event()
    harness = Harness(server, is_async=True)
    harness.handler(lambda _ctx: {"done": release.wait(10)})
    harness.start()
    wait_for(lambda: harness.data("job:started"), "the handler runs")

    async def impatient() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(harness.worker.stop(), 0.1)

    assert harness.loop is not None
    asyncio.run_coroutine_threadsafe(impatient(), harness.loop).result(5)
    release.set()
    harness.join()
    assert harness.worker.state == "stopped"
    assert server.acks() == [("complete", "job-1")]
    assert server.count("deregister") == 1


def test_a_hung_sync_handler_does_not_keep_the_process_alive() -> None:
    import subprocess

    program = """
import threading, time
from types import SimpleNamespace as NS
from spooled.types.jobs import ClaimedJob
from spooled.worker import SpooledWorker
jobs = [ClaimedJob(id="j", queue_name="q", payload={}, retry_count=0, max_retries=0, timeout_seconds=0)]
none = lambda *a, **k: None
client = NS(
    get_config=lambda: NS(debug_fn=None),
    workers=NS(register=lambda p: NS(id="w", heartbeat_interval_secs=30), heartbeat=none, deregister=none),
    jobs=NS(claim=lambda p, **k: NS(jobs=[jobs.pop()] if jobs else []), complete=none, fail=none, heartbeat=none),
)
worker = SpooledWorker(client, "q", poll_interval=0.02, shutdown_timeout=0.2)
worker.process(lambda ctx: time.sleep(60))
worker.on("job:started", lambda e: threading.Thread(target=worker.stop).start())
worker.start()
print("done", flush=True)
"""
    done = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=45, check=False
    )
    assert done.stdout.strip() == "done", done.stderr

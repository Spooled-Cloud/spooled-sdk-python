"""Jobs that a stopping worker has not started are given back, and ``release``."""

from __future__ import annotations

import signal
import threading
import time
from typing import Any

import pytest

from spooled.errors import ConflictError, NotFoundError, ServerError
from tests.unit.test_worker_resilience import (
    Harness,
    LateServer,
    Server,
    job,
    make,
    run_until_signal,
    wait_for,
)

__all__ = ["make"]  # the fixture: the sync and the async worker


def releasing(server: Server) -> Server:
    server.releases = True
    return server


def released(server: Server) -> list[str]:
    return sorted(args[0] for args in server.of("release"))


def test_jobs_of_a_claim_answered_during_a_stop_are_given_back(make: Any) -> None:
    server = releasing(Server([job("a", retries=3), job("b", retries=3)]))
    asked, answer = threading.Event(), threading.Event()

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1:
            asked.set()
            answer.wait(10)

    server.hook = hook
    harness = make(server, shutdown_timeout=5.0)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))
    harness.start()
    assert asked.wait(10)
    stopper = threading.Thread(target=harness.stop)
    stopper.start()
    wait_for(lambda: harness.worker.state == "stopping", "stop() has begun")
    answer.set()
    stopper.join(15)
    harness.join()

    assert ran == []
    assert server.acks() == []
    assert released(server) == ["a", "b"]
    sent = {args[0]: args[1] for args in server.of("release")}
    assert sent["a"] == {"worker_id": "worker-1", "lease_id": "lease-3"}
    assert sent["b"] == {"worker_id": "worker-1", "lease_id": "lease-3"}
    assert harness.data("job:failed") == []
    assert [name for name, _ in server.calls][-1] == "deregister"


@pytest.mark.parametrize(
    "error",
    [
        ConflictError("Job lease expired", code="LEASE_EXPIRED"),
        NotFoundError("Resource not found", code="NOT_FOUND"),
        ServerError("boom"),
    ],
)
def test_a_release_that_fails_is_silent_and_the_job_is_not_run(make: Any, error: Exception) -> None:
    server = releasing(Server([job("a", retries=3)]))
    harness = make(server)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1:
            signal_stop()
        if operation == "release":
            raise error

    asked, answer = threading.Event(), threading.Event()

    def signal_stop() -> None:
        asked.set()
        answer.wait(10)

    server.hook = hook
    harness.start()
    assert asked.wait(10)
    stopper = threading.Thread(target=harness.stop)
    stopper.start()
    wait_for(lambda: harness.worker.state == "stopping", "stop() has begun")
    answer.set()
    stopper.join(15)
    harness.join()

    assert ran == []
    assert server.acks() == []
    assert harness.data("error") == []


def test_a_release_without_an_answer_does_not_hold_stop_up(make: Any) -> None:
    server = releasing(Server([job("a", retries=3)]))
    asked, answer, hang = threading.Event(), threading.Event(), threading.Event()

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1:
            asked.set()
            answer.wait(10)
        if operation == "release":
            hang.wait(60)

    server.hook = hook
    # The time a stop has: this and 10 seconds for what is on the wire.
    harness = make(server, shutdown_timeout=0.5)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))
    harness.start()
    assert asked.wait(10)
    began = time.monotonic()
    stopper = threading.Thread(target=harness.stop, args=(40,))
    stopper.start()
    wait_for(lambda: harness.worker.state == "stopping", "stop() has begun")
    answer.set()
    try:
        stopper.join(40)
        assert not stopper.is_alive()
        assert time.monotonic() - began < 30
        assert ran == []
    finally:
        hang.set()
    harness.join()


def test_a_listener_that_stops_the_worker_gets_the_jobs_given_back() -> None:
    server = releasing(Server([job("a", retries=3), job("b", retries=3)]))
    harness = Harness(server, is_async=False)
    ran: list[str] = []
    harness.handler(lambda ctx: ran.append(ctx.job_id))
    harness.worker.on("job:claimed", lambda _d: harness.worker.stop())
    harness.start()
    harness.join()

    assert ran == []
    assert released(server) == ["a", "b"]
    assert server.acks() == []


def test_a_claim_answered_after_the_drain_is_given_back(make: Any) -> None:
    asked = threading.Event()
    server = LateServer([job("late")], on_claim=asked.set)
    server.releases = True
    harness = make(server, shutdown_timeout=0.2)
    harness.handler(lambda _ctx: {})
    harness.start()
    assert asked.wait(10)
    harness.stop()
    server.answer.set()
    harness.join()
    wait_for(lambda: released(server) == ["late"], "the job is given back")
    assert server.acks() == []


def test_a_signal_during_a_claim_gives_the_jobs_back() -> None:
    server = releasing(Server([job("a", retries=3)]))

    def hook(operation: str, number: int) -> None:
        if operation == "claim" and number == 1:
            signal.raise_signal(signal.SIGTERM)
            time.sleep(0.1)

    server.hook = hook
    harness = run_until_signal(server, lambda worker: worker.stop())
    assert released(server) == ["a"]
    assert server.acks() == []
    assert harness.worker.state == "stopped"


def test_stop_before_start_ends_the_worker_at_once(make: Any) -> None:
    server = releasing(Server([job("a")]))
    harness = make(server)
    harness.handler(lambda _ctx: {})
    if harness.is_async:
        import asyncio

        async def run() -> None:
            await harness.worker.stop()
            await asyncio.wait_for(harness.worker.start(), 10)

        asyncio.run(run())
    else:
        harness.worker.stop()
        harness.start().join()
    assert server.calls == []
    assert harness.worker.state == "stopped"

    # Only that start(): the next one runs, and a stop() after a run latches nothing.
    harness.start()
    wait_for(lambda: ("complete", "a") in server.acks(), "the worker works")
    harness.stop()
    harness.join()
    harness.stop() if not harness.is_async else None
    harness.start()
    wait_for(lambda: server.count("register") == 2, "it starts again")
    wait_for(lambda: harness.worker.state == "running", "it runs")
    harness.stop()
    harness.join()


def test_an_async_listener_of_the_sync_worker_runs() -> None:
    server = Server([job("a")])
    harness = Harness(server, is_async=False)
    harness.handler(lambda _ctx: {})
    seen: list[str] = []

    async def on_completed(data: Any) -> None:
        seen.append(data.job_id)
        harness.worker.stop()

    harness.worker.on("job:completed", on_completed)
    harness.start()
    harness.join()
    assert seen == ["a"]

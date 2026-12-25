"""The HTTP layer of both clients: outages, rate limits, redirects, foreign and lost answers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from spooled import AsyncSpooledClient, SpooledClient
from spooled.config import CircuitBreakerConfig, RetryConfig, SpooledClientConfig, resolve_config
from spooled.errors import (
    CircuitBreakerOpenError,
    ConflictError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ServerError,
    SpooledError,
    create_error_from_response,
    is_foreign_answer,
    is_lease_expired,
)
from spooled.utils import retry as retry_module
from spooled.utils.acks import is_lease_lost
from spooled.utils.circuit_breaker import CircuitBreaker, CircuitState
from spooled.utils.retry import calculate_delay, should_retry
from spooled.worker import AsyncSpooledWorker, SpooledWorker

BASE = "http://localhost:8080"
ACK = {"worker_id": "w", "lease_id": "l"}


class Api:
    """One client, sync or async, in front of a function that answers its requests."""

    def __init__(self, kind: str, answer: Callable[[int], Any], **options: Any) -> None:
        self.requests: list[httpx.Request] = []
        self.kind = kind
        self._answer = answer
        settings: dict[str, Any] = {
            "api_key": "sp_test_xxxxxxxxxxxxxxxxxxxx",
            "base_url": BASE,
            "retry": RetryConfig(max_retries=3, base_delay=0.001, max_delay=0.002),
            **options,
        }
        transport = httpx.MockTransport(self._handle)
        self.client: Any
        if kind == "sync":
            self.client = SpooledClient(**settings)
            self.client._http._client = httpx.Client(transport=transport)
        else:
            self.client = AsyncSpooledClient(**settings)
            self.client._http._client = httpx.AsyncClient(transport=transport)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._answer(len(self.requests))
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, httpx.Response)
        return answer

    async def call(self, path: str, *args: Any, **options: Any) -> Any:
        target = self.client
        for name in path.split("."):
            target = getattr(target, name)
        result = target(*args, **options)
        return await result if self.kind == "async" else result

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    @property
    def failures(self) -> int:
        return int(self.client.get_circuit_breaker_stats()["failure_count"])


@pytest.fixture(params=["sync", "async"])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses between tries, without waiting for them."""
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(retry_module.time, "sleep", pauses.append)
    monkeypatch.setattr(retry_module.asyncio, "sleep", sleep)
    return pauses


def refused() -> httpx.ConnectError:
    return httpx.ConnectError("connection refused")


def dropped() -> httpx.ReadError:
    return httpx.ReadError("connection dropped")


def error(status: int, code: str, message: str = "no", **headers: str) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message}, headers=headers)


# ─────────────────────────────────────────────────────────────────────────────
# Circuit breaker
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "args", "path"),
    [
        ("jobs.complete", ("j1", ACK), "/api/v1/jobs/j1/complete"),
        ("jobs.fail", ("j1", {**ACK, "error": "x"}), "/api/v1/jobs/j1/fail"),
        ("jobs.heartbeat", ("j1", ACK), "/api/v1/jobs/j1/heartbeat"),
        ("workers.heartbeat", ("w", {"current_jobs": 0}), "/api/v1/workers/w/heartbeat"),
    ],
)
async def test_acks_and_heartbeats_pass_an_open_circuit(
    kind: str, method: str, args: tuple[Any, ...], path: str
) -> None:
    api = Api(kind, lambda n: refused() if n <= 5 else httpx.Response(200, json={"success": True}))
    for _ in range(5):
        with pytest.raises(NetworkError):
            await api.call("jobs.claim", {"queue_name": "q", "worker_id": "w"})
    with pytest.raises(CircuitBreakerOpenError):
        await api.call("jobs.list")

    await api.call(method, *args)
    assert api.paths[-1] == path


async def test_a_rate_limit_is_no_outage(kind: str, slept: list[float]) -> None:
    api = Api(kind, lambda _n: error(429, "RATE_LIMITED", **{"Retry-After": "0"}))
    for _ in range(4):
        with pytest.raises(RateLimitError):
            await api.call("jobs.list")
    assert len(api.requests) == 16
    assert api.failures == 0


async def test_a_failing_call_counts_once(kind: str, slept: list[float]) -> None:
    api = Api(kind, lambda _n: error(503, "UNAVAILABLE"))
    for _ in range(2):
        with pytest.raises(ServerError):
            await api.call("jobs.list")
    assert len(api.requests) == 8
    assert api.failures == 2


def test_only_as_many_probes_as_needed_test_a_recovering_api() -> None:
    breaker = CircuitBreaker(
        CircuitBreakerConfig(failure_threshold=1, success_threshold=2, timeout=0.01)
    )
    breaker.record_failure(ServerError())
    time.sleep(0.05)
    first, second = breaker.begin(), breaker.begin()
    with pytest.raises(CircuitBreakerOpenError):
        breaker.begin()
    breaker.end(first, None)
    breaker.end(second, None)
    assert breaker.get_state() is CircuitState.CLOSED


def test_the_circuit_closes_although_the_system_clock_was_set_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker = CircuitBreaker(CircuitBreakerConfig(failure_threshold=1, timeout=0.01))
    breaker.record_failure(ServerError())
    monkeypatch.setattr(time, "time", lambda: 0.0)
    time.sleep(0.05)
    assert breaker.get_state() is CircuitState.HALF_OPEN


# ─────────────────────────────────────────────────────────────────────────────
# What is worth another try
# ─────────────────────────────────────────────────────────────────────────────


async def test_a_local_mistake_is_neither_retried_nor_counted(
    kind: str, slept: list[float]
) -> None:
    def answer(_number: int) -> httpx.Response:
        raise RuntimeError("closed")

    api = Api(kind, answer)
    with pytest.raises(RuntimeError, match="closed"):
        await api.call("queues.list")
    assert slept == []
    assert api.failures == 0
    assert should_retry(TypeError("not serializable"), 1, RetryConfig()) is False


async def test_a_closed_async_client_still_opens_again() -> None:
    client = AsyncSpooledClient(api_key="sp_test_xxxxxxxxxxxxxxxxxxxx", base_url=BASE)
    await client.close()
    with pytest.warns(DeprecationWarning, match="closed"):
        again = await client._http._get_client()
    assert not again.is_closed
    await client.close()
    assert again.is_closed


@pytest.mark.parametrize("body", [b"", b"{broken"])
async def test_an_answer_that_is_no_json_is_a_typed_error(
    kind: str, slept: list[float], body: bytes
) -> None:
    headers = {"Content-Type": "application/json"}
    api = Api(kind, lambda _n: httpx.Response(200, content=body, headers=headers))
    with pytest.raises(SpooledError) as caught:
        await api.call("queues.list")
    assert caught.value.code == "INVALID_RESPONSE"
    assert (len(api.requests), slept, api.failures) == (1, [], 0)


async def test_a_web_page_is_no_success(kind: str) -> None:
    page = httpx.Response(200, html="<html>Please sign in</html>")
    api = Api(kind, lambda _n: page)
    with pytest.raises(SpooledError) as caught:
        await api.call("jobs.heartbeat", "j1", ACK)
    assert caught.value.code == "INVALID_RESPONSE"


async def test_the_error_of_a_proxy_keeps_its_text(kind: str, slept: list[float]) -> None:
    api = Api(kind, lambda _n: httpx.Response(400, text="Request Header Or Cookie Too Large"))
    with pytest.raises(SpooledError, match="HTTP 400 Bad Request: Request Header Or Cookie"):
        await api.call("jobs.list")
    api = Api(kind, lambda _n: httpx.Response(502, html="<html>long page</html>"))
    with pytest.raises(ServerError, match=r"^HTTP 502 Bad Gateway$"):
        await api.call("jobs.list")


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_a_redirect_is_an_error_that_names_the_target(kind: str, status: int) -> None:
    location = {"Location": "https://other.example/api/v1/jobs?token=secret"}
    api = Api(kind, lambda _n: httpx.Response(status, headers=location))
    with pytest.raises(SpooledError) as caught:
        await api.call("jobs.create", {"queue_name": "q", "payload": {}})
    assert caught.value.code == "REDIRECT"
    assert "https://other.example/api/v1/jobs" in str(caught.value)
    assert "secret" not in str(caught.value)
    assert len(api.requests) == 1


@pytest.mark.parametrize(("key", "tries"), [("order-1", 4), ("  ", 1), (None, 1)])
async def test_only_a_real_idempotency_key_makes_a_create_repeatable(
    kind: str, slept: list[float], key: str | None, tries: int
) -> None:
    api = Api(kind, lambda _n: error(502, "BAD_GATEWAY"))
    params = {"queue_name": "q", "payload": {}, "idempotency_key": key}
    with pytest.raises(ServerError):
        await api.call("jobs.create", params)
    assert len(api.requests) == tries


# ─────────────────────────────────────────────────────────────────────────────
# Retry-After
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [429, 503])
async def test_a_retry_waits_as_long_as_the_server_asks(
    kind: str, slept: list[float], status: int
) -> None:
    api = Api(
        kind,
        lambda n: (
            error(status, "BUSY", **{"Retry-After": "45"})
            if n == 1
            else httpx.Response(200, json=[])
        ),
        retry=RetryConfig(),
    )
    await api.call("jobs.list")
    assert slept == [45.0]


async def test_a_wait_beyond_all_retries_raises_at_once(kind: str, slept: list[float]) -> None:
    api = Api(kind, lambda _n: error(429, "BUSY", **{"Retry-After": "3600"}), retry=RetryConfig())
    with pytest.raises(RateLimitError) as caught:
        await api.call("jobs.list")
    assert caught.value.retry_after == 3600
    assert (len(api.requests), slept) == (1, [])


@pytest.mark.parametrize(
    ("header", "seconds"), [("inf", 60), ("nan", 60), ("0.2", 1), ("7", 7), ("-3", 0)]
)
def test_odd_retry_after_values(header: str, seconds: int) -> None:
    limited = create_error_from_response(429, {}, None, {"Retry-After": header})
    assert isinstance(limited, RateLimitError)
    assert limited.retry_after == seconds


def test_the_plain_backoff_keeps_its_cap() -> None:
    config = RetryConfig(max_delay=30, jitter=False)
    assert calculate_delay(10, config) == 30
    assert calculate_delay(1, config, retry_after=45) == 45


# ─────────────────────────────────────────────────────────────────────────────
# Lost answers
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "params", "answer"),
    [
        ("jobs.complete", ACK, (409, "CONFLICT", "Job is already completed")),
        ("jobs.fail", {**ACK, "error": "x"}, (404, "NOT_FOUND", "Resource not found")),
        ("jobs.fail", {**ACK, "error": "x"}, (409, "LEASE_EXPIRED", "Job lease expired")),
    ],
)
async def test_the_refusal_after_a_lost_answer_is_the_proof_of_success(
    kind: str,
    slept: list[float],
    method: str,
    params: dict[str, Any],
    answer: tuple[int, str, str],
) -> None:
    api = Api(kind, lambda n: dropped() if n == 1 else error(*answer))
    assert (await api.call(method, "j1", params)).success is True
    assert len(api.requests) == 2

    # The same refusal is an error when no try before it can have arrived.
    limited = error(429, "RATE_LIMITED", **{"Retry-After": "0"})
    for first in ([], [refused()], [httpx.PoolTimeout("no free connection")], [limited]):
        api = Api(kind, lambda n, first=first: first[n - 1] if n <= len(first) else error(*answer))
        with pytest.raises((ConflictError, NotFoundError)):
            await api.call(method, "j1", params)


# ─────────────────────────────────────────────────────────────────────────────
# Health
# ─────────────────────────────────────────────────────────────────────────────


async def test_an_unhealthy_api_is_reported_at_once(kind: str, slept: list[float]) -> None:
    report = {"status": "unhealthy", "database": False, "cache": True}
    api = Api(kind, lambda _n: httpx.Response(503, json=report))
    with pytest.raises(ServerError) as caught:
        await api.call("health.get")
    assert caught.value.details == report
    assert await api.call("health.readiness") is False
    assert await api.call("health.liveness") is False
    assert (len(api.requests), slept, api.failures) == (3, [], 0)


# ─────────────────────────────────────────────────────────────────────────────
# Identity
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("override", "bearer"),
    [
        ({"api_key": "sp_live_other_tenant"}, "sp_live_other_tenant"),
        ({"access_token": "jwt.other.tenant"}, "jwt.other.tenant"),
        ({"timeout": 5.0}, "jwt.old.tenant"),
    ],
)
async def test_with_options_does_not_mix_two_identities(
    kind: str, override: dict[str, Any], bearer: str
) -> None:
    api = Api(
        kind,
        lambda _n: httpx.Response(200, json=[]),
        access_token="jwt.old.tenant",
        refresh_token="refresh-old",
        admin_key="admin",
    )
    other = api.client.with_options(**override)
    config = other.get_config()
    assert other._http._auth_token == bearer
    assert config.admin_key == "admin"
    if "timeout" not in override:
        assert config.refresh_token is None
        assert [config.api_key, config.access_token].count(None) == 1


def test_a_printed_config_shows_no_secret() -> None:
    config = SpooledClientConfig(
        api_key="sp_live_secret_1",
        access_token="secret_2",
        refresh_token="secret_3",
        admin_key="secret_4",
    )
    assert "secret" not in repr(config) + repr(resolve_config(config))


# ─────────────────────────────────────────────────────────────────────────────
# Answers that do not come from the API
# ─────────────────────────────────────────────────────────────────────────────

PAGE = {"text": "<html><h1>Try again later</h1></html>", "headers": {"Content-Type": "text/html"}}
TEXT = {"text": "Starting up", "headers": {"Content-Type": "text/plain"}}
NUMBERED = {"json": {"status": "error", "code": 404, "message": "Application not found"}}


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize(
    ("status", "content"),
    [(404, PAGE), (403, PAGE), (401, PAGE), (404, NUMBERED), (200, PAGE), (200, TEXT)],
)
@pytest.mark.parametrize("path", ["jobs.complete", "jobs.fail", "jobs.heartbeat"])
async def test_an_ack_is_repeated_after_the_page_of_a_proxy(
    kind: str, status: int, content: dict[str, Any], path: str
) -> None:
    def answer(number: int) -> httpx.Response:
        if number < 3:
            return httpx.Response(status, **content)
        return httpx.Response(200, json={"success": True})

    api = Api(kind, answer)
    await api.call(path, "j", {**ACK, "error": "x"} if path == "jobs.fail" else ACK)
    assert len(api.requests) == 3


@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_a_proxy_does_not_decide_that_an_id_is_unknown(kind: str) -> None:
    api = Api(kind, lambda _n: httpx.Response(404, **PAGE))
    with pytest.raises(NotFoundError) as caught:
        await api.call("jobs.get", "j")
    assert len(api.requests) == 4
    assert caught.value.is_retryable()

    api = Api(kind, lambda _n: httpx.Response(404, json={"code": "NOT_FOUND", "message": "No"}))
    with pytest.raises(NotFoundError) as caught:
        await api.call("jobs.get", "j")
    assert len(api.requests) == 1
    assert not caught.value.is_retryable()


@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_a_create_is_not_repeated_after_the_page_of_a_proxy(kind: str) -> None:
    api = Api(kind, lambda _n: httpx.Response(404, **PAGE))
    with pytest.raises(NotFoundError):
        await api.call("jobs.create", {"queue_name": "q", "payload": {}})
    assert len(api.requests) == 1


@pytest.mark.parametrize(
    ("body", "headers", "from_api"),
    [
        ({"code": "NOT_FOUND", "message": "No route"}, {}, True),
        (None, {"x-api-version": "1"}, True),
        ("No route", {"X-Api-Version": "1"}, True),
        ({"code": "NOT_FOUND"}, {}, False),
        ({"code": 404, "message": "Application not found"}, {}, False),
        ({"message": "Forbidden"}, {}, False),
        ("404 page not found", {"X-Request-Id": "1"}, False),
        (None, None, False),
    ],
)
def test_the_sign_of_an_answer_of_the_api(body: Any, headers: Any, from_api: bool) -> None:
    error = create_error_from_response(404, body, headers=headers)
    assert is_foreign_answer(error) is not from_api
    assert is_lease_lost(error) is from_api
    assert error.is_retryable() is not from_api


def test_the_code_of_an_error_is_always_text() -> None:
    error = create_error_from_response(409, {"code": 409, "message": None})
    assert error.code == "unknown_error"
    assert error.message == "Unknown error"
    assert not is_lease_expired(error)


async def test_a_worker_signs_off_while_the_breaker_is_open(kind: str, slept: list[float]) -> None:
    def answer(_n: int) -> httpx.Response:
        is_sign_off = api.paths[-1].endswith("/deregister")
        return httpx.Response(204) if is_sign_off else error(503, "UNAVAILABLE")

    api = Api(kind, answer, circuit_breaker=CircuitBreakerConfig(failure_threshold=1))
    with pytest.raises(ServerError):
        await api.call("jobs.create", {"queue_name": "q", "payload": {}})
    with pytest.raises(CircuitBreakerOpenError):
        await api.call("queues.list")
    await api.call("workers.deregister", "w1")
    assert api.paths[-1] == "/api/v1/workers/w1/deregister"


async def test_a_stopping_worker_does_not_wait_long_for_its_sign_off(kind: str) -> None:
    def answer(_n: int) -> httpx.Response:
        if api.paths[-1].endswith("/register"):
            body = {
                "id": "w1",
                "queue_name": "q",
                "lease_duration_secs": 30,
                "heartbeat_interval_secs": 30,
            }
            return httpx.Response(201, json=body)
        if api.paths[-1].endswith("/claim"):
            return httpx.Response(200, json={"jobs": []})
        raise httpx.ReadTimeout("no answer")

    api = Api(kind, answer, timeout=30.0)
    api.client._http._client.timeout = httpx.Timeout(30.0)
    worker_type: Any = SpooledWorker if kind == "sync" else AsyncSpooledWorker
    worker = worker_type(api.client, "q", poll_interval=0.01)
    if kind == "sync":
        worker.process(lambda _ctx: None)
        running = asyncio.create_task(asyncio.to_thread(worker.start))
    else:

        async def handler(_ctx: Any) -> None: ...

        worker.process(handler)
        running = asyncio.create_task(worker.start())
    while not api.paths or not api.paths[-1].endswith("/claim"):
        await asyncio.sleep(0.01)
    await (asyncio.to_thread(worker.stop) if kind == "sync" else worker.stop())
    await running

    sign_offs = [r for r in api.requests if r.url.path.endswith("/deregister")]
    assert len(sign_offs) == 1
    assert max(sign_offs[0].extensions["timeout"].values()) <= 5

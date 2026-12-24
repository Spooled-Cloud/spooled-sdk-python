"""An id or a name in a path cannot send a call to another endpoint."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest

from spooled import AsyncSpooledClient, SpooledClient
from spooled.config import CircuitBreakerConfig, RetryConfig
from spooled.errors import ValidationError
from spooled.utils.path import id_segment, name_segment

BASE = "http://localhost:8080"
OPTIONS: dict[str, Any] = {
    "api_key": "sp_test_xxxxxxxxxxxxxxxxxxxx",
    "admin_key": "admin",
    "base_url": BASE,
    "retry": RetryConfig(max_retries=0),
    "circuit_breaker": CircuitBreakerConfig(enabled=False),
}
RESOURCES = [
    "admin",
    "api_keys",
    "auth",
    "billing",
    "dashboard",
    "health",
    "ingest",
    "jobs",
    "jobs.dlq",
    "metrics",
    "organizations",
    "queues",
    "schedules",
    "webhooks",
    "workers",
    "workflows",
]
# The parameters that end up in a path.
IDS = {
    "job_id",
    "key_id",
    "org_id",
    "webhook_id",
    "delivery_id",
    "schedule_id",
    "worker_id",
    "workflow_id",
}
BAD_IDS = [
    "",
    ".",
    "..",
    "../api-keys/K1",
    "../queues/orders?delete_jobs=true#",
    "x#",
    "x?limit=1",
    "a/b",
    "..\\queues\\orders",
    "%2e%2e/queues/orders",
    "..%2Fqueues%2Forders",
    "x\n",
    "x\x7f",
]


def resource(client: Any, path: str) -> Any:
    for name in path.split("."):
        client = getattr(client, name)
    return client


def methods() -> Iterator[tuple[str, str, inspect.Signature]]:
    with SpooledClient(**OPTIONS) as client:
        for path in RESOURCES:
            target = resource(client, path)
            for name, method in inspect.getmembers(target, inspect.ismethod):
                if not name.startswith("_"):
                    yield path, name, inspect.signature(method)


METHODS = list(methods())
WITH_IDS = [(p, n, s) for p, n, s in METHODS if IDS & set(s.parameters)]
WITH_NAMES = [(p, n, s) for p, n, s in METHODS if p == "queues" and "name" in s.parameters]


class Wire:
    """Records the raw target of every request, as the server would see it."""

    def __init__(self) -> None:
        self.targets: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.targets.append(request.url.raw_path.decode())
        return httpx.Response(204)


async def call(kind: str, path: str, name: str, arguments: dict[str, Any]) -> list[str]:
    """Call one method on the sync or the async client; returns what was sent."""
    wire = Wire()
    transport = httpx.MockTransport(wire.answer)
    if kind == "sync":
        client = SpooledClient(**OPTIONS)
        client._http._client = httpx.Client(transport=transport)
        try:
            getattr(resource(client, path), name)(**arguments)
        finally:
            client.close()
            _targets.extend(wire.targets)
    else:
        other = AsyncSpooledClient(**OPTIONS)
        other._http._client = httpx.AsyncClient(transport=transport)
        try:
            await getattr(resource(other, path), name)(**arguments)
        finally:
            await other.close()
            _targets.extend(wire.targets)
    return wire.targets


_targets: list[str] = []


@pytest.fixture(autouse=True)
def _no_targets() -> None:
    _targets.clear()


def arguments_for(signature: inspect.Signature, **given: Any) -> dict[str, Any]:
    """Something for every parameter without a default."""
    result = dict(given)
    for name, parameter in signature.parameters.items():
        if name not in result and parameter.default is inspect.Parameter.empty:
            result[name] = "id-1" if name in IDS else {}
    return result


def test_the_table_of_methods_is_not_empty() -> None:
    assert len(WITH_IDS) >= 35
    assert len(WITH_NAMES) >= 6


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize(
    ("path", "name", "signature"), WITH_IDS, ids=[f"{p}.{n}" for p, n, _ in WITH_IDS]
)
async def test_a_dangerous_id_is_refused_before_a_request_leaves(
    kind: str, path: str, name: str, signature: inspect.Signature
) -> None:
    for parameter in IDS & set(signature.parameters):
        for bad in BAD_IDS:
            # `params` is not valid here either: the id has to be looked at first,
            # or a model would hide that nobody checks it.
            arguments = arguments_for(signature, **{parameter: bad})
            if "params" in arguments:
                arguments["params"] = _Anything()
            with pytest.raises(ValidationError) as caught:
                await call(kind, path, name, arguments)
            assert caught.value.code == "INVALID_PATH_PARAMETER"
            assert _targets == []
            if len(bad) > 2:
                assert bad not in str(caught.value)


class _Anything:
    """Stands in for a parameter model."""

    def __getattr__(self, _name: str) -> Any:
        return lambda **_kwargs: {}


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize(
    ("name", "signature"), [(n, s) for _, n, s in WITH_NAMES], ids=[n for _, n, _ in WITH_NAMES]
)
async def test_a_queue_name_stays_one_path_segment(
    kind: str, name: str, signature: inspect.Signature
) -> None:
    for given, sent in {
        "orders?delete_jobs=true#": "orders%3Fdelete_jobs%3Dtrue%23",
        "a/../b": "a%2F..%2Fb",
        "50% off": "50%25%20off",
        "größe": "gr%C3%B6%C3%9Fe",
        "plain-name_1.x": "plain-name_1.x",
    }.items():
        arguments = arguments_for(signature, name=given)
        if "params" in arguments:
            arguments["params"] = _Anything()
        _targets.clear()
        # The empty answer does not fit every return type; the request is what counts.
        try:
            await call(kind, "queues", name, arguments)
        except Exception as error:  # noqa: BLE001
            assert not isinstance(error, ValidationError)
        assert len(_targets) == 1
        assert _targets[0].split("/")[4].split("?")[0] == sent
    for bad in ("", ".", ".."):
        _targets.clear()
        with pytest.raises(ValidationError):
            await call(kind, "queues", name, arguments_for(signature, name=bad))
        assert _targets == []


@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_no_method_of_any_resource_puts_a_hostile_text_into_a_path(kind: str) -> None:
    """Also covers methods that are added later and forget the helper."""
    hostile = "../../api-keys/K1?delete_jobs=true#"
    reached = 0
    for path, name, signature in METHODS:
        arguments = {
            key: hostile
            for key, parameter in signature.parameters.items()
            if "str" in str(parameter.annotation) and "Params" not in str(parameter.annotation)
        }
        if not arguments:
            continue
        reached += 1
        _targets.clear()
        try:
            await call(kind, path, name, arguments_for(signature, **arguments))
        except Exception:  # noqa: BLE001 - what is refused does not matter here
            pass
        for target in _targets:
            assert "delete_jobs=true" not in target, f"{path}.{name} sent {target}"
            assert "api-keys/K1" not in target, f"{path}.{name} sent {target}"
    assert reached >= 40


def test_ids_that_are_no_strings_work_as_before() -> None:
    value = "0190a1b2-0000-7000-8000-000000000000"
    assert id_segment(UUID(value), "job id") == value
    assert id_segment(42, "job id") == "42"
    assert id_segment("job 1", "job id") == "job%201"
    for refused in (None, "\ud800"):
        with pytest.raises(ValidationError):
            name_segment(refused, "queue name")

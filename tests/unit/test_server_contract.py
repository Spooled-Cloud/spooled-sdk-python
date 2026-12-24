"""Fields, paging, dates and defaults as the API has them, on both clients."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import warnings
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError

from spooled import AsyncSpooledClient, SpooledClient
from spooled.types.admin import AdminCreateApiKeyParams
from spooled.types.api_keys import CreateApiKeyParams, CreateApiKeyResponse
from spooled.types.jobs import BulkJobItem, CreateJobParams
from spooled.types.workflows import JobWithDependencies, WorkflowJobDefinition
from spooled.webhook_signature import verify_webhook_signature

NOW = "2026-12-24T12:00:00Z"
ACK = {"worker_id": "w", "lease_id": "l"}


class Api:
    """A client whose requests are recorded and answered with ``answer``."""

    def __init__(self, kind: str, answer: Any = None, **headers: str) -> None:
        self.requests: list[httpx.Request] = []
        self.kind = kind

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json=answer, headers=headers)

        options: dict[str, Any] = {
            "api_key": "sp_test_xxxxxxxxxxxxxxxxxxxx",
            "admin_key": "admin",
            "base_url": "http://localhost:8080",
        }
        transport = httpx.MockTransport(handle)
        self.client: Any
        if kind == "sync":
            self.client = SpooledClient(**options)
            self.client._http._client = httpx.Client(transport=transport)
        else:
            self.client = AsyncSpooledClient(**options)
            self.client._http._client = httpx.AsyncClient(transport=transport)

    async def call(self, path: str, *args: Any, **options: Any) -> Any:
        target = self.client
        for name in path.split("."):
            target = getattr(target, name)
        result = target(*args, **options)
        return await result if self.kind == "async" else result

    @property
    def body(self) -> Any:
        return json.loads(self.requests[-1].content)

    @property
    def query(self) -> dict[str, str]:
        return dict(self.requests[-1].url.params)


@pytest.fixture(params=["sync", "async"])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


# ─────────────────────────────────────────────────────────────────────────────
# Leases
# ─────────────────────────────────────────────────────────────────────────────


async def test_a_lease_length_that_is_not_given_is_not_sent(kind: str) -> None:
    api = Api(kind, {"jobs": []})
    await api.call("jobs.heartbeat", "j1", ACK)
    assert api.body == ACK
    await api.call("jobs.claim", {"queue_name": "q", "worker_id": "w"})
    assert api.body == {"queue_name": "q", "worker_id": "w", "limit": 1}
    await api.call("jobs.heartbeat", "j1", {**ACK, "lease_duration_secs": 600})
    assert api.body["lease_duration_secs"] == 600


# ─────────────────────────────────────────────────────────────────────────────
# Dates
# ─────────────────────────────────────────────────────────────────────────────

NAIVE = datetime(2027, 1, 1, 9)
AWARE = datetime(2027, 1, 1, 9, tzinfo=timezone(timedelta(hours=-5)))


@pytest.mark.parametrize("value", [NAIVE, "2027-01-01T09:00:00"])
@pytest.mark.parametrize(
    ("model", "fields", "name"),
    [
        (CreateJobParams, {"queue_name": "q", "payload": {}}, "scheduled_at"),
        (CreateJobParams, {"queue_name": "q", "payload": {}}, "expires_at"),
        (BulkJobItem, {"payload": {}}, "scheduled_at"),
        (CreateApiKeyParams, {"name": "k"}, "expires_at"),
        (AdminCreateApiKeyParams, {"name": "k"}, "expires_at"),
        (WorkflowJobDefinition, {"key": "a", "queue_name": "q", "payload": {}}, "expires_at"),
    ],
)
def test_a_time_without_a_zone_is_refused_with_advice(
    model: Any, fields: dict[str, Any], name: str, value: Any
) -> None:
    with pytest.raises(PydanticValidationError, match=r"no time zone.*timezone\.utc"):
        model(**fields, **{name: value})
    assert getattr(model(**fields, **{name: AWARE}), name) == AWARE


async def test_a_time_with_a_zone_is_sent_with_its_offset(kind: str) -> None:
    api = Api(kind, {"id": "j", "created": True})
    params = {"queue_name": "q", "payload": {}, "scheduled_at": AWARE}
    await api.call("jobs.create", params)
    assert datetime.fromisoformat(api.body["scheduled_at"].replace("Z", "+00:00")) == AWARE


# ─────────────────────────────────────────────────────────────────────────────
# Requests
# ─────────────────────────────────────────────────────────────────────────────


async def test_a_payload_of_none_is_sent(kind: str) -> None:
    api = Api(kind, {"id": "j", "created": True})
    await api.call("jobs.create", {"queue_name": "q", "payload": None})
    assert api.body == {"queue_name": "q", "payload": None}


async def test_statistics_of_one_queue(kind: str) -> None:
    names = [
        "pending",
        "scheduled",
        "processing",
        "completed",
        "failed",
        "deadletter",
        "cancelled",
        "total",
    ]
    api = Api(kind, dict.fromkeys(names, 0))
    await api.call("jobs.get_stats", "orders")
    assert api.query == {"queue_name": "orders"}
    await api.call("jobs.get_stats")
    assert api.query == {}


def schedule() -> dict[str, Any]:
    return {
        **dict.fromkeys(("id", "organization_id", "name", "cron_expression", "timezone"), "x"),
        **dict.fromkeys(("priority", "max_retries", "timeout_seconds", "run_count"), 1),
        "queue_name": "q",
        "payload_template": {},
        "is_active": False,
        "created_at": NOW,
        "updated_at": NOW,
    }


async def test_a_schedule_can_be_switched_off_but_not_moved(kind: str) -> None:
    api = Api(kind, schedule())
    await api.call("schedules.update", "s1", {"is_active": False})
    assert api.body == {"is_active": False}
    with pytest.warns(UserWarning, match="queue_name is not sent"):
        await api.call("schedules.update", "s1", {"name": "n", "queue_name": "other"})
    assert api.body == {"name": "n"}


def organization(**more: Any) -> dict[str, Any]:
    fields = {"id": "o", "name": "n", "slug": "s", "plan_tier": "free"}
    return {**fields, "created_at": NOW, "updated_at": NOW, **more}


async def test_admin_fields_the_api_does_not_apply_are_not_sent_silently(kind: str) -> None:
    key = {"id": "k", "key": "sp_live_x", "name": "n", "created_at": NOW}
    api = Api(kind, {"organization": organization(settings={}), "api_key": key})
    with pytest.warns(UserWarning, match="custom_limits is not sent"):
        await api.call(
            "admin.create_organization",
            {"name": "n", "slug": "s", "custom_limits": {"max_queues": 1}},
        )
    assert api.body == {"name": "n", "slug": "s", "plan_tier": "free"}

    api = Api(kind, organization(settings={}))
    with pytest.warns(UserWarning, match="name is not sent"):
        await api.call("admin.update_organization", "o", {"name": "x", "custom_limits": {}})
    assert api.body == {"custom_limits": {}}

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await api.call("admin.update_organization", "o", {"plan_tier": "pro"})


async def test_the_code_of_an_email_login_can_be_redeemed(kind: str) -> None:
    api = Api(kind, {"type": "login", "access_token": "a", "refresh_token": "r"})
    result = await api.call("auth.verify_email_login", "me@example.com", "123456")
    assert api.requests[-1].url.path == "/api/v1/auth/email/verify"
    assert api.body == {"email": "me@example.com", "code": "123456"}
    assert (result.type, result.access_token) == ("login", "a")

    api = Api(kind, {"message": "sent"})
    await api.call("auth.start_email_login", "me@example.com")
    assert api.body == {"email": "me@example.com"}
    await api.call("auth.start_email_login", "me@example.com", turnstile_token="t")
    assert api.body == {"email": "me@example.com", "turnstile_token": "t"}


# ─────────────────────────────────────────────────────────────────────────────
# Paging
# ─────────────────────────────────────────────────────────────────────────────


async def test_api_keys_can_be_paged(kind: str) -> None:
    key = {"id": "k", "name": "n", "queues": [], "is_active": True, "created_at": NOW}
    api = Api(kind, [key], **{"X-Has-More": "true"})
    page = await api.call("api_keys.list", {"limit": 1, "offset": 2})
    assert api.query == {"limit": "1", "offset": "2"}
    assert (len(page), page.has_more, page[0].is_system) == (1, True, False)
    assert isinstance(page, list)
    await api.call("api_keys.list")
    assert api.query == {}


async def test_the_inbound_log_says_whether_more_follows(kind: str) -> None:
    api = Api(kind, [], **{"X-Has-More": "false"})
    assert (await api.call("webhooks.list_inbound_deliveries")).has_more is False


async def test_deliveries_are_filtered_and_paged(kind: str) -> None:
    rows = [
        {
            "id": str(number),
            "webhook_id": "w",
            "event": "job.created",
            "payload": {},
            "status": "failed" if number % 2 else "success",
            "attempts": 1,
            "created_at": NOW,
        }
        for number in range(10)
    ]
    api = Api(kind, rows)
    seen: list[str] = []
    offset = 0
    while page := await api.call(
        "webhooks.get_deliveries", "w", {"status": "failed", "limit": 2, "offset": offset}
    ):
        seen += [item.id for item in page]
        offset += 2
        assert page.has_more is (len(seen) < 5)
        assert offset < 20
    assert seen == ["1", "3", "5", "7", "9"]
    assert api.query == {}  # the endpoint takes none
    assert len(await api.call("webhooks.get_deliveries", "w")) == 10


async def test_organizations_are_searched_and_counted(kind: str) -> None:
    rows = [organization(usage={"jobs_today": 3})]
    api = Api(kind, {"organizations": rows, "total": 7, "limit": 1, "offset": 2})
    page = await api.call(
        "admin.list_organizations",
        {"search": "ac", "sort_by": "name", "sort_order": "asc", "limit": 1, "offset": 2},
    )
    assert api.query["search"] == "ac"
    assert (api.query["sort_by"], api.query["sort_order"]) == ("name", "asc")
    assert (page.total, page.has_more, page[0].usage) == (7, True, {"jobs_today": 3})


# ─────────────────────────────────────────────────────────────────────────────
# Answers
# ─────────────────────────────────────────────────────────────────────────────


async def test_fields_the_api_sends_are_kept(kind: str) -> None:
    api = Api(kind, {"status": "healthy", "database": True, "grpc": False, "scheduler": True})
    health = await api.call("health.get")
    assert (health.grpc, health.scheduler) == (False, True)

    api = Api(kind, organization(settings={}, pending_billing_email="new@example.com"))
    result = await api.call("organizations.get", "o")
    assert result.pending_billing_email == "new@example.com"

    counts = "pending_jobs processing_jobs completed_jobs_24h failed_jobs_24h active_workers"
    api = Api(kind, {**dict.fromkeys(counts.split(), 0), "queue_name": "q", "deadletter_jobs": 4})
    assert (await api.call("queues.get_stats", "q")).deadletter_jobs == 4

    run = {"id": "r", "schedule_id": "s", "status": "failed", "started_at": NOW}
    api = Api(kind, [{**run, "job_status": "deadletter"}])
    assert (await api.call("schedules.get_history", "s"))[0].job_status == "deadletter"


def test_the_dependency_mode_keeps_its_default() -> None:
    assert JobWithDependencies(job_id="j").dependency_mode == "all"


def test_an_answer_that_does_not_fit_is_not_printed() -> None:
    with pytest.raises(PydanticValidationError) as caught:
        CreateApiKeyResponse.model_validate({"id": 1, "key": "sp_live_secret", "name": ["x"]})
    assert "sp_live_secret" not in str(caught.value)


# ─────────────────────────────────────────────────────────────────────────────
# Webhook signatures
# ─────────────────────────────────────────────────────────────────────────────

SECRET = "whsec_1"
BODY = '{"text":"Grüße"}'.encode()


def signed(
    body: bytes = BODY, at: str | None = None, secret: str = SECRET, **changes: str
) -> dict[str, str]:
    timestamp = str(int(time.time())) if at is None else at
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    headers = {
        "X-Spooled-Timestamp": timestamp,
        "X-Spooled-Signature": f"sha256={digest.hexdigest()}",
    }
    return {**headers, **{key.replace("_", "-"): value for key, value in changes.items()}}


def test_a_genuine_delivery_is_accepted() -> None:
    assert verify_webhook_signature(BODY, signed(), SECRET)
    assert verify_webhook_signature(BODY.decode(), signed(), SECRET)
    assert verify_webhook_signature(b"\xff\x00", signed(b"\xff\x00"), SECRET)
    lower = {key.lower(): value for key, value in signed().items()}
    assert verify_webhook_signature(BODY, lower, SECRET)
    upper = signed()
    upper["X-Spooled-Signature"] = "sha256=" + upper["X-Spooled-Signature"][7:].upper()
    assert verify_webhook_signature(BODY, upper, SECRET)
    hour_old = signed(at=str(int(time.time()) - 3000))
    assert verify_webhook_signature(BODY, hour_old, SECRET, tolerance=3600)


@pytest.mark.parametrize(
    ("headers", "secret"),
    [
        (signed(secret="other"), SECRET),
        (signed(secret=""), ""),
        (signed(b"other body"), SECRET),
        (signed(at=str(int(time.time()) - 301)), SECRET),
        (signed(at=str(int(time.time()) + 86400)), SECRET),
        (signed(at="soon"), SECRET),
        (signed(at="²"), SECRET),
        (signed(at="9" * 5000), SECRET),
        (signed(at="-5"), SECRET),
        (signed(X_Spooled_Signature="sha256=zz"), SECRET),
        (signed(X_Spooled_Signature="sha1=00"), SECRET),
        (signed(X_Spooled_Signature=""), SECRET),
        ({}, SECRET),
    ],
)
def test_everything_else_is_refused_without_an_exception(
    headers: dict[str, str], secret: str
) -> None:
    assert verify_webhook_signature(BODY, headers, secret) is False


def test_a_parsed_body_is_a_mistake_of_the_caller() -> None:
    with pytest.raises(TypeError, match="raw request body"):
        verify_webhook_signature({"text": "x"}, signed(), SECRET)  # type: ignore[arg-type]

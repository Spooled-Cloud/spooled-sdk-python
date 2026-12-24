"""
Admin-related types.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from spooled.types.common import AwareDatetime, ResponseModel
from spooled.types.organizations import JsonValue, PlanTier


class AdminOrgStats(ResponseModel):
    """Organization counts from GET /admin/stats."""

    total: int
    by_plan: list[dict[str, Any]] = Field(default_factory=list)
    created_today: int
    created_this_week: int


class AdminJobStats(ResponseModel):
    """Job counts from GET /admin/stats."""

    total_active: int
    pending: int
    processing: int
    completed_24h: int
    failed_24h: int


class AdminWorkerStats(ResponseModel):
    """Worker counts from GET /admin/stats."""

    total: int
    healthy: int
    degraded: int


class AdminSystemStats(ResponseModel):
    """Process info from GET /admin/stats."""

    api_version: str
    uptime_seconds: int


class AdminStats(ResponseModel):
    """GET /admin/stats — nested org/job/worker/system counts, not flat totals."""

    organizations: AdminOrgStats
    jobs: AdminJobStats
    workers: AdminWorkerStats
    system: AdminSystemStats


class PlanInfo(ResponseModel):
    """Plan tier information."""

    tier: str
    display_name: str
    max_jobs_per_day: int | None = None
    max_active_jobs: int | None = None
    max_queues: int | None = None
    max_workers: int | None = None
    max_api_keys: int | None = None
    max_schedules: int | None = None
    max_workflows: int | None = None
    max_webhooks: int | None = None
    max_payload_size_bytes: int
    rate_limit_requests_per_second: int
    rate_limit_burst: int
    job_retention_days: int
    history_retention_days: int


class ListOrganizationsParams(BaseModel):
    """Parameters for listing organizations (admin)."""

    plan_tier: PlanTier | None = None
    # Part of the name or slug.
    search: str | None = None
    sort_by: Literal["created_at", "updated_at", "name", "slug", "plan_tier"] | None = None
    sort_order: Literal["asc", "desc"] | None = None
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    model_config = {"extra": "forbid"}


class AdminCreateOrganizationParams(BaseModel):
    """Parameters for admin creating an organization."""

    name: str = Field(..., min_length=1, max_length=100)
    slug: str = Field(..., min_length=1, max_length=100, pattern="^[a-z0-9-]+$")
    plan_tier: PlanTier = Field(default="free")
    billing_email: str | None = None
    # Not sent: the API takes them in update_organization() only.
    settings: JsonValue = None
    custom_limits: JsonValue = None

    model_config = {"extra": "forbid"}


class AdminUpdateOrganizationParams(BaseModel):
    """Parameters for admin updating an organization.

    ``custom_limits`` replaces all overrides; ``{}`` goes back to the limits of
    the plan. ``None`` leaves them as they are.
    """

    # Not sent: the API cannot rename an organization on behalf of an operator.
    name: str | None = Field(default=None, min_length=1, max_length=100)
    plan_tier: PlanTier | None = None
    billing_email: str | None = None
    settings: JsonValue = None
    custom_limits: JsonValue = None

    model_config = {"extra": "forbid"}


class AdminCreateApiKeyParams(BaseModel):
    """Parameters for admin creating an API key.

    Servers up to 0.1.131 ignore ``rate_limit`` and ``expires_at`` here: the key
    is unlimited and never expires. On such a server create the key with the
    organization's own key (``client.api_keys.create``), which applies both.
    """

    name: str = Field(..., min_length=1, max_length=100)
    queues: list[str] | None = None
    rate_limit: int | None = Field(default=None, ge=1)
    # With a time zone. A time without one is refused, not guessed.
    expires_at: AwareDatetime | None = None

    model_config = {"extra": "forbid"}


class AdminCreateApiKeyResponse(ResponseModel):
    """Response from admin creating an API key."""

    id: str
    key: str  # Raw key - only shown once!
    name: str
    created_at: datetime
    expires_at: datetime | None = None

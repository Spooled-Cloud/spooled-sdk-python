"""
API key-related types.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from spooled.types.common import AwareDatetime, ResponseModel


class ApiKey(ResponseModel):
    """Full API key model.

    ``last_used`` is coarse by design: the backend writes it at most once per
    key per 5 minutes rather than on every request, so it can lag real usage
    by that much (and stay ``None`` for a freshly used key). Do not poll it to
    detect live activity or assert on it immediately after a request.
    """

    id: str
    organization_id: str | None = None
    name: str
    key_prefix: str | None = None
    queues: list[str] | None = None
    rate_limit: int | None = None
    is_active: bool = True
    created_at: datetime
    last_used: datetime | None = None
    expires_at: datetime | None = None


class ApiKeySummary(ResponseModel):
    """Summary view of an API key.

    ``last_used`` carries the same 5-minute write coalescing as
    :class:`ApiKey`, so treat it as an approximate "recently used" marker
    rather than a per-request timestamp.
    """

    id: str
    name: str
    key_prefix: str | None = None
    queues: list[str]
    rate_limit: int | None = None
    is_active: bool
    created_at: datetime
    last_used: datetime | None = None
    expires_at: datetime | None = None
    # A key of the platform itself (the dashboard's session, for example).
    is_system: bool = False


class CreateApiKeyParams(BaseModel):
    """Parameters for creating an API key."""

    name: str = Field(..., min_length=1, max_length=100)
    queues: list[str] | None = None
    rate_limit: int | None = Field(default=None, ge=1)
    # With a time zone. A time without one is refused, not guessed.
    expires_at: AwareDatetime | None = None

    model_config = {"extra": "forbid"}


class ListApiKeysParams(BaseModel):
    """Paging of ``GET /api-keys``: newest first, 100 per page unless told otherwise."""

    limit: int | None = Field(default=None, ge=1, le=100)
    offset: int | None = Field(default=None, ge=0)

    model_config = {"extra": "forbid"}


class CreateApiKeyResponse(ResponseModel):
    """Response from creating an API key."""

    id: str
    key: str  # Raw key - only shown once!
    name: str
    queues: list[str] | None = None
    created_at: datetime
    expires_at: datetime | None = None


class UpdateApiKeyParams(BaseModel):
    """Parameters for updating an API key."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    queues: list[str] | None = None
    rate_limit: int | None = Field(default=None, ge=1)
    is_active: bool | None = None

    model_config = {"extra": "forbid"}

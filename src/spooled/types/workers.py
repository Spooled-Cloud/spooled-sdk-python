"""
Worker-related types.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from spooled.types.common import ResponseModel

# Response models read ``status`` as ``WorkerStatus | str`` so a status added
# by a newer server still parses.
WorkerStatus = Literal["healthy", "degraded", "offline", "draining"]

# Backend worker metadata is serde_json::Value (any JSON).
JsonValue = Any


class Worker(ResponseModel):
    """Full worker model."""

    id: str
    organization_id: str | None = None
    queue_name: str
    queue_names: list[str] | None = None
    hostname: str
    worker_type: str | None = None
    # Support both field names (max_concurrency from list, max_concurrent_jobs from get)
    max_concurrency: int | None = Field(default=None, alias="max_concurrent_jobs")
    current_jobs: int | None = Field(default=None, alias="current_job_count")
    status: WorkerStatus | str
    last_heartbeat: datetime
    metadata: JsonValue = None
    version: str | None = None
    registered_at: datetime | None = Field(default=None, alias="created_at")
    updated_at: datetime | None = None
    # Jobs this worker completed / failures it reported (each retry scheduled
    # or dead-letter it caused), counted by the server since backend 0.1.122.
    # None when the server does not send them.
    jobs_processed: int | None = None
    jobs_failed: int | None = None

    model_config = {"populate_by_name": True}


class WorkerSummary(ResponseModel):
    """Summary view of a worker."""

    id: str
    queue_name: str
    hostname: str
    status: WorkerStatus | str
    current_jobs: int
    max_concurrency: int
    last_heartbeat: datetime
    # Jobs this worker completed / failures it reported (each retry scheduled
    # or dead-letter it caused), counted by the server since backend 0.1.122.
    # None when the server does not send them.
    jobs_processed: int | None = None
    jobs_failed: int | None = None


class ListWorkersParams(BaseModel):
    """Which page of the workers to list (backend 0.1.135+)."""

    limit: int | None = Field(default=None, ge=1, le=100)
    offset: int | None = Field(default=None, ge=0)

    model_config = {"extra": "forbid"}


class RegisterWorkerParams(BaseModel):
    """Parameters for registering a worker.

    ``worker_id`` is optional. Supplying a stable id makes registration an
    upsert, so a worker that restarts reuses the same row, and re-registering
    an id you already own is not charged against the plan worker cap. Omit it
    and the server mints a UUID instead — but then every restart leaves the
    previous row occupying the cap until it has been silent for
    90 seconds, so a crash-looping worker on a tight plan can rate-limit
    itself out of registering. Ids belong to your organization (API 0.1.134 or
    later; before that, one of another organization was refused with 409).
    """

    queue_name: str = Field(..., min_length=1, max_length=100)
    hostname: str
    worker_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"
    )
    worker_type: str | None = None
    max_concurrency: int = Field(default=5, ge=1, le=100)
    metadata: JsonValue = None
    version: str | None = None

    model_config = {"extra": "forbid"}


class RegisterWorkerResponse(ResponseModel):
    """Response from registering a worker."""

    id: str
    queue_name: str
    lease_duration_secs: int
    heartbeat_interval_secs: int


class WorkerHeartbeatParams(BaseModel):
    """Parameters for worker heartbeat."""

    current_jobs: int = Field(ge=0)
    status: WorkerStatus | None = None
    metadata: JsonValue = None

    model_config = {"extra": "forbid"}

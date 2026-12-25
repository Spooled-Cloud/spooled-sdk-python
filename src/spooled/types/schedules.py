"""
Schedule-related types.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from spooled.types.common import ResponseModel

# Backend `tags` is serde_json::Value: object (`{"urgent": true}`) or string array.
JsonTags = dict[str, Any] | list[Any] | None
# Backend payload_template / metadata is serde_json::Value (any JSON).
JsonValue = Any


class Schedule(ResponseModel):
    """Full schedule model."""

    id: str
    organization_id: str
    name: str
    description: str | None = None
    cron_expression: str
    timezone: str
    queue_name: str
    payload_template: JsonValue
    priority: int
    max_retries: int
    timeout_seconds: int
    is_active: bool
    last_run_at: datetime | None = None
    # How the last run ended (backend 0.1.135+): ``running`` while its job has not
    # ended, ``failed`` when the job was dead-lettered or cancelled or the run
    # could not create one, None before the first run.
    last_run_status: Literal["running", "success", "failed"] | str | None = None
    next_run_at: datetime | None = None
    run_count: int
    tags: JsonTags = None
    metadata: JsonValue = None
    created_at: datetime
    updated_at: datetime


class ScheduleRun(ResponseModel):
    """Schedule execution history entry."""

    id: str
    schedule_id: str
    job_id: str | None = None
    status: str  # 'pending' | 'running' | 'completed' | 'failed'
    # The status of the job itself, for example 'deadletter'.
    job_status: str | None = None
    error_message: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class CreateScheduleParams(BaseModel):
    """Parameters for creating a schedule."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    cron_expression: str
    timezone: str = Field(default="UTC")
    # Same cap as POST /jobs. The API rejects anything outside 1-100.
    queue_name: str = Field(..., min_length=1, max_length=100)
    payload_template: JsonValue
    priority: int = Field(default=0, ge=-100, le=100)
    max_retries: int = Field(default=3, ge=0, le=100)
    timeout_seconds: int = Field(default=300, ge=1, le=86400)
    tags: JsonTags = None
    metadata: JsonValue = None

    model_config = {"extra": "forbid"}


class CreateScheduleResponse(ResponseModel):
    """Response from creating a schedule."""

    id: str
    name: str
    cron_expression: str
    next_run_at: datetime | None = None


class UpdateScheduleParams(BaseModel):
    """Parameters for updating a schedule."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    # Not sent: a schedule keeps its queue. Create a new one for another queue.
    queue_name: str | None = Field(default=None, min_length=1, max_length=255)
    payload_template: JsonValue = None
    priority: int | None = Field(default=None, ge=-100, le=100)
    max_retries: int | None = Field(default=None, ge=0, le=100)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    is_active: bool | None = None
    tags: JsonTags = None
    metadata: JsonValue = None

    model_config = {"extra": "forbid"}


class ListSchedulesParams(BaseModel):
    """Parameters for listing schedules."""

    queue_name: str | None = None
    is_active: bool | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)

    model_config = {"extra": "forbid"}


class TriggerScheduleResponse(ResponseModel):
    """Response from manually triggering a schedule."""

    job_id: str
    triggered_at: datetime

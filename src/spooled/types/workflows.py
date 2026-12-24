"""
Workflow-related types.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from spooled.types.common import AwareDatetime, ResponseModel

# Backend workflow job payload is serde_json::Value (any JSON).
JsonValue = Any

# Response models read ``status`` as ``WorkflowStatus | str`` so a status
# added by a newer server still parses.
WorkflowStatus = Literal["pending", "running", "completed", "failed", "cancelled"]


class WorkflowResponse(ResponseModel):
    """Workflow response model."""

    id: str
    name: str
    status: WorkflowStatus | str
    total_jobs: int | None = None  # Not always returned
    completed_jobs: int | None = None  # Not always returned
    failed_jobs: int | None = None  # Not always returned
    progress_percent: float | None = None  # Not always returned
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    description: str | None = None
    # Backend Workflow.metadata is serde_json::Value (any JSON).
    metadata: JsonValue = None

    @model_validator(mode="before")
    @classmethod
    def map_detail_progress(cls, data: Any) -> Any:
        """GET /workflows/{id} puts counts under progress, not total_jobs."""
        if not isinstance(data, dict):
            return data
        progress = data.get("progress")
        if not isinstance(progress, dict):
            return data
        data = dict(data)
        if data.get("total_jobs") is None:
            data["total_jobs"] = progress.get("total")
        if data.get("completed_jobs") is None:
            data["completed_jobs"] = progress.get("completed")
        if data.get("failed_jobs") is None:
            data["failed_jobs"] = progress.get("failed")
        if data.get("progress_percent") is None:
            total = progress.get("total") or 0
            completed = progress.get("completed") or 0
            data["progress_percent"] = (completed / total * 100.0) if total else 0.0
        return data


class WorkflowJobDefinition(BaseModel):
    """Job definition within a workflow."""

    key: str = Field(..., min_length=1, max_length=100)
    # Same cap as POST /jobs. The API rejects anything outside 1-100.
    queue_name: str = Field(..., min_length=1, max_length=100)
    payload: JsonValue
    depends_on: list[str] | None = None
    dependency_mode: Literal["all", "any"] | None = None
    priority: int | None = Field(default=None, ge=-100, le=100)
    max_retries: int | None = Field(default=None, ge=0, le=100)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    # With a time zone. A time without one is refused, not guessed.
    expires_at: AwareDatetime | None = None

    model_config = {"extra": "forbid"}


class WorkflowJobMapping(ResponseModel):
    """Mapping from job key to job ID."""

    key: str
    job_id: str


class CreateWorkflowParams(BaseModel):
    """Parameters for creating a workflow."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    jobs: list[WorkflowJobDefinition]
    metadata: JsonValue = None

    model_config = {"extra": "forbid"}


class CreateWorkflowResponse(ResponseModel):
    """Response from creating a workflow.

    Backend ``CreateWorkflowResponse`` also sends ``status`` (usually
    ``pending``).
    """

    workflow_id: str
    job_ids: list[WorkflowJobMapping]
    status: str = ""


class ListWorkflowsParams(BaseModel):
    """Parameters for listing workflows."""

    status: WorkflowStatus | None = None
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    model_config = {"extra": "forbid"}


class JobDependency(ResponseModel):
    """A job dependency edge from GET /jobs/{id}/dependencies."""

    job_id: str
    status: str
    queue_name: str | None = None
    completed: bool = False

    @model_validator(mode="after")
    def derive_completed(self) -> JobDependency:
        # API sends status, not completed. Without this, completed stayed False
        # even when status was "completed".
        if not self.completed:
            self.completed = self.status == "completed"
        return self


class JobWithDependencies(ResponseModel):
    """Job with its dependencies."""

    job_id: str
    dependencies: list[JobDependency] = Field(default_factory=list)
    dependents: list[JobDependency] = Field(default_factory=list)
    # The API does not say it here, then this is only its default. The job
    # itself has the real one (``jobs.get``).
    dependency_mode: Literal["all", "any"] | str | None = "all"
    dependencies_met: bool = False


class AddDependenciesParams(BaseModel):
    """Parameters for adding dependencies to a job."""

    dependency_job_ids: list[str]
    dependency_mode: Literal["all", "any"] = Field(default="all")

    model_config = {"extra": "forbid"}

    def to_payload(self) -> dict[str, Any]:
        """Backend body: ``depends_on`` + ``dependency_mode``."""
        return {
            "depends_on": self.dependency_job_ids,
            "dependency_mode": self.dependency_mode,
        }


class AddDependenciesResponse(ResponseModel):
    """Response from adding dependencies."""

    model_config = ConfigDict(populate_by_name=True)

    added_count: int = Field(
        default=0,
        validation_alias=AliasChoices("added_count", "dependencies_added"),
    )
    dependencies_met: bool = False
    job_id: str | None = None


class WorkflowJobError(ResponseModel):
    """Error on a workflow job (`JobErrorResponse`)."""

    model_config = ConfigDict(populate_by_name=True)

    type: str = Field(default="JobError", validation_alias=AliasChoices("type", "error_type"))
    message: str = ""
    stack: str | None = None


class WorkflowJob(ResponseModel):
    """A job within a workflow.

    GET /workflows/{id} sends ``result``, ``error``, and ``metadata`` (job tags)
    on each job. Those used to be dropped because they were not on this model.
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str
    # The creation-time job key. Backend 0.1.129+ returns it on workflow
    # details; ``None`` for workflows created earlier (the key was not stored),
    # where only the ``POST /workflows`` response maps keys to job IDs.
    key: str | None = None
    queue_name: str = Field(
        default="",
        validation_alias=AliasChoices("queue_name", "queue"),
    )
    status: str
    payload: JsonValue = None
    result: JsonValue = None
    error: WorkflowJobError | None = None
    metadata: JsonValue = None
    priority: int = 0
    max_retries: int | None = None
    attempt: int | None = None
    timeout_seconds: int | None = None
    depends_on: list[str] | None = None
    dependency_mode: Literal["all", "any"] | str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    workflow_id: str | None = None
    parent_job_id: str | None = None


class WorkflowJobStatus(ResponseModel):
    """Status summary of a job within a workflow.

    ``key`` is ``None``: ``GET /workflows/{id}`` does not return job keys. Map
    ``job_id`` back to a key with the ``job_ids`` from ``workflows.create()``.
    """

    key: str | None = None
    job_id: str
    status: str
    progress: float | None = None

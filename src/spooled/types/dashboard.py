"""
Dashboard-related types.
"""

from __future__ import annotations

from datetime import datetime

from spooled.types.common import ResponseModel


class SystemInfo(ResponseModel):
    """System information."""

    version: str
    uptime_seconds: int
    started_at: datetime
    database_status: str
    cache_status: str
    environment: str


class JobSummaryStats(ResponseModel):
    """Job statistics summary."""

    total: int
    pending: int
    scheduled: int | None = None
    processing: int
    completed_24h: int
    failed_24h: int
    deadletter: int
    avg_wait_time_ms: float | None = None
    avg_processing_time_ms: float | None = None


class QueueSummaryInfo(ResponseModel):
    """Queue summary for dashboard."""

    name: str
    pending: int
    processing: int
    paused: bool


class WorkerSummaryInfo(ResponseModel):
    """Worker summary for dashboard."""

    total: int
    healthy: int
    unhealthy: int


class RecentActivity(ResponseModel):
    """Recent activity metrics."""

    jobs_created_1h: int
    jobs_completed_1h: int
    jobs_failed_1h: int


class DashboardData(ResponseModel):
    """Full dashboard data."""

    system: SystemInfo
    jobs: JobSummaryStats
    queues: list[QueueSummaryInfo]
    workers: WorkerSummaryInfo
    recent_activity: RecentActivity

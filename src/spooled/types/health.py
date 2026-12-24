"""
Health-related types.
"""

from __future__ import annotations

from spooled.types.common import ResponseModel


class HealthResponse(ResponseModel):
    """Health check response."""

    status: str  # 'healthy' | 'unhealthy'
    version: str | None = None
    database: bool | None = None
    cache: bool | None = None
    grpc: bool | None = None
    scheduler: bool | None = None
    uptime_seconds: int | None = None

"""
Health resource for Spooled SDK.
"""

from __future__ import annotations

from typing import Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.health import HealthResponse

# A probe asks how the API is right now: no retries, and neither held back by
# the circuit breaker nor counted by it.
_PROBE: dict[str, Any] = {
    "skip_api_prefix": True,
    "skip_retry": True,
    "skip_circuit_breaker": True,
}


class HealthResource(BaseResource):
    """Health resource (sync)."""

    def get(self) -> HealthResponse:
        """Get full health check.

        Raises ``ServerError`` at once, without retries, when the API is
        unhealthy; ``error.details`` then holds its report.
        """
        data = self._http.get("/health", **_PROBE)
        return HealthResponse.model_validate(data)

    def liveness(self) -> bool:
        """Check if service is alive."""
        try:
            self._http.get("/health/live", **_PROBE)
            return True
        except Exception:
            return False

    def readiness(self) -> bool:
        """Check if service is ready."""
        try:
            self._http.get("/health/ready", **_PROBE)
            return True
        except Exception:
            return False


class AsyncHealthResource(AsyncBaseResource):
    """Health resource (async)."""

    async def get(self) -> HealthResponse:
        """Get full health check.

        Raises ``ServerError`` at once, without retries, when the API is
        unhealthy; ``error.details`` then holds its report.
        """
        data = await self._http.get("/health", **_PROBE)
        return HealthResponse.model_validate(data)

    async def liveness(self) -> bool:
        """Check if service is alive."""
        try:
            await self._http.get("/health/live", **_PROBE)
            return True
        except Exception:
            return False

    async def readiness(self) -> bool:
        """Check if service is ready."""
        try:
            await self._http.get("/health/ready", **_PROBE)
            return True
        except Exception:
            return False

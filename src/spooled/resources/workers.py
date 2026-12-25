"""
Workers resource for Spooled SDK.
"""

from __future__ import annotations

from typing import Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.common import Page, parse_has_more
from spooled.types.workers import (
    ListWorkersParams,
    RegisterWorkerParams,
    RegisterWorkerResponse,
    Worker,
    WorkerHeartbeatParams,
    WorkerSummary,
)
from spooled.utils.path import id_segment


class WorkersResource(BaseResource):
    """Workers resource (sync)."""

    def list(self, params: ListWorkersParams | dict[str, Any] | None = None) -> Page[WorkerSummary]:
        """List workers, those that report first, at most 100 at a time.

        Returns a list with ``has_more`` (from ``X-Has-More``): when it is
        ``True``, ask for the next page with ``offset + len(page)``. It is
        ``None`` from a server older than 0.1.135, which has no paging and sends
        the first 100 whatever ``params`` say.
        """
        if isinstance(params, dict):
            params = ListWorkersParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data, headers = self._http.get("/workers", params=query_params, with_headers=True)
        return Page(
            (WorkerSummary.model_validate(item) for item in data), has_more=parse_has_more(headers)
        )

    def get(self, worker_id: str) -> Worker:
        """Get a worker by ID."""
        data = self._http.get(f"/workers/{id_segment(worker_id, 'worker id')}")
        return Worker.model_validate(data)

    def register(self, params: RegisterWorkerParams | dict[str, Any]) -> RegisterWorkerResponse:
        """Register a worker."""
        if isinstance(params, dict):
            params = RegisterWorkerParams.model_validate(params)
        data = self._http.post("/workers/register", params.model_dump(exclude_none=True))
        return RegisterWorkerResponse.model_validate(data)

    def heartbeat(
        self,
        worker_id: str,
        params: WorkerHeartbeatParams | dict[str, Any],
    ) -> None:
        """Send worker heartbeat."""
        if isinstance(params, dict):
            params = WorkerHeartbeatParams.model_validate(params)
        # Replaying a heartbeat only refreshes last_heartbeat again, so it is safe
        # to retry on network errors, timeouts and 5xx. An open circuit breaker
        # must not make a healthy worker look offline.
        self._http.post(
            f"/workers/{id_segment(worker_id, 'worker id')}/heartbeat",
            params.model_dump(exclude_none=True),
            idempotent=True,
            skip_circuit_breaker=True,
        )

    def deregister(self, worker_id: str) -> None:
        """Deregister a worker, also while the circuit breaker is open."""
        # A worker that is offline already stays so. One that stops right after an
        # outage would keep its place in the plan's worker limit.
        self._http.post(
            f"/workers/{id_segment(worker_id, 'worker id')}/deregister",
            idempotent=True,
            skip_circuit_breaker=True,
        )


class AsyncWorkersResource(AsyncBaseResource):
    """Workers resource (async)."""

    async def list(
        self, params: ListWorkersParams | dict[str, Any] | None = None
    ) -> Page[WorkerSummary]:
        """List workers, those that report first, at most 100 at a time.

        Returns a list with ``has_more`` (from ``X-Has-More``): when it is
        ``True``, ask for the next page with ``offset + len(page)``. It is
        ``None`` from a server older than 0.1.135, which has no paging and sends
        the first 100 whatever ``params`` say.
        """
        if isinstance(params, dict):
            params = ListWorkersParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data, headers = await self._http.get("/workers", params=query_params, with_headers=True)
        return Page(
            (WorkerSummary.model_validate(item) for item in data), has_more=parse_has_more(headers)
        )

    async def get(self, worker_id: str) -> Worker:
        """Get a worker by ID."""
        data = await self._http.get(f"/workers/{id_segment(worker_id, 'worker id')}")
        return Worker.model_validate(data)

    async def register(
        self, params: RegisterWorkerParams | dict[str, Any]
    ) -> RegisterWorkerResponse:
        """Register a worker."""
        if isinstance(params, dict):
            params = RegisterWorkerParams.model_validate(params)
        data = await self._http.post("/workers/register", params.model_dump(exclude_none=True))
        return RegisterWorkerResponse.model_validate(data)

    async def heartbeat(
        self,
        worker_id: str,
        params: WorkerHeartbeatParams | dict[str, Any],
    ) -> None:
        """Send worker heartbeat."""
        if isinstance(params, dict):
            params = WorkerHeartbeatParams.model_validate(params)
        # Replaying a heartbeat only refreshes last_heartbeat again, so it is safe
        # to retry on network errors, timeouts and 5xx. An open circuit breaker
        # must not make a healthy worker look offline.
        await self._http.post(
            f"/workers/{id_segment(worker_id, 'worker id')}/heartbeat",
            params.model_dump(exclude_none=True),
            idempotent=True,
            skip_circuit_breaker=True,
        )

    async def deregister(self, worker_id: str) -> None:
        """Deregister a worker, also while the circuit breaker is open."""
        # A worker that is offline already stays so. One that stops right after an
        # outage would keep its place in the plan's worker limit.
        await self._http.post(
            f"/workers/{id_segment(worker_id, 'worker id')}/deregister",
            idempotent=True,
            skip_circuit_breaker=True,
        )

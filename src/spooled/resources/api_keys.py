"""
API Keys resource for Spooled SDK.
"""

from __future__ import annotations

from typing import Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.api_keys import (
    ApiKey,
    ApiKeySummary,
    CreateApiKeyParams,
    CreateApiKeyResponse,
    ListApiKeysParams,
    UpdateApiKeyParams,
)
from spooled.types.common import Page, parse_has_more
from spooled.utils.path import id_segment


class ApiKeysResource(BaseResource):
    """API Keys resource (sync)."""

    def list(self, params: ListApiKeysParams | dict[str, Any] | None = None) -> Page[ApiKeySummary]:
        """List API keys, newest first, at most 100 at a time.

        Returns a list with ``has_more`` (from ``X-Has-More``): when it is
        ``True``, ask for the next page with ``offset + limit``.
        """
        if isinstance(params, dict):
            params = ListApiKeysParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data, headers = self._http.get("/api-keys", params=query_params, with_headers=True)
        return Page(
            (ApiKeySummary.model_validate(item) for item in data), has_more=parse_has_more(headers)
        )

    def create(self, params: CreateApiKeyParams | dict[str, Any]) -> CreateApiKeyResponse:
        """Create a new API key."""
        if isinstance(params, dict):
            params = CreateApiKeyParams.model_validate(params)
        data = self._http.post("/api-keys", params.model_dump(exclude_none=True, mode="json"))
        return CreateApiKeyResponse.model_validate(data)

    def get(self, key_id: str) -> ApiKey:
        """Get an API key by ID."""
        data = self._http.get(f"/api-keys/{id_segment(key_id, 'API key id')}")
        return ApiKey.model_validate(data)

    def update(self, key_id: str, params: UpdateApiKeyParams | dict[str, Any]) -> ApiKey:
        """Update an API key."""
        if isinstance(params, dict):
            params = UpdateApiKeyParams.model_validate(params)
        data = self._http.put(
            f"/api-keys/{id_segment(key_id, 'API key id')}", params.model_dump(exclude_none=True)
        )
        return ApiKey.model_validate(data)

    def delete(self, key_id: str) -> None:
        """Revoke an API key."""
        self._http.delete(f"/api-keys/{id_segment(key_id, 'API key id')}")


class AsyncApiKeysResource(AsyncBaseResource):
    """API Keys resource (async)."""

    async def list(
        self, params: ListApiKeysParams | dict[str, Any] | None = None
    ) -> Page[ApiKeySummary]:
        """List API keys, newest first, at most 100 at a time.

        Returns a list with ``has_more`` (from ``X-Has-More``): when it is
        ``True``, ask for the next page with ``offset + limit``.
        """
        if isinstance(params, dict):
            params = ListApiKeysParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data, headers = await self._http.get("/api-keys", params=query_params, with_headers=True)
        return Page(
            (ApiKeySummary.model_validate(item) for item in data), has_more=parse_has_more(headers)
        )

    async def create(self, params: CreateApiKeyParams | dict[str, Any]) -> CreateApiKeyResponse:
        """Create a new API key."""
        if isinstance(params, dict):
            params = CreateApiKeyParams.model_validate(params)
        data = await self._http.post("/api-keys", params.model_dump(exclude_none=True, mode="json"))
        return CreateApiKeyResponse.model_validate(data)

    async def get(self, key_id: str) -> ApiKey:
        """Get an API key by ID."""
        data = await self._http.get(f"/api-keys/{id_segment(key_id, 'API key id')}")
        return ApiKey.model_validate(data)

    async def update(self, key_id: str, params: UpdateApiKeyParams | dict[str, Any]) -> ApiKey:
        """Update an API key."""
        if isinstance(params, dict):
            params = UpdateApiKeyParams.model_validate(params)
        data = await self._http.put(
            f"/api-keys/{id_segment(key_id, 'API key id')}", params.model_dump(exclude_none=True)
        )
        return ApiKey.model_validate(data)

    async def delete(self, key_id: str) -> None:
        """Revoke an API key."""
        await self._http.delete(f"/api-keys/{id_segment(key_id, 'API key id')}")

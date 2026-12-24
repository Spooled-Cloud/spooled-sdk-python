"""
Admin resource for Spooled SDK.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.admin import (
    AdminCreateApiKeyParams,
    AdminCreateApiKeyResponse,
    AdminCreateOrganizationParams,
    AdminStats,
    AdminUpdateOrganizationParams,
    ListOrganizationsParams,
    PlanInfo,
)
from spooled.types.common import Page, without_ignored
from spooled.types.organizations import CreateOrganizationResponse, Organization
from spooled.utils.path import id_segment

if TYPE_CHECKING:
    from spooled.utils.async_http import AsyncHttpClient
    from spooled.utils.http import HttpClient


def _create_body(params: AdminCreateOrganizationParams) -> dict[str, Any]:
    return without_ignored(
        params,
        params.model_dump(exclude_none=True),
        ["settings", "custom_limits"],
        "Set it with admin.update_organization() afterwards.",
    )


def _update_body(params: AdminUpdateOrganizationParams) -> dict[str, Any]:
    return without_ignored(
        params,
        params.model_dump(exclude_none=True),
        ["name"],
        "The organization itself can change its name (organizations.update).",
    )


def _organizations_from_admin_list(data: Any) -> Page[Organization]:
    """GET /admin/organizations returns `{organizations, total, limit, offset}`."""
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        raw = data.get("organizations")
        items = raw if isinstance(raw, list) else []
    else:
        items = []
    orgs: list[Organization] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        # List rows omit `settings`, which Organization requires on GET-by-id.
        if "settings" not in item:
            item = {**item, "settings": {}}
        orgs.append(Organization.model_validate(item))
    total = data.get("total") if isinstance(data, dict) else None
    if not isinstance(total, int):
        return Page(orgs)
    offset = data.get("offset") or 0
    return Page(orgs, has_more=offset + len(orgs) < total, total=total)


class AdminResource(BaseResource):
    """Admin resource (sync). Requires admin_key."""

    def __init__(self, http: HttpClient, admin_key: str | None = None) -> None:
        super().__init__(http)
        self._admin_key = admin_key

    def _get_headers(self) -> dict[str, str]:
        """Get admin headers."""
        if not self._admin_key:
            raise ValueError("Admin key is required for admin operations")
        return {"X-Admin-Key": self._admin_key}

    def list_organizations(
        self, params: ListOrganizationsParams | dict[str, Any] | None = None
    ) -> Page[Organization]:
        """List organizations with their usage. ``total`` counts all matches."""
        if isinstance(params, dict):
            params = ListOrganizationsParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data = self._http.get(
            "/admin/organizations", params=query_params, headers=self._get_headers()
        )
        return _organizations_from_admin_list(data)

    def get_organization(self, org_id: str) -> Organization:
        """Get an organization by ID."""
        data = self._http.get(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            headers=self._get_headers(),
        )
        return Organization.model_validate(data)

    def create_organization(
        self, params: AdminCreateOrganizationParams | dict[str, Any]
    ) -> CreateOrganizationResponse:
        """Create a new organization.

        POST /admin/organizations returns `{organization, api_key}`. The raw
        key is only in this response.
        """
        if isinstance(params, dict):
            params = AdminCreateOrganizationParams.model_validate(params)
        data = self._http.post(
            "/admin/organizations",
            _create_body(params),
            headers=self._get_headers(),
        )
        return CreateOrganizationResponse.model_validate(data)

    def update_organization(
        self, org_id: str, params: AdminUpdateOrganizationParams | dict[str, Any]
    ) -> Organization:
        """Update an organization."""
        if isinstance(params, dict):
            params = AdminUpdateOrganizationParams.model_validate(params)
        data = self._http.patch(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            _update_body(params),
            headers=self._get_headers(),
        )
        return Organization.model_validate(data)

    def delete_organization(self, org_id: str, hard: bool = False) -> None:
        """Delete an organization."""
        self._http.delete(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            params={"hard_delete": "true"} if hard else None,
            headers=self._get_headers(),
        )

    def create_api_key(
        self, org_id: str, params: AdminCreateApiKeyParams | dict[str, Any]
    ) -> AdminCreateApiKeyResponse:
        """Create an API key for an organization."""
        if isinstance(params, dict):
            params = AdminCreateApiKeyParams.model_validate(params)
        data = self._http.post(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}/api-keys",
            params.model_dump(exclude_none=True, mode="json"),
            headers=self._get_headers(),
        )
        return AdminCreateApiKeyResponse.model_validate(data)

    def reset_usage(self, org_id: str) -> None:
        """Reset usage counters for an organization."""
        self._http.post(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}/reset-usage",
            headers=self._get_headers(),
        )

    def get_stats(self) -> AdminStats:
        """Get platform-wide statistics."""
        data = self._http.get("/admin/stats", headers=self._get_headers())
        return AdminStats.model_validate(data)

    def list_plans(self) -> list[PlanInfo]:
        """List all plan tiers and limits."""
        data = self._http.get("/admin/plans", headers=self._get_headers())
        return [PlanInfo.model_validate(item) for item in data]


class AsyncAdminResource(AsyncBaseResource):
    """Admin resource (async). Requires admin_key."""

    def __init__(self, http: AsyncHttpClient, admin_key: str | None = None) -> None:
        super().__init__(http)
        self._admin_key = admin_key

    def _get_headers(self) -> dict[str, str]:
        """Get admin headers."""
        if not self._admin_key:
            raise ValueError("Admin key is required for admin operations")
        return {"X-Admin-Key": self._admin_key}

    async def list_organizations(
        self, params: ListOrganizationsParams | dict[str, Any] | None = None
    ) -> Page[Organization]:
        """List organizations with their usage. ``total`` counts all matches."""
        if isinstance(params, dict):
            params = ListOrganizationsParams.model_validate(params)
        query_params = params.model_dump(exclude_none=True) if params else None
        data = await self._http.get(
            "/admin/organizations", params=query_params, headers=self._get_headers()
        )
        return _organizations_from_admin_list(data)

    async def get_organization(self, org_id: str) -> Organization:
        """Get an organization by ID."""
        data = await self._http.get(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            headers=self._get_headers(),
        )
        return Organization.model_validate(data)

    async def create_organization(
        self, params: AdminCreateOrganizationParams | dict[str, Any]
    ) -> CreateOrganizationResponse:
        """Create a new organization.

        POST /admin/organizations returns `{organization, api_key}`. The raw
        key is only in this response.
        """
        if isinstance(params, dict):
            params = AdminCreateOrganizationParams.model_validate(params)
        data = await self._http.post(
            "/admin/organizations",
            _create_body(params),
            headers=self._get_headers(),
        )
        return CreateOrganizationResponse.model_validate(data)

    async def update_organization(
        self, org_id: str, params: AdminUpdateOrganizationParams | dict[str, Any]
    ) -> Organization:
        """Update an organization."""
        if isinstance(params, dict):
            params = AdminUpdateOrganizationParams.model_validate(params)
        data = await self._http.patch(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            _update_body(params),
            headers=self._get_headers(),
        )
        return Organization.model_validate(data)

    async def delete_organization(self, org_id: str, hard: bool = False) -> None:
        """Delete an organization."""
        await self._http.delete(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}",
            params={"hard_delete": "true"} if hard else None,
            headers=self._get_headers(),
        )

    async def create_api_key(
        self, org_id: str, params: AdminCreateApiKeyParams | dict[str, Any]
    ) -> AdminCreateApiKeyResponse:
        """Create an API key for an organization."""
        if isinstance(params, dict):
            params = AdminCreateApiKeyParams.model_validate(params)
        data = await self._http.post(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}/api-keys",
            params.model_dump(exclude_none=True, mode="json"),
            headers=self._get_headers(),
        )
        return AdminCreateApiKeyResponse.model_validate(data)

    async def reset_usage(self, org_id: str) -> None:
        """Reset usage counters for an organization."""
        await self._http.post(
            f"/admin/organizations/{id_segment(org_id, 'organization id')}/reset-usage",
            headers=self._get_headers(),
        )

    async def get_stats(self) -> AdminStats:
        """Get platform-wide statistics."""
        data = await self._http.get("/admin/stats", headers=self._get_headers())
        return AdminStats.model_validate(data)

    async def list_plans(self) -> list[PlanInfo]:
        """List all plan tiers and limits."""
        data = await self._http.get("/admin/plans", headers=self._get_headers())
        return [PlanInfo.model_validate(item) for item in data]

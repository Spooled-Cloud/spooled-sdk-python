"""
Webhooks resource for Spooled SDK.
"""

from __future__ import annotations

import builtins
from typing import Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.common import Page, parse_has_more
from spooled.types.webhooks import (
    CreateOutgoingWebhookParams,
    InboundWebhookDelivery,
    ListDeliveriesParams,
    ListInboundDeliveriesParams,
    OutgoingWebhook,
    OutgoingWebhookDelivery,
    RetryDeliveryResponse,
    TestWebhookResponse,
    UpdateOutgoingWebhookParams,
)
from spooled.utils.path import id_segment


def _pick_deliveries(
    deliveries: list[OutgoingWebhookDelivery], params: ListDeliveriesParams | None
) -> Page[OutgoingWebhookDelivery]:
    if params is None:
        return Page(deliveries, has_more=False)
    if params.status is not None:
        deliveries = [item for item in deliveries if item.status == params.status]
    end = params.offset + params.limit
    return Page(deliveries[params.offset : end], has_more=len(deliveries) > end)


class WebhooksResource(BaseResource):
    """Outgoing webhooks resource (sync)."""

    def list(self) -> builtins.list[OutgoingWebhook]:
        """List all outgoing webhooks."""
        data = self._http.get("/outgoing-webhooks")
        return [OutgoingWebhook.model_validate(item) for item in data]

    def create(self, params: CreateOutgoingWebhookParams | dict[str, Any]) -> OutgoingWebhook:
        """Create an outgoing webhook."""
        if isinstance(params, dict):
            params = CreateOutgoingWebhookParams.model_validate(params)
        data = self._http.post("/outgoing-webhooks", params.model_dump(exclude_none=True))
        return OutgoingWebhook.model_validate(data)

    def get(self, webhook_id: str) -> OutgoingWebhook:
        """Get an outgoing webhook by ID."""
        data = self._http.get(f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}")
        return OutgoingWebhook.model_validate(data)

    def update(
        self, webhook_id: str, params: UpdateOutgoingWebhookParams | dict[str, Any]
    ) -> OutgoingWebhook:
        """Update an outgoing webhook.

        Omitted fields keep their current values. Passing ``secret=None``
        explicitly clears the signing secret, after which deliveries go out
        unsigned with no ``X-Spooled-Signature`` header — so only include
        ``secret`` when you mean to replace or clear it.
        """
        if isinstance(params, dict):
            params = UpdateOutgoingWebhookParams.model_validate(params)
        data = self._http.put(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}", params.to_payload()
        )
        return OutgoingWebhook.model_validate(data)

    def delete(self, webhook_id: str) -> None:
        """Delete an outgoing webhook."""
        self._http.delete(f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}")

    def test(self, webhook_id: str) -> TestWebhookResponse:
        """Test an outgoing webhook."""
        data = self._http.post(f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/test")
        return TestWebhookResponse.model_validate(data)

    def get_deliveries(
        self, webhook_id: str, params: ListDeliveriesParams | dict[str, Any] | None = None
    ) -> Page[OutgoingWebhookDelivery]:
        """Get webhook delivery history, newest first.

        The API keeps the newest 100 deliveries of a webhook readable. ``status``,
        ``limit`` and ``offset`` pick from those; ``has_more`` says whether another
        page of them follows.
        """
        if isinstance(params, dict):
            params = ListDeliveriesParams.model_validate(params)
        data = self._http.get(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/deliveries"
        )
        return _pick_deliveries(
            [OutgoingWebhookDelivery.model_validate(item) for item in data], params
        )

    def retry_delivery(self, webhook_id: str, delivery_id: str) -> RetryDeliveryResponse:
        """Retry a failed webhook delivery."""
        data = self._http.post(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/retry/{id_segment(delivery_id, 'delivery id')}"
        )
        return RetryDeliveryResponse.model_validate(data)

    def list_inbound_deliveries(
        self, params: ListInboundDeliveriesParams | dict[str, Any] | None = None
    ) -> Page[InboundWebhookDelivery]:
        """List the inbound webhook log (``GET /webhooks/deliveries``), newest first.

        Requests accepted by ``POST /webhooks/{org_id}/custom``, without their
        payloads. Needs an unrestricted API key (a queue-scoped key gets 403).
        """
        if isinstance(params, dict):
            params = ListInboundDeliveriesParams.model_validate(params)
        query_params = params.to_query() if params else None
        data, headers = self._http.get(
            "/webhooks/deliveries", params=query_params, with_headers=True
        )
        return Page(
            (InboundWebhookDelivery.model_validate(item) for item in data),
            has_more=parse_has_more(headers),
        )


class AsyncWebhooksResource(AsyncBaseResource):
    """Outgoing webhooks resource (async)."""

    async def list(self) -> builtins.list[OutgoingWebhook]:
        """List all outgoing webhooks."""
        data = await self._http.get("/outgoing-webhooks")
        return [OutgoingWebhook.model_validate(item) for item in data]

    async def create(self, params: CreateOutgoingWebhookParams | dict[str, Any]) -> OutgoingWebhook:
        """Create an outgoing webhook."""
        if isinstance(params, dict):
            params = CreateOutgoingWebhookParams.model_validate(params)
        data = await self._http.post("/outgoing-webhooks", params.model_dump(exclude_none=True))
        return OutgoingWebhook.model_validate(data)

    async def get(self, webhook_id: str) -> OutgoingWebhook:
        """Get an outgoing webhook by ID."""
        data = await self._http.get(f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}")
        return OutgoingWebhook.model_validate(data)

    async def update(
        self, webhook_id: str, params: UpdateOutgoingWebhookParams | dict[str, Any]
    ) -> OutgoingWebhook:
        """Update an outgoing webhook.

        Omitted fields keep their current values. Passing ``secret=None``
        explicitly clears the signing secret, after which deliveries go out
        unsigned with no ``X-Spooled-Signature`` header — so only include
        ``secret`` when you mean to replace or clear it.
        """
        if isinstance(params, dict):
            params = UpdateOutgoingWebhookParams.model_validate(params)
        data = await self._http.put(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}", params.to_payload()
        )
        return OutgoingWebhook.model_validate(data)

    async def delete(self, webhook_id: str) -> None:
        """Delete an outgoing webhook."""
        await self._http.delete(f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}")

    async def test(self, webhook_id: str) -> TestWebhookResponse:
        """Test an outgoing webhook."""
        data = await self._http.post(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/test"
        )
        return TestWebhookResponse.model_validate(data)

    async def get_deliveries(
        self, webhook_id: str, params: ListDeliveriesParams | dict[str, Any] | None = None
    ) -> Page[OutgoingWebhookDelivery]:
        """Get webhook delivery history, newest first.

        The API keeps the newest 100 deliveries of a webhook readable. ``status``,
        ``limit`` and ``offset`` pick from those; ``has_more`` says whether another
        page of them follows.
        """
        if isinstance(params, dict):
            params = ListDeliveriesParams.model_validate(params)
        data = await self._http.get(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/deliveries"
        )
        return _pick_deliveries(
            [OutgoingWebhookDelivery.model_validate(item) for item in data], params
        )

    async def retry_delivery(self, webhook_id: str, delivery_id: str) -> RetryDeliveryResponse:
        """Retry a failed webhook delivery."""
        data = await self._http.post(
            f"/outgoing-webhooks/{id_segment(webhook_id, 'webhook id')}/retry/{id_segment(delivery_id, 'delivery id')}"
        )
        return RetryDeliveryResponse.model_validate(data)

    async def list_inbound_deliveries(
        self, params: ListInboundDeliveriesParams | dict[str, Any] | None = None
    ) -> Page[InboundWebhookDelivery]:
        """List the inbound webhook log (``GET /webhooks/deliveries``), newest first.

        Requests accepted by ``POST /webhooks/{org_id}/custom``, without their
        payloads. Needs an unrestricted API key (a queue-scoped key gets 403).
        """
        if isinstance(params, dict):
            params = ListInboundDeliveriesParams.model_validate(params)
        query_params = params.to_query() if params else None
        data, headers = await self._http.get(
            "/webhooks/deliveries", params=query_params, with_headers=True
        )
        return Page(
            (InboundWebhookDelivery.model_validate(item) for item in data),
            has_more=parse_has_more(headers),
        )

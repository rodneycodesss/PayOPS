from typing import Any, Dict, List, Optional
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import TenantContext, require_any_permission
from app.models.webhooks_outbound import OutboundWebhookDelivery, TenantWebhookEndpoint
from app.services.audit_service import AuditService
from app.services.outbound_webhook_service import OutboundWebhookService, SUPPORTED_WEBHOOK_EVENTS

router = APIRouter(prefix="/webhooks", tags=["Outbound Tenant Webhooks"])


class CreateWebhookEndpointRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    url: str = Field(..., min_length=8, max_length=500)
    description: Optional[str] = Field(default=None, max_length=255)
    subscribed_events: List[str] = Field(default_factory=lambda: ["payment.succeeded", "invoice.issued"])


class UpdateWebhookEndpointRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    url: Optional[str] = Field(default=None, min_length=8, max_length=500)
    description: Optional[str] = Field(default=None, max_length=255)
    subscribed_events: Optional[List[str]] = None
    is_active: Optional[bool] = None


def _serialize_endpoint(ep: TenantWebhookEndpoint) -> Dict[str, Any]:
    return {
        "id": ep.id,
        "name": ep.name,
        "url": ep.url,
        "description": ep.description,
        "subscribed_events": ep.subscribed_events or [],
        "secret_hint": ep.secret_hint,
        "is_active": ep.is_active,
        "failure_count": ep.failure_count,
        "last_delivered_at": ep.last_delivered_at,
        "created_at": ep.created_at,
    }


def _serialize_delivery(d: OutboundWebhookDelivery) -> Dict[str, Any]:
    return {
        "id": d.id,
        "endpoint_id": d.endpoint_id,
        "event_type": d.event_type,
        "event_id": d.event_id,
        "status": d.status,
        "attempts": d.attempts,
        "max_attempts": d.max_attempts,
        "next_retry_at": d.next_retry_at,
        "response_status_code": d.response_status_code,
        "response_body_excerpt": d.response_body_excerpt,
        "last_error": d.last_error,
        "delivered_at": d.delivered_at,
        "created_at": d.created_at,
    }


@router.get("/events")
async def list_supported_webhook_events(
    context: TenantContext = Depends(require_any_permission("webhook:view", "webhook:manage", "tenant:manage")),
):
    """Lists supported outbound webhook event types."""
    return {"events": SUPPORTED_WEBHOOK_EVENTS}


@router.get("/endpoints")
async def list_webhook_endpoints(
    context: TenantContext = Depends(require_any_permission("webhook:view", "webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(TenantWebhookEndpoint)
            .where(TenantWebhookEndpoint.tenant_id == context.tenant_id)
            .order_by(TenantWebhookEndpoint.created_at.desc())
        )
    ).scalars().all()
    return [_serialize_endpoint(ep) for ep in rows]


@router.post("/endpoints", status_code=status.HTTP_201_CREATED)
async def create_webhook_endpoint(
    data: CreateWebhookEndpointRequest,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Registers a new tenant webhook endpoint and returns its HMAC signing secret ONCE."""
    try:
        ep, raw_secret = await OutboundWebhookService.create_endpoint(
            db=db,
            tenant_id=context.tenant_id,
            name=data.name,
            url=data.url,
            subscribed_events=data.subscribed_events,
            description=data.description,
            created_by=context.user_id,
        )
        res = _serialize_endpoint(ep)
        res["signing_secret"] = raw_secret
        return res
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.patch("/endpoints/{endpoint_id}")
async def update_webhook_endpoint(
    endpoint_id: str,
    data: UpdateWebhookEndpointRequest,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    ep = (
        await db.execute(
            select(TenantWebhookEndpoint).where(
                TenantWebhookEndpoint.id == endpoint_id,
                TenantWebhookEndpoint.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not ep:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found.")

    if data.url is not None:
        try:
            ep.url = OutboundWebhookService.validate_webhook_url(data.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if data.name is not None:
        ep.name = data.name.strip()
    if data.description is not None:
        ep.description = data.description.strip() or None
    if data.subscribed_events is not None:
        ep.subscribed_events = [e.strip() for e in data.subscribed_events if e and e.strip()] or ["*"]
    if data.is_active is not None:
        ep.is_active = data.is_active

    await AuditService.log_event(
        db=db,
        action="OUTBOUND_WEBHOOK_ENDPOINT_UPDATED",
        resource_type="tenant_webhook_endpoint",
        resource_id=ep.id,
        tenant_id=context.tenant_id,
        actor_id=context.user_id,
        details={"is_active": ep.is_active, "url": ep.url},
    )
    await db.commit()
    await db.refresh(ep)
    return _serialize_endpoint(ep)


@router.post("/endpoints/{endpoint_id}/rotate-secret")
async def rotate_webhook_signing_secret(
    endpoint_id: str,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Rotates HMAC signing secret for an endpoint and returns the new secret once."""
    try:
        ep, raw_secret = await OutboundWebhookService.rotate_secret(
            db=db,
            tenant_id=context.tenant_id,
            endpoint_id=endpoint_id,
            actor_id=context.user_id,
        )
        res = _serialize_endpoint(ep)
        res["signing_secret"] = raw_secret
        return res
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.delete("/endpoints/{endpoint_id}")
async def delete_webhook_endpoint(
    endpoint_id: str,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    ep = (
        await db.execute(
            select(TenantWebhookEndpoint).where(
                TenantWebhookEndpoint.id == endpoint_id,
                TenantWebhookEndpoint.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not ep:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found.")
    await db.delete(ep)
    await db.commit()
    return {"status": "deleted", "id": endpoint_id}


@router.post("/endpoints/{endpoint_id}/test")
async def send_test_webhook(
    endpoint_id: str,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Dispatches a signed `webhook.test` payload synchronously to verify endpoint connectivity."""
    ep = (
        await db.execute(
            select(TenantWebhookEndpoint).where(
                TenantWebhookEndpoint.id == endpoint_id,
                TenantWebhookEndpoint.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not ep:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found.")

    event_id = f"test:{ep.id}:{uuid.uuid4().hex[:10]}"
    deliveries = await OutboundWebhookService.emit_event(
        db=db,
        tenant_id=context.tenant_id,
        event_type="webhook.test",
        event_id=event_id,
        data={"message": "Rodstar PayOps webhook connectivity test"},
        commit=True,
    )
    # Also handle when endpoint does not explicitly list webhook.test
    if not deliveries:
        deliveries = await OutboundWebhookService.emit_event(
            db=db,
            tenant_id=context.tenant_id,
            event_type=ep.subscribed_events[0] if ep.subscribed_events else "payment.succeeded",
            event_id=event_id,
            data={"test": True, "message": "Rodstar PayOps webhook connectivity test"},
            commit=True,
        )

    target = next((d for d in deliveries if d.endpoint_id == ep.id), deliveries[0] if deliveries else None)
    if not target:
        raise HTTPException(status_code=400, detail="Endpoint must be active to send a test event.")

    delivered = await OutboundWebhookService.deliver_single(
        db=db,
        delivery_id=target.id,
        commit=True,
    )
    return _serialize_delivery(delivered)


@router.get("/deliveries")
async def list_webhook_deliveries(
    endpoint_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    context: TenantContext = Depends(require_any_permission("webhook:view", "webhook:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(OutboundWebhookDelivery).where(
        OutboundWebhookDelivery.tenant_id == context.tenant_id
    )
    if endpoint_id:
        stmt = stmt.where(OutboundWebhookDelivery.endpoint_id == endpoint_id)
    if status_filter and status_filter.upper() != "ALL":
        stmt = stmt.where(OutboundWebhookDelivery.status == status_filter.upper())
    stmt = stmt.order_by(OutboundWebhookDelivery.created_at.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [_serialize_delivery(d) for d in rows]


@router.post("/deliveries/{delivery_id}/replay")
async def replay_webhook_delivery(
    delivery_id: str,
    context: TenantContext = Depends(require_any_permission("webhook:manage", "tenant:manage", "automation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Manually replays an outbound webhook delivery."""
    try:
        updated = await OutboundWebhookService.replay_delivery(
            db=db,
            tenant_id=context.tenant_id,
            delivery_id=delivery_id,
            actor_id=context.user_id,
        )
        return _serialize_delivery(updated)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

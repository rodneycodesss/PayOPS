"""
Phase 7 Outbound Tenant Webhook Service:
- Per-tenant webhook endpoint management with encrypted HMAC-SHA256 signing secrets
- SSFR-safe URL validation & canonical payload signing (`X-PayOps-Signature: t=...,v1=...`)
- Durable delivery via native PostgreSQL job queue (`webhooks.deliver` / `webhooks.retry_sweep`)
- Exponential backoff retries, dead-letter handling + admin alert notifications, and manual replay
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.notifications import Notification
from app.models.tenants import Tenant
from app.models.webhooks_outbound import OutboundWebhookDelivery, TenantWebhookEndpoint
from app.services.audit_service import AuditService


SUPPORTED_WEBHOOK_EVENTS: List[str] = [
    "payment.succeeded",
    "collection.cleared",
    "invoice.issued",
    "reconciliation.matched",
    "etims.updated",
    "webhook.test",
]

_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
}


class OutboundWebhookService:
    """Delivers HMAC-signed tenant webhooks reliably via the native job queue."""

    @staticmethod
    def generate_signing_secret() -> Tuple[str, str]:
        raw = f"whsec_{secrets.token_hex(24)}"
        hint = f"whsec_...{raw[-4:]}"
        return raw, hint

    @staticmethod
    def validate_webhook_url(raw_url: str) -> str:
        url = (raw_url or "").strip()
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        is_dev_or_test = settings.APP_ENV in ("development", "test")

        if scheme not in (("https", "http") if is_dev_or_test else ("https",)):
            raise ValueError(
                "Webhook URL must use HTTPS in production."
                if not is_dev_or_test
                else "Webhook URL must start with https:// or http://"
            )
        if not parsed.netloc or not parsed.hostname:
            raise ValueError("Invalid webhook URL host.")

        host = parsed.hostname.lower().strip()
        if host in _BLOCKED_METADATA_HOSTS:
            raise ValueError("Metadata service webhook targets are blocked.")

        if not is_dev_or_test:
            if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
                raise ValueError("Localhost and internal domains are blocked in production.")
            try:
                ip = ipaddress.ip_address(host)
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    raise ValueError("Private or loopback IP targets are not permitted.")
            except ValueError as exc:
                if "not permitted" in str(exc):
                    raise
                # Hostname (not an IP literal) -> allowed
        return url

    @staticmethod
    def compute_signature_header(secret: str, payload_text: str, timestamp: Optional[int] = None) -> str:
        ts = int(timestamp if timestamp is not None else datetime.now(timezone.utc).timestamp())
        signed_payload = f"{ts}.{payload_text}".encode("utf-8")
        digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={digest}"

    @staticmethod
    def verify_signature(secret: str, signature_header: str, payload_text: str) -> bool:
        try:
            parts = dict(item.split("=", 1) for item in signature_header.split(",") if "=" in item)
            ts_str = parts.get("t")
            v1_sig = parts.get("v1")
            if not ts_str or not v1_sig:
                return False
            signed_payload = f"{int(ts_str)}.{payload_text}".encode("utf-8")
            expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, v1_sig)
        except Exception:
            return False

    @classmethod
    async def create_endpoint(
        cls,
        db: AsyncSession,
        tenant_id: str,
        name: str,
        url: str,
        subscribed_events: Optional[List[str]] = None,
        description: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> Tuple[TenantWebhookEndpoint, str]:
        valid_url = cls.validate_webhook_url(url)
        events = [e.strip() for e in (subscribed_events or ["*"]) if e and e.strip()]
        if not events:
            events = ["*"]

        raw_secret, hint = cls.generate_signing_secret()
        ep = TenantWebhookEndpoint(
            tenant_id=tenant_id,
            name=name.strip(),
            url=valid_url,
            description=description.strip() if description else None,
            subscribed_events=events,
            signing_secret_encrypted=encrypt_secret(raw_secret),
            secret_hint=hint,
            is_active=True,
            created_by=created_by,
        )
        db.add(ep)
        await db.flush()

        await AuditService.log_event(
            db=db,
            action="OUTBOUND_WEBHOOK_ENDPOINT_CREATED",
            resource_type="tenant_webhook_endpoint",
            resource_id=ep.id,
            tenant_id=tenant_id,
            actor_id=created_by,
            details={"name": ep.name, "url": ep.url, "events": ep.subscribed_events},
        )
        await db.commit()
        await db.refresh(ep)
        return ep, raw_secret

    @classmethod
    async def rotate_secret(
        cls,
        db: AsyncSession,
        tenant_id: str,
        endpoint_id: str,
        actor_id: Optional[str] = None,
    ) -> Tuple[TenantWebhookEndpoint, str]:
        ep = (
            await db.execute(
                select(TenantWebhookEndpoint).where(
                    TenantWebhookEndpoint.id == endpoint_id,
                    TenantWebhookEndpoint.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not ep:
            raise LookupError("Webhook endpoint not found.")

        raw_secret, hint = cls.generate_signing_secret()
        ep.signing_secret_encrypted = encrypt_secret(raw_secret)
        ep.secret_hint = hint
        await AuditService.log_event(
            db=db,
            action="OUTBOUND_WEBHOOK_SECRET_ROTATED",
            resource_type="tenant_webhook_endpoint",
            resource_id=ep.id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            details={"url": ep.url, "secret_hint": hint},
        )
        await db.commit()
        await db.refresh(ep)
        return ep, raw_secret

    @classmethod
    async def emit_event(
        cls,
        db: AsyncSession,
        tenant_id: str,
        event_type: str,
        event_id: str,
        data: Dict[str, Any],
        commit: bool = False,
    ) -> List[OutboundWebhookDelivery]:
        """
        Idempotently creates OutboundWebhookDelivery rows for every matching active
        endpoint subscribed to `event_type` and enqueues durable `webhooks.deliver` jobs.
        """
        if not tenant_id or tenant_id == "default_tenant":
            return []

        endpoints = list(
            (
                await db.execute(
                    select(TenantWebhookEndpoint).where(
                        TenantWebhookEndpoint.tenant_id == tenant_id,
                        TenantWebhookEndpoint.is_active == True,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not endpoints:
            return []

        matching: List[TenantWebhookEndpoint] = []
        for ep in endpoints:
            subs = ep.subscribed_events or []
            if "*" in subs or event_type in subs:
                matching.append(ep)
        if not matching:
            return []

        envelope = {
            "event_id": event_id,
            "event_type": event_type,
            "tenant_id": tenant_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        payload_text = json.dumps(envelope, sort_keys=True, separators=(",", ":"), default=str)

        from app.automation.queue_service import JobQueueService

        deliveries: List[OutboundWebhookDelivery] = []
        for ep in matching:
            existing = (
                await db.execute(
                    select(OutboundWebhookDelivery).where(
                        OutboundWebhookDelivery.endpoint_id == ep.id,
                        OutboundWebhookDelivery.event_id == event_id,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                deliveries.append(existing)
                continue

            secret = decrypt_secret(ep.signing_secret_encrypted)
            sig_header = cls.compute_signature_header(secret, payload_text)
            delivery = OutboundWebhookDelivery(
                tenant_id=tenant_id,
                endpoint_id=ep.id,
                event_type=event_type,
                event_id=event_id,
                payload_json=envelope,
                payload_text=payload_text,
                signature_header=sig_header,
                status="PENDING",
                attempts=0,
                max_attempts=settings.OUTBOUND_WEBHOOK_MAX_ATTEMPTS,
                next_retry_at=datetime.now(timezone.utc),
            )
            db.add(delivery)
            await db.flush()

            await JobQueueService.enqueue_job(
                db=db,
                job_type="webhooks.deliver",
                payload={"delivery_id": delivery.id},
                tenant_id=tenant_id,
                idempotency_key=f"webhook_deliver:{delivery.id}",
                max_attempts=1,
                commit=False,
            )
            deliveries.append(delivery)

        if commit:
            await db.commit()
        return deliveries

    @classmethod
    async def deliver_single(
        cls,
        db: AsyncSession,
        delivery_id: str,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        as_of: Optional[datetime] = None,
        schedule_retry_job: bool = True,
        commit: bool = True,
    ) -> OutboundWebhookDelivery:
        delivery = (
            await db.execute(
                select(OutboundWebhookDelivery).where(OutboundWebhookDelivery.id == delivery_id)
            )
        ).scalar_one_or_none()
        if not delivery:
            raise LookupError(f"Outbound webhook delivery {delivery_id} not found.")

        if delivery.status == "DELIVERED":
            return delivery

        ep = (
            await db.execute(
                select(TenantWebhookEndpoint).where(TenantWebhookEndpoint.id == delivery.endpoint_id)
            )
        ).scalar_one_or_none()
        if not ep:
            delivery.status = "DEAD"
            delivery.last_error = "Target webhook endpoint no longer exists."
            if commit:
                await db.commit()
            return delivery

        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        logger = get_structured_logger()

        try:
            cls.validate_webhook_url(ep.url)
        except ValueError as exc:
            delivery.attempts += 1
            delivery.status = "DEAD"
            delivery.last_error = str(exc)
            if commit:
                await db.commit()
            return delivery

        # Refresh timestamped signature header right before dispatch so replay uses fresh timestamp
        secret = decrypt_secret(ep.signing_secret_encrypted)
        sig_header = cls.compute_signature_header(
            secret,
            delivery.payload_text,
            timestamp=int(now_utc.timestamp()),
        )
        delivery.signature_header = sig_header
        delivery.attempts += 1

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Rodstar-PayOps-Webhooks/1.0",
            "X-PayOps-Event": delivery.event_type,
            "X-PayOps-Delivery": delivery.id,
            "X-PayOps-Event-Id": delivery.event_id,
            "X-PayOps-Signature": sig_header,
        }

        status_code: Optional[int] = None
        resp_excerpt: Optional[str] = None
        error_msg: Optional[str] = None
        succeeded = False

        try:
            async with httpx.AsyncClient(
                timeout=settings.OUTBOUND_WEBHOOK_TIMEOUT_SECONDS,
                transport=transport,
                follow_redirects=False,
            ) as client:
                resp = await client.post(
                    ep.url,
                    content=delivery.payload_text.encode("utf-8"),
                    headers=headers,
                )
            status_code = resp.status_code
            resp_excerpt = (resp.text or "")[:500]
            if 200 <= resp.status_code < 300:
                succeeded = True
            else:
                error_msg = f"HTTP {resp.status_code}: {resp_excerpt[:200]}"
        except httpx.HTTPError as exc:
            error_msg = f"HTTP transport error: {exc}"
        except Exception as exc:
            error_msg = f"Unexpected delivery error: {exc}"

        delivery.response_status_code = status_code
        delivery.response_body_excerpt = resp_excerpt

        if succeeded:
            delivery.status = "DELIVERED"
            delivery.delivered_at = now_utc
            delivery.next_retry_at = None
            delivery.last_error = None
            ep.failure_count = 0
            ep.last_delivered_at = now_utc
            log_structured(
                logger,
                logging.INFO,
                "outbound_webhook_delivered",
                delivery_id=delivery.id,
                endpoint_id=ep.id,
                event_type=delivery.event_type,
                status_code=status_code,
            )
        else:
            delivery.last_error = (error_msg or "Delivery failed")[:1000]
            ep.failure_count += 1
            if delivery.attempts >= delivery.max_attempts:
                delivery.status = "DEAD"
                delivery.next_retry_at = None
                tenant = (
                    await db.execute(select(Tenant).where(Tenant.id == delivery.tenant_id))
                ).scalar_one_or_none()
                recipient = tenant.email if tenant and tenant.email else "ops@tenant"
                db.add(
                    Notification(
                        tenant_id=delivery.tenant_id,
                        channel="EMAIL",
                        recipient=recipient,
                        subject=f"Webhook Delivery Failed Permanently: {delivery.event_type}",
                        message_body=(
                            f"Outbound webhook {delivery.event_type} to {ep.url} entered DEAD status "
                            f"after {delivery.attempts} attempts. Last error: {delivery.last_error}"
                        ),
                        event_type="WEBHOOK_DELIVERY_DEAD",
                        resource_type="outbound_webhook_delivery",
                        resource_id=delivery.id,
                        status="PENDING",
                    )
                )
                await AuditService.log_event(
                    db=db,
                    action="OUTBOUND_WEBHOOK_DEAD",
                    resource_type="outbound_webhook_delivery",
                    resource_id=delivery.id,
                    tenant_id=delivery.tenant_id,
                    actor_email="system_webhook_worker",
                    details={"endpoint_id": ep.id, "url": ep.url, "error": delivery.last_error},
                )
            else:
                backoff_secs = 60 * (2 ** min(max(delivery.attempts - 1, 0), 6))
                delivery.status = "RETRYING"
                delivery.next_retry_at = now_utc + timedelta(seconds=backoff_secs)
                if schedule_retry_job:
                    from app.automation.queue_service import JobQueueService

                    await JobQueueService.enqueue_job(
                        db=db,
                        job_type="webhooks.deliver",
                        payload={"delivery_id": delivery.id},
                        tenant_id=delivery.tenant_id,
                        idempotency_key=f"webhook_deliver:{delivery.id}:attempt:{delivery.attempts + 1}",
                        run_at=delivery.next_retry_at,
                        max_attempts=1,
                        commit=False,
                    )

            log_structured(
                logger,
                logging.WARNING,
                "outbound_webhook_retry_or_dead",
                delivery_id=delivery.id,
                endpoint_id=ep.id,
                status=delivery.status,
                attempts=delivery.attempts,
                error=delivery.last_error,
            )

        if commit:
            await db.commit()
            await db.refresh(delivery)
        return delivery

    @classmethod
    async def sweep_due_deliveries(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        limit: int = 50,
        commit: bool = True,
    ) -> Dict[str, Any]:
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        stmt = (
            select(OutboundWebhookDelivery)
            .where(OutboundWebhookDelivery.status.in_(["PENDING", "RETRYING"]))
            .order_by(OutboundWebhookDelivery.created_at.asc())
            .limit(limit)
        )
        if tenant_id:
            stmt = stmt.where(OutboundWebhookDelivery.tenant_id == tenant_id)

        candidates = list((await db.execute(stmt)).scalars().all())
        due = [
            d
            for d in candidates
            if d.next_retry_at is None or ensure_utc(d.next_retry_at) <= now_utc
        ]

        summary = {"checked": len(due), "delivered": 0, "retrying": 0, "dead": 0}
        for d in due:
            updated = await cls.deliver_single(
                db=db,
                delivery_id=d.id,
                transport=transport,
                as_of=now_utc,
                schedule_retry_job=False,
                commit=False,
            )
            if updated.status == "DELIVERED":
                summary["delivered"] += 1
            elif updated.status == "DEAD":
                summary["dead"] += 1
            else:
                summary["retrying"] += 1

        if commit:
            await db.commit()
        return summary

    @classmethod
    async def replay_delivery(
        cls,
        db: AsyncSession,
        tenant_id: str,
        delivery_id: str,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        actor_id: Optional[str] = None,
    ) -> OutboundWebhookDelivery:
        delivery = (
            await db.execute(
                select(OutboundWebhookDelivery).where(
                    OutboundWebhookDelivery.id == delivery_id,
                    OutboundWebhookDelivery.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not delivery:
            raise LookupError("Outbound webhook delivery not found.")

        if delivery.attempts >= delivery.max_attempts:
            delivery.max_attempts = delivery.attempts + 3
        delivery.status = "PENDING"
        delivery.next_retry_at = datetime.now(timezone.utc)
        delivery.last_error = None
        await db.flush()

        updated = await cls.deliver_single(
            db=db,
            delivery_id=delivery.id,
            transport=transport,
            schedule_retry_job=True,
            commit=False,
        )
        await AuditService.log_event(
            db=db,
            action="OUTBOUND_WEBHOOK_REPLAYED",
            resource_type="outbound_webhook_delivery",
            resource_id=delivery.id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            details={"event_type": delivery.event_type, "result_status": updated.status},
        )
        await db.commit()
        await db.refresh(updated)
        return updated

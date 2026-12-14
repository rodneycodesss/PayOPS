import hashlib
import hmac
import logging
from typing import Any, Dict, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.automation.registry import get_structured_logger, log_structured
from app.models.webhook import WebhookEvent


SENSITIVE_HEADER_KEYS = {
    "authorization",
    "x-api-key",
    "cookie",
    "set-cookie",
    "x-cron-secret",
    "x-cron-signature",
}

SIGNATURE_HEADER_CANDIDATES = (
    "x-tuma-signature",
    "x-webhook-signature",
    "x-signature-sha256",
    "x-hub-signature-256",
)


class WebhookIngestService:
    """
    Shared raw-first webhook capture, authenticity validation, header sanitization,
    and automatic reconciliation job enqueueing.
    """

    @staticmethod
    def sanitize_headers(headers: Optional[Dict[str, Any]]) -> Dict[str, str]:
        if not headers:
            return {}
        clean: Dict[str, str] = {}
        for key, val in headers.items():
            lower = str(key).lower()
            clean[str(key)] = "[REDACTED]" if lower in SENSITIVE_HEADER_KEYS else str(val)
        return clean

    @staticmethod
    def verify_hmac_signature(
        raw_body: bytes,
        headers: Optional[Dict[str, Any]],
        secret: Optional[str],
        require_signature: bool = False,
        default_status: str = "TOKEN_VERIFIED",
    ) -> Tuple[bool, str]:
        """
        Verifies HMAC-SHA256 webhook signature if provided or strictly required.
        Returns (is_valid, authenticity_status).
        """
        normalized_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
        sig_value = ""
        for cand in SIGNATURE_HEADER_CANDIDATES:
            if normalized_headers.get(cand):
                sig_value = normalized_headers[cand]
                break

        clean_secret = (secret or "").strip()

        if not sig_value:
            if require_signature:
                return False, "SIGNATURE_MISSING"
            return True, default_status

        if not clean_secret:
            if require_signature:
                return False, "SIGNATURE_UNCONFIGURED"
            return True, default_status

        clean_sig = sig_value[7:].strip() if sig_value.lower().startswith("sha256=") else sig_value
        expected = hmac.new(
            clean_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()

        if hmac.compare_digest(clean_sig.lower(), expected.lower()):
            return True, "HMAC_VERIFIED"
        return False, "SIGNATURE_INVALID"

    @classmethod
    async def persist_raw_webhook_first(
        cls,
        db: AsyncSession,
        provider: str,
        event_type: str,
        raw_body_str: str,
        headers: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        tenant_id: Optional[str] = None,
        commit: bool = True,
    ) -> WebhookEvent:
        """
        Persists inbound raw webhook body and sanitized headers BEFORE any validation
        or financial processing runs, ensuring zero loss on downstream failure.
        """
        event = WebhookEvent(
            tenant_id=tenant_id,
            provider=provider,
            event_type=event_type,
            headers=cls.sanitize_headers(headers),
            payload=payload,
            raw_payload=raw_body_str,
            processed=False,
        )
        db.add(event)
        if commit:
            await db.commit()
            await db.refresh(event)
        else:
            await db.flush()
        return event

    @classmethod
    async def enqueue_reconciliation_for_payment(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment_id: str,
        source: str,
        commit: bool = False,
    ) -> None:
        """
        Idempotently queues automatic reconciliation and payment confirmation
        notification jobs when a payment settles SUCCEEDED.
        """
        try:
            await JobQueueService.enqueue_job(
                db=db,
                job_type="reconciliation.run",
                payload={"date_window_days": 3, "run_type": "AUTOMATIC"},
                tenant_id=tenant_id,
                idempotency_key=f"recon:payment:{payment_id}",
                priority=50,
                commit=False,
            )
            await JobQueueService.enqueue_job(
                db=db,
                job_type="notifications.payment_confirmation",
                payload={"payment_id": payment_id},
                tenant_id=tenant_id,
                idempotency_key=f"notify:pay_confirm:{payment_id}",
                priority=60,
                commit=commit,
            )
        except Exception as exc:
            log_structured(
                get_structured_logger(),
                logging.WARNING,
                "webhook_reconciliation_enqueue_failed",
                tenant_id=tenant_id,
                payment_id=payment_id,
                source=source,
                error=str(exc),
            )

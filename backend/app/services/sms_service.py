"""
Outbound SMS channel service enforcing paid-plan gating (email-only on free trial),
monthly per-plan SMS quotas (Starter 500, Business 1,000, Growth 2,500, Scale 5,000),
and idempotent delivery logging.
"""

from datetime import datetime, timezone
import logging
from typing import Awaitable, Callable, Optional, Tuple
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.models.notifications import Notification
from app.models.subscriptions import SmsUsageMonthly
from app.services.audit_service import AuditService
from app.services.reconciliation_matcher import normalize_kenya_phone
from app.services.trial_service import TrialService


SmsTransportFn = Callable[[str, str], Awaitable[Tuple[bool, Optional[str], Optional[str]]]]


class SmsService:
    """Delivers transactional SMS notifications via configured HTTP provider within plan quotas."""

    @classmethod
    async def _send_via_configured_provider(
        cls, recipient_e164: str, message_body: str
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        provider = (settings.SMS_PROVIDER or "disabled").strip().lower()
        if settings.APP_ENV == "test" and provider == "disabled":
            return True, f"sms_test_{int(datetime.now(timezone.utc).timestamp())}", None

        if provider == "disabled":
            return False, None, "SMS provider is disabled (set SMS_PROVIDER and API credentials)"

        api_key = (settings.SMS_API_KEY or "").strip()
        if not api_key:
            return False, None, f"Missing SMS_API_KEY for provider '{provider}'"

        if provider == "africastalking":
            url = (
                settings.SMS_API_URL
                or "https://api.africastalking.com/version1/messaging"
            ).strip()
            username = (settings.SMS_USERNAME or "sandbox").strip()
            form_data = {
                "username": username,
                "to": f"+{recipient_e164}",
                "message": message_body,
            }
            if settings.SMS_SENDER_ID:
                form_data["from"] = settings.SMS_SENDER_ID.strip()
            headers = {
                "apiKey": api_key,
                "Accept": "application/json",
            }
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(url, data=form_data, headers=headers)
                    if resp.status_code in (200, 201):
                        data = resp.json()
                        recs = data.get("SMSMessageData", {}).get("Recipients", [])
                        msg_id = recs[0].get("messageId") if recs else None
                        return True, msg_id or "at_sent", None
                    return False, None, f"Africa's Talking HTTP {resp.status_code}: {resp.text[:200]}"
            except Exception as exc:
                return False, None, str(exc)

        if provider == "generic_http":
            url = (settings.SMS_API_URL or "").strip()
            if not url:
                return False, None, "Missing SMS_API_URL for generic_http provider"
            payload = {
                "to": f"+{recipient_e164}",
                "message": message_body,
                "sender_id": settings.SMS_SENDER_ID,
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if 200 <= resp.status_code < 300:
                        msg_id = None
                        try:
                            msg_id = resp.json().get("message_id")
                        except Exception:
                            pass
                        return True, msg_id or "http_sent", None
                    return False, None, f"SMS HTTP {resp.status_code}: {resp.text[:200]}"
            except Exception as exc:
                return False, None, str(exc)

        return False, None, f"Unsupported SMS_PROVIDER '{provider}'"

    @classmethod
    async def get_or_create_monthly_usage(
        cls,
        db: AsyncSession,
        tenant_id: str,
        quota_limit: int,
        period_ym: Optional[str] = None,
    ) -> SmsUsageMonthly:
        ym = period_ym or datetime.now(timezone.utc).strftime("%Y-%m")
        usage = (
            await db.execute(
                select(SmsUsageMonthly).where(
                    SmsUsageMonthly.tenant_id == tenant_id,
                    SmsUsageMonthly.period_ym == ym,
                )
            )
        ).scalar_one_or_none()
        if not usage:
            usage = SmsUsageMonthly(
                tenant_id=tenant_id,
                period_ym=ym,
                sms_sent_count=0,
                quota_limit=quota_limit,
            )
            db.add(usage)
            await db.flush()
        else:
            usage.quota_limit = quota_limit
        return usage

    @classmethod
    async def send_sms_notification(
        cls,
        db: AsyncSession,
        tenant_id: str,
        recipient_phone: str,
        message_body: str,
        event_type: str,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        transport_fn: Optional[SmsTransportFn] = None,
        commit: bool = False,
    ) -> Notification:
        """
        Enforces free-trial SMS block (email only) and per-plan monthly SMS quotas
        before dispatching outbound SMS and persisting Notification + SmsUsageMonthly.
        """
        logger = get_structured_logger()
        if idempotency_key:
            existing = (
                await db.execute(
                    select(Notification).where(
                        Notification.tenant_id == tenant_id,
                        Notification.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                return existing

        sub = await TrialService.ensure_subscription(db, tenant_id, commit=False)
        quota_limit = TrialService.get_effective_sms_quota(sub)

        if quota_limit <= 0:
            notif = Notification(
                tenant_id=tenant_id,
                channel="SMS",
                recipient=recipient_phone,
                subject=event_type,
                message_body=message_body,
                event_type=event_type,
                resource_type=resource_type,
                resource_id=resource_id,
                idempotency_key=idempotency_key,
                status="SKIPPED_TRIAL",
                error_details="SMS notifications are only enabled on active paid plans (free trial uses email only).",
            )
            db.add(notif)
            await db.commit() if commit else await db.flush()
            return notif

        usage = await cls.get_or_create_monthly_usage(db, tenant_id, quota_limit)
        if usage.sms_sent_count >= quota_limit:
            notif = Notification(
                tenant_id=tenant_id,
                channel="SMS",
                recipient=recipient_phone,
                subject=event_type,
                message_body=message_body,
                event_type=event_type,
                resource_type=resource_type,
                resource_id=resource_id,
                idempotency_key=idempotency_key,
                status="SKIPPED_QUOTA",
                error_details=(
                    f"Monthly SMS quota exhausted ({usage.sms_sent_count}/{quota_limit} "
                    f"for plan {sub.plan_code})."
                ),
            )
            db.add(notif)
            await AuditService.log_event(
                db=db,
                action="SMS_QUOTA_EXCEEDED",
                resource_type="sms_usage",
                resource_id=usage.id,
                tenant_id=tenant_id,
                actor_email="system",
                details={
                    "plan_code": sub.plan_code,
                    "period_ym": usage.period_ym,
                    "sent_count": usage.sms_sent_count,
                    "quota_limit": quota_limit,
                },
            )
            await db.commit() if commit else await db.flush()
            return notif

        normalized_phone = normalize_kenya_phone(recipient_phone)
        if not normalized_phone:
            notif = Notification(
                tenant_id=tenant_id,
                channel="SMS",
                recipient=recipient_phone,
                subject=event_type,
                message_body=message_body,
                event_type=event_type,
                resource_type=resource_type,
                resource_id=resource_id,
                idempotency_key=idempotency_key,
                status="FAILED",
                error_details="Invalid or masked recipient phone number; cannot dispatch SMS.",
            )
            db.add(notif)
            await db.commit() if commit else await db.flush()
            return notif

        ok, msg_id, err_detail = (
            await transport_fn(normalized_phone, message_body)
            if transport_fn
            else await cls._send_via_configured_provider(normalized_phone, message_body)
        )

        now_utc = datetime.now(timezone.utc)
        notif = Notification(
            tenant_id=tenant_id,
            channel="SMS",
            recipient=normalized_phone,
            subject=event_type,
            message_body=message_body,
            event_type=event_type,
            resource_type=resource_type,
            resource_id=resource_id,
            idempotency_key=idempotency_key,
            provider_message_id=msg_id,
            status="SENT" if ok else "FAILED",
            error_details=err_detail,
            sent_at=now_utc if ok else None,
        )
        db.add(notif)

        if ok:
            usage.sms_sent_count += 1
            usage.last_sent_at = now_utc

        log_structured(
            logger,
            logging.INFO if ok else logging.WARNING,
            "sms_notification_processed",
            tenant_id=tenant_id,
            event_type=event_type,
            status=notif.status,
            sms_sent_count=usage.sms_sent_count,
            quota_limit=quota_limit,
        )
        await db.commit() if commit else await db.flush()
        return notif

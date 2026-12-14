"""
Free trial lifecycle, 14-day / KSh 80,000 enforcement, warning notifications,
auto-restriction, and per-plan SMS quota lookup.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.core.plans import get_next_upgrade_plan, get_plan_definition
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.subscriptions import SmsUsageMonthly, TenantSubscription
from app.models.tenants import Tenant
from app.models.tuma import Collection
from app.services.audit_service import AuditService
from app.services.email_service import EmailService


class TrialService:
    """
    Governs the 14-day / KSh 80,000 free trial lifecycle and paid-plan allowances:
    - Issues warning emails at >= 80% processed volume (KSh 64,000) or <= 3 days left
    - Auto-restricts collections when cap or expiry is reached
    - Resolves effective monthly SMS quotas by plan tier (Starter 500, Business 1,000, Growth 2,500, Scale 5,000)
    """

    DEFAULT_TRIAL_DAYS = 14
    DEFAULT_TRIAL_CAP_KES = Decimal("80000.00")
    WARNING_VOLUME_RATIO = Decimal("0.80")
    WARNING_DAYS_REMAINING = 3

    @classmethod
    async def ensure_subscription(
        cls,
        db: AsyncSession,
        tenant_id: str,
        commit: bool = False,
    ) -> TenantSubscription:
        sub = (
            await db.execute(
                select(TenantSubscription).where(TenantSubscription.tenant_id == tenant_id)
            )
        ).scalar_one_or_none()
        if sub:
            return sub

        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        now_utc = datetime.now(timezone.utc)
        started = ensure_utc(tenant.created_at) if tenant and tenant.created_at else now_utc
        sub = TenantSubscription(
            tenant_id=tenant_id,
            plan_code="FREE_TRIAL",
            status="TRIALING",
            trial_started_at=started,
            trial_ends_at=started + timedelta(days=cls.DEFAULT_TRIAL_DAYS),
            trial_collection_cap_kes=cls.DEFAULT_TRIAL_CAP_KES,
        )
        db.add(sub)
        if commit:
            await db.commit()
            await db.refresh(sub)
        else:
            await db.flush()
        return sub

    @staticmethod
    def month_bounds_utc(
        period_ym: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[str, datetime, datetime]:
        ref = ensure_utc(now_utc) or datetime.now(timezone.utc)
        if period_ym:
            parts = period_ym.strip().split("-")
            year, month = int(parts[0]), int(parts[1])
        else:
            year, month = ref.year, ref.month
        start = datetime(year, month, 1, tzinfo=timezone.utc)
        end = (
            datetime(year + 1, 1, 1, tzinfo=timezone.utc)
            if month == 12
            else datetime(year, month + 1, 1, tzinfo=timezone.utc)
        )
        return f"{year:04d}-{month:02d}", start, end

    @staticmethod
    def get_effective_sms_quota(sub: TenantSubscription) -> int:
        """Free trial / non-active subscriptions get 0 SMS (email only)."""
        plan = get_plan_definition(sub.plan_code)
        if not plan.is_paid or sub.status not in ("ACTIVE", "PAST_DUE"):
            return 0
        if sub.sms_quota_override is not None:
            return max(0, int(sub.sms_quota_override))
        return plan.monthly_sms_quota

    @classmethod
    async def get_processed_volume(
        cls,
        db: AsyncSession,
        tenant_id: str,
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
    ) -> Decimal:
        """
        Calculates settled collections volume (all-time or within [start_dt, end_dt))
        without double-counting Tuma collections synced into Payment rows.
        """
        coll_conds = [
            Collection.tenant_id == tenant_id,
            Collection.status.in_(["CLEARED", "MATCHED", "PARTIALLY_MATCHED"]),
        ]
        pay_conds = [
            Payment.tenant_id == tenant_id,
            Payment.status == "SUCCEEDED",
            Payment.provider != "TUMA",
        ]
        if start_dt is not None:
            coll_conds.append(Collection.created_at >= ensure_utc(start_dt))
            pay_conds.append(Payment.payment_date >= ensure_utc(start_dt))
        if end_dt is not None:
            coll_conds.append(Collection.created_at < ensure_utc(end_dt))
            pay_conds.append(Payment.payment_date < ensure_utc(end_dt))

        tuma_coll_sum = Decimal(
            str(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(Collection.amount), Decimal("0.00"))).where(*coll_conds)
                    )
                ).scalar_one()
            )
        )
        non_tuma_pay_sum = Decimal(
            str(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(Payment.amount), Decimal("0.00"))).where(*pay_conds)
                    )
                ).scalar_one()
            )
        )
        return tuma_coll_sum + non_tuma_pay_sum

    @classmethod
    async def get_trial_processed_volume(cls, db: AsyncSession, tenant_id: str) -> Decimal:
        """All-time settled volume across collections & non-Tuma payments for free-trial gating."""
        return await cls.get_processed_volume(db, tenant_id)

    @classmethod
    async def _send_trial_email_once(
        cls,
        db: AsyncSession,
        tenant: Tenant,
        event_type: str,
        idempotency_key: str,
        subject: str,
        badge: str,
        title: str,
        description: str,
        body_html: str,
        text_body: str,
        sub_id: str,
    ) -> bool:
        existing = (
            await db.execute(
                select(Notification).where(
                    Notification.tenant_id == tenant.id,
                    Notification.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing:
            return False

        sent = await EmailService.send_transactional_email(
            to_email=tenant.email,
            subject=subject,
            badge=badge,
            title=title,
            description=description,
            body_html=body_html,
            text_body=text_body,
        )
        db.add(
            Notification(
                tenant_id=tenant.id,
                channel="EMAIL",
                recipient=tenant.email,
                subject=subject,
                message_body=text_body,
                event_type=event_type,
                resource_type="subscription",
                resource_id=sub_id,
                idempotency_key=idempotency_key,
                status="SENT" if sent else "FAILED",
                error_details=None if sent else "SMTP delivery error",
                sent_at=datetime.now(timezone.utc) if sent else None,
            )
        )
        return sent

    @classmethod
    async def _restrict_trial(
        cls,
        db: AsyncSession,
        sub: TenantSubscription,
        tenant: Optional[Tenant],
        reason: str,
        processed: Decimal,
    ) -> None:
        now_utc = datetime.now(timezone.utc)
        sub.status = "RESTRICTED"
        sub.trial_restricted_at = now_utc
        sub.restriction_reason = reason

        if tenant:
            cap = sub.trial_collection_cap_kes
            summary = (
                f"Your free trial reached KSh {processed:,.2f} of the KSh {cap:,.2f} limit."
                if reason == "TRIAL_CAP_REACHED"
                else f"Your {cls.DEFAULT_TRIAL_DAYS}-day free trial expired on {ensure_utc(sub.trial_ends_at).date().isoformat()}."
            )
            await cls._send_trial_email_once(
                db=db,
                tenant=tenant,
                event_type="TRIAL_RESTRICTED",
                idempotency_key=f"trial:restricted:{sub.id}",
                subject="Rodstar PayOps - Trial Collections Restricted (Upgrade Required)",
                badge="Trial Limit Reached",
                title="Collections paused pending plan activation",
                description=f"{summary} Upgrade to Starter (KSh 1,499/mo) or higher to resume live collections.",
                body_html=f"<p style='font-size:14px;color:#0f172a;'>Processed volume: <strong>KSh {processed:,.2f}</strong></p>",
                text_body=f"{summary} Processed: KSh {processed:,.2f}. Upgrade your plan to resume collections.",
                sub_id=sub.id,
            )

        await AuditService.log_event(
            db=db,
            action="TRIAL_AUTO_RESTRICTED",
            resource_type="subscription",
            resource_id=sub.id,
            tenant_id=sub.tenant_id,
            actor_email="system",
            details={"reason": reason, "processed_kes": str(processed), "cap_kes": str(sub.trial_collection_cap_kes)},
        )

    @staticmethod
    def format_collection_block_message(
        reason: Optional[str],
        collected: Decimal,
        cap: Decimal,
        plan_code: Optional[str] = None,
    ) -> str:
        if reason == "TRIAL_EXPIRED":
            return "Your 14-day free trial has expired. Please activate a subscription plan to continue collecting."
        if reason == "SUBSCRIPTION_PAYMENT_FAILED":
            return (
                "Your subscription is temporarily restricted due to an overdue billing invoice. "
                "Please settle your subscription invoice in Settings -> Billing to resume collections."
            )
        if reason == "PLAN_VOLUME_LIMIT_REACHED":
            plan = get_plan_definition(plan_code)
            nxt = get_next_upgrade_plan(plan.code)
            nxt_note = (
                f" Upgrade to {nxt.display_name} (KSh {nxt.monthly_price_kes:,.0f}/mo) in Settings -> Billing to raise your monthly limit."
                if nxt
                else " Upgrade your plan in Settings -> Billing."
            )
            return (
                f"Monthly volume limit of KSh {cap:,.2f} on {plan.display_name} reached "
                f"(processed this month: KSh {collected:,.2f}).{nxt_note}"
            )
        if reason in ("TRIAL_RESTRICTED", "SUBSCRIPTION_CANCELLED"):
            return "Collections are currently restricted for your subscription. Please review your plan in Settings -> Billing."
        return (
            f"Trial collection cap of KSh {cap:,.2f} reached (total collected: KSh {collected:,.2f}). "
            "Please upgrade to a production subscription to continue collecting."
        )

    @classmethod
    async def check_collection_allowed(
        cls,
        db: AsyncSession,
        tenant_id: str,
        new_amount: Decimal,
    ) -> Tuple[bool, Decimal, Decimal, Optional[str]]:
        """
        Enforces server-side 14-day / KSh 80,000 free trial limits, subscription status
        (including dunning restrictions), and paid-plan monthly volume limits (e.g. Starter 100K).
        """
        sub = await cls.ensure_subscription(db, tenant_id, commit=False)
        plan = get_plan_definition(sub.plan_code)
        now_utc = datetime.now(timezone.utc)
        ym, m_start, m_end = cls.month_bounds_utc(now_utc=now_utc)

        if sub.status == "RESTRICTED":
            if plan.is_paid:
                used = await cls.get_processed_volume(db, tenant_id, start_dt=m_start, end_dt=m_end)
                cap_val = plan.monthly_volume_limit_kes or Decimal("0.00")
            else:
                used = await cls.get_trial_processed_volume(db, tenant_id)
                cap_val = sub.trial_collection_cap_kes
            return False, used, cap_val, sub.restriction_reason or "TRIAL_RESTRICTED"

        if sub.status == "CANCELLED":
            return False, Decimal("0.00"), Decimal("0.00"), "SUBSCRIPTION_CANCELLED"

        if not plan.is_paid or sub.status == "TRIALING":
            processed = await cls.get_trial_processed_volume(db, tenant_id)
            cap = sub.trial_collection_cap_kes
            ends_at = ensure_utc(sub.trial_ends_at)
            tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
            if now_utc >= ends_at:
                await cls._restrict_trial(db, sub, tenant, "TRIAL_EXPIRED", processed)
                await db.commit()
                return False, processed, cap, "TRIAL_EXPIRED"

            if processed >= cap:
                await cls._restrict_trial(db, sub, tenant, "TRIAL_CAP_REACHED", processed)
                await db.commit()
                return False, processed, cap, "TRIAL_CAP_REACHED"

            if processed + new_amount > cap:
                return False, processed, cap, "TRIAL_CAP_WOULD_EXCEED"
            return True, processed, cap, None

        # Active / Past-Due paid plan monthly volume metering
        monthly_used = await cls.get_processed_volume(db, tenant_id, start_dt=m_start, end_dt=m_end)
        monthly_limit = plan.monthly_volume_limit_kes
        if monthly_limit is not None and (monthly_used >= monthly_limit or (monthly_used + new_amount) > monthly_limit):
            from app.services.billing_service import BillingService

            next_plan = get_next_upgrade_plan(plan.code)
            await BillingService.ensure_upgrade_prompt(
                db=db,
                tenant_id=tenant_id,
                trigger_reason="MONTHLY_VOLUME_EXCEEDED",
                current_plan_code=plan.code,
                recommended_plan_code=next_plan.code if next_plan else plan.code,
                message=(
                    f"Monthly volume limit of KSh {monthly_limit:,.2f} on {plan.display_name} exceeded "
                    f"(used: KSh {monthly_used:,.2f}, attempted: KSh {new_amount:,.2f})."
                ),
                period_ym=ym,
                metadata={
                    "monthly_used_kes": str(monthly_used),
                    "monthly_limit_kes": str(monthly_limit),
                    "attempted_amount_kes": str(new_amount),
                },
                send_email=True,
                commit=False,
            )
            await db.commit()
            return False, monthly_used, monthly_limit, "PLAN_VOLUME_LIMIT_REACHED"

        return True, monthly_used, (monthly_limit or Decimal("0.00")), None

    @classmethod
    async def evaluate_trial_lifecycle(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Scans trial workspaces, dispatches 80% volume and 3-day expiry warning emails,
        and auto-restricts accounts that hit KSh 80,000 processed or 14-day expiry.
        """
        logger = get_structured_logger()
        if tenant_id:
            await cls.ensure_subscription(db, tenant_id, commit=False)
            subs = list(
                (
                    await db.execute(
                        select(TenantSubscription).where(TenantSubscription.tenant_id == tenant_id)
                    )
                ).scalars().all()
            )
        else:
            # Ensure every active tenant has a subscription record
            all_tenants = list((await db.execute(select(Tenant).where(Tenant.is_active == True))).scalars().all())
            for t in all_tenants:
                await cls.ensure_subscription(db, t.id, commit=False)
            await db.flush()
            subs = list(
                (
                    await db.execute(
                        select(TenantSubscription).where(
                            TenantSubscription.plan_code == "FREE_TRIAL",
                            TenantSubscription.status == "TRIALING",
                        )
                    )
                ).scalars().all()
            )

        now_utc = datetime.now(timezone.utc)
        summary = {"evaluated": 0, "warnings_sent": 0, "restricted": 0}

        for sub in subs:
            if sub.plan_code != "FREE_TRIAL" or sub.status != "TRIALING":
                continue
            summary["evaluated"] += 1
            tenant = (
                await db.execute(select(Tenant).where(Tenant.id == sub.tenant_id))
            ).scalar_one_or_none()
            if not tenant:
                continue

            processed = await cls.get_trial_processed_volume(db, sub.tenant_id)
            cap = sub.trial_collection_cap_kes
            ends_at = ensure_utc(sub.trial_ends_at)

            # 1. Restrict immediately on cap or expiry
            if processed >= cap or now_utc >= ends_at:
                reason = "TRIAL_CAP_REACHED" if processed >= cap else "TRIAL_EXPIRED"
                await cls._restrict_trial(db, sub, tenant, reason, processed)
                summary["restricted"] += 1
                continue

            # 2. 80% volume warning email (KSh 64,000)
            warn_threshold = (cap * cls.WARNING_VOLUME_RATIO).quantize(Decimal("0.01"))
            if processed >= warn_threshold and not sub.trial_warning_80pct_sent_at:
                pct = int((processed / cap) * Decimal("100"))
                sent = await cls._send_trial_email_once(
                    db=db,
                    tenant=tenant,
                    event_type="TRIAL_WARNING",
                    idempotency_key=f"trial:warn_80pct:{sub.id}",
                    subject=f"Rodstar PayOps - {pct}% of Free Trial Volume Used",
                    badge="Trial Usage Warning",
                    title="You are approaching your KSh 80,000 trial limit",
                    description=(
                        f"Your workspace has processed KSh {processed:,.2f} of your KSh {cap:,.2f} free trial cap. "
                        "Upgrade to Starter (KSh 1,499/mo) or Business to avoid collection interruption."
                    ),
                    body_html=f"<p style='font-size:14px;color:#0f172a;'>Processed: <strong>KSh {processed:,.2f} / KSh {cap:,.2f}</strong> ({pct}%)</p>",
                    text_body=f"Free trial usage warning: KSh {processed:,.2f} / KSh {cap:,.2f} ({pct}%). Upgrade to prevent restriction.",
                    sub_id=sub.id,
                )
                sub.trial_warning_80pct_sent_at = now_utc
                if sent:
                    summary["warnings_sent"] += 1
                await AuditService.log_event(
                    db=db,
                    action="TRIAL_WARNING_SENT",
                    resource_type="subscription",
                    resource_id=sub.id,
                    tenant_id=sub.tenant_id,
                    actor_email="system",
                    details={"warning_type": "VOLUME_80PCT", "processed_kes": str(processed)},
                )

            # 3. 3-day expiry warning email
            days_left = max(0, (ends_at.date() - now_utc.date()).days)
            if days_left <= cls.WARNING_DAYS_REMAINING and not sub.trial_warning_expiry_sent_at:
                sent = await cls._send_trial_email_once(
                    db=db,
                    tenant=tenant,
                    event_type="TRIAL_WARNING",
                    idempotency_key=f"trial:warn_expiry:{sub.id}",
                    subject=f"Rodstar PayOps - Free Trial Ends in {days_left} Day(s)",
                    badge="Trial Expiry Notice",
                    title=f"Your free trial ends in {days_left} day(s)",
                    description=(
                        f"Your 14-day free trial expires on {ends_at.date().isoformat()}. "
                        "Activate a paid plan to unlock monthly SMS confirmations and uninterrupted M-Pesa collections."
                    ),
                    body_html=f"<p style='font-size:14px;color:#0f172a;'>Trial expiry date: <strong>{ends_at.date().isoformat()}</strong></p>",
                    text_body=f"Your 14-day free trial expires on {ends_at.date().isoformat()}. Upgrade to keep collecting.",
                    sub_id=sub.id,
                )
                sub.trial_warning_expiry_sent_at = now_utc
                if sent:
                    summary["warnings_sent"] += 1
                await AuditService.log_event(
                    db=db,
                    action="TRIAL_WARNING_SENT",
                    resource_type="subscription",
                    resource_id=sub.id,
                    tenant_id=sub.tenant_id,
                    actor_email="system",
                    details={"warning_type": "EXPIRY_3_DAYS", "days_left": days_left},
                )

        if commit:
            await db.commit()
        log_structured(logger, logging.INFO, "trial_lifecycle_evaluated", tenant_id=tenant_id, **summary)
        return summary

    @classmethod
    async def get_subscription_summary(cls, db: AsyncSession, tenant_id: str) -> Dict[str, Any]:
        sub = await cls.ensure_subscription(db, tenant_id, commit=True)
        plan = get_plan_definition(sub.plan_code)
        processed = await cls.get_trial_processed_volume(db, tenant_id)
        now_utc = datetime.now(timezone.utc)
        ends_at = ensure_utc(sub.trial_ends_at)
        days_remaining = max(0, (ends_at.date() - now_utc.date()).days) if not plan.is_paid else 0

        period_ym, m_start, m_end = cls.month_bounds_utc(now_utc=now_utc)
        monthly_volume_used = await cls.get_processed_volume(db, tenant_id, start_dt=m_start, end_dt=m_end)
        sms_usage = (
            await db.execute(
                select(SmsUsageMonthly).where(
                    SmsUsageMonthly.tenant_id == tenant_id,
                    SmsUsageMonthly.period_ym == period_ym,
                )
            )
        ).scalar_one_or_none()
        quota = cls.get_effective_sms_quota(sub)

        return {
            "tenant_id": tenant_id,
            "plan_code": sub.plan_code,
            "plan_name": plan.display_name,
            "status": sub.status,
            "is_paid": plan.is_paid,
            "monthly_price_kes": str(plan.monthly_price_kes),
            "monthly_volume_used_kes": str(monthly_volume_used),
            "monthly_volume_limit_kes": (
                str(plan.monthly_volume_limit_kes) if plan.monthly_volume_limit_kes is not None else None
            ),
            "trial_ends_at": sub.trial_ends_at.isoformat(),
            "trial_days_remaining": days_remaining,
            "trial_processed_kes": str(processed),
            "trial_cap_kes": str(sub.trial_collection_cap_kes),
            "restriction_reason": sub.restriction_reason,
            "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "sms_period_ym": period_ym,
            "sms_used_this_month": sms_usage.sms_sent_count if sms_usage else 0,
            "sms_monthly_quota": quota,
        }

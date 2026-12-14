"""
Subscription billing, metered monthly volume & SMS usage tracking, upgrade prompts,
and multi-stage dunning escalation for Rodstar PayOps SaaS plans.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any, Dict, List, Optional, Tuple
import uuid
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.core.plans import (
    PLAN_ORDER,
    get_next_upgrade_plan,
    get_plan_definition,
    get_resolved_plan_catalog,
)
from app.core.security import mask_phone
from app.integrations.tuma.exceptions import TumaError
from app.integrations.tuma.gateway import TumaHttpGateway
from app.models.subscriptions import (
    BillingInvoice,
    SmsUsageMonthly,
    SubscriptionPaymentAttempt,
    TenantSubscription,
    UpgradePrompt,
)
from app.models.tenants import Tenant
from app.services.audit_service import AuditService
from app.services.notification_service import NotificationService
from app.services.sms_service import SmsService, SmsTransportFn
from app.services.trial_service import TrialService


class BillingService:
    """
    Manages paid plan subscriptions, metered collection volume tracking,
    automated upgrade prompts (80% & 100% thresholds), and 3-stage dunning workflows.
    """

    VOLUME_WARNING_RATIO = Decimal("0.80")
    DUNNING_STAGE2_DELAY_DAYS = 3
    DUNNING_STAGE3_DELAY_DAYS = 4

    @classmethod
    async def get_monthly_volume_usage(
        cls,
        db: AsyncSession,
        tenant_id: str,
        period_ym: Optional[str] = None,
        sub: Optional[TenantSubscription] = None,
    ) -> Dict[str, Any]:
        sub_rec = sub or await TrialService.ensure_subscription(db, tenant_id, commit=False)
        plan = get_plan_definition(sub_rec.plan_code)
        ym, m_start, m_end = TrialService.month_bounds_utc(period_ym=period_ym)

        monthly_used = await TrialService.get_processed_volume(
            db, tenant_id, start_dt=m_start, end_dt=m_end
        )
        if plan.is_paid:
            tracked_used = monthly_used
            limit_kes = plan.monthly_volume_limit_kes
        else:
            tracked_used = await TrialService.get_trial_processed_volume(db, tenant_id)
            limit_kes = sub_rec.trial_collection_cap_kes

        if limit_kes is not None and limit_kes > Decimal("0.00"):
            utilization_pct = round(float((tracked_used / limit_kes) * Decimal("100")), 2)
            limit_exceeded = tracked_used >= limit_kes
            near_limit = utilization_pct >= 80.0 and not limit_exceeded
        else:
            utilization_pct = 0.0
            limit_exceeded = False
            near_limit = False

        next_plan = get_next_upgrade_plan(plan.code)
        return {
            "period_ym": ym,
            "plan_code": plan.code,
            "plan_name": plan.display_name,
            "status": sub_rec.status,
            "is_paid": plan.is_paid,
            "monthly_price_kes": str(plan.monthly_price_kes),
            "monthly_volume_used_kes": str(monthly_used),
            "tracked_volume_used_kes": str(tracked_used),
            "monthly_volume_limit_kes": str(limit_kes) if limit_kes is not None else None,
            "utilization_pct": utilization_pct,
            "near_limit": near_limit,
            "limit_exceeded": limit_exceeded,
            "recommended_upgrade_plan": next_plan.code if next_plan else None,
            "recommended_upgrade_name": next_plan.display_name if next_plan else None,
            "recommended_upgrade_price_kes": str(next_plan.monthly_price_kes) if next_plan else None,
        }

    @classmethod
    async def ensure_upgrade_prompt(
        cls,
        db: AsyncSession,
        tenant_id: str,
        trigger_reason: str,
        current_plan_code: str,
        recommended_plan_code: str,
        message: str,
        period_ym: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        send_email: bool = True,
        commit: bool = False,
    ) -> Tuple[UpgradePrompt, bool]:
        ym = period_ym or datetime.now(timezone.utc).strftime("%Y-%m")
        existing = (
            await db.execute(
                select(UpgradePrompt).where(
                    UpgradePrompt.tenant_id == tenant_id,
                    UpgradePrompt.period_ym == ym,
                    UpgradePrompt.trigger_reason == trigger_reason,
                )
            )
        ).scalar_one_or_none()

        created_new = False
        now_utc = datetime.now(timezone.utc)
        if existing:
            if existing.current_plan_code != current_plan_code or (
                existing.status == "CONVERTED" and trigger_reason != "TRIAL_LIMIT"
            ):
                existing.current_plan_code = current_plan_code
                existing.recommended_plan_code = recommended_plan_code
                existing.status = "OPEN"
                existing.message = message
                existing.metadata_json = metadata or {}
                created_new = True
            else:
                if commit:
                    await db.commit()
                return existing, False
        else:
            existing = UpgradePrompt(
                tenant_id=tenant_id,
                current_plan_code=current_plan_code,
                recommended_plan_code=recommended_plan_code,
                trigger_reason=trigger_reason,
                period_ym=ym,
                status="OPEN",
                message=message,
                metadata_json=metadata or {},
                notified_at=now_utc if send_email else None,
            )
            db.add(existing)
            await db.flush()
            created_new = True

        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if send_email and tenant and tenant.email:
            next_plan = get_plan_definition(recommended_plan_code)
            curr_plan = get_plan_definition(current_plan_code)
            await NotificationService._send_email_idempotent(
                db=db,
                tenant_id=tenant_id,
                to_email=tenant.email,
                subject=f"Rodstar PayOps - Upgrade Recommended ({curr_plan.display_name} -> {next_plan.display_name})",
                badge="Plan Usage Alert",
                title=f"Ready to scale beyond {curr_plan.display_name}",
                description=message,
                body_html=(
                    f"<div style='background:#f8fafc;border-radius:12px;padding:16px;font-size:14px;color:#0f172a;'>"
                    f"<p style='margin:0 0 8px 0;'><strong>Current Plan:</strong> {curr_plan.display_name}</p>"
                    f"<p style='margin:0 0 8px 0;'><strong>Recommended Plan:</strong> {next_plan.display_name} "
                    f"(KSh {next_plan.monthly_price_kes:,.2f}/mo, {next_plan.monthly_sms_quota:,} SMS/mo)</p>"
                    f"<p style='margin:0;'>{message}</p>"
                    f"</div>"
                ),
                text_body=f"{message} Recommended upgrade: {next_plan.display_name} (KSh {next_plan.monthly_price_kes:,.2f}/mo).",
                event_type="UPGRADE_PROMPT",
                resource_type="upgrade_prompt",
                resource_id=existing.id,
                idempotency_key=f"billing:prompt:{tenant_id}:{ym}:{trigger_reason}:{current_plan_code}",
                metadata=metadata,
            )
            existing.notified_at = now_utc

        await AuditService.log_event(
            db=db,
            action="BILLING_UPGRADE_PROMPT_CREATED",
            resource_type="upgrade_prompt",
            resource_id=existing.id,
            tenant_id=tenant_id,
            actor_email="system",
            details={
                "trigger_reason": trigger_reason,
                "current_plan": current_plan_code,
                "recommended_plan": recommended_plan_code,
                "period_ym": ym,
            },
        )

        if commit:
            await db.commit()
            await db.refresh(existing)
        return existing, created_new

    @classmethod
    async def dismiss_upgrade_prompt(
        cls,
        db: AsyncSession,
        tenant_id: str,
        prompt_id: str,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> UpgradePrompt:
        prompt = (
            await db.execute(
                select(UpgradePrompt).where(
                    UpgradePrompt.tenant_id == tenant_id,
                    UpgradePrompt.id == prompt_id,
                )
            )
        ).scalar_one_or_none()
        if not prompt:
            raise LookupError("Upgrade prompt not found.")
        prompt.status = "DISMISSED"
        await AuditService.log_event(
            db=db,
            action="BILLING_UPGRADE_PROMPT_DISMISSED",
            resource_type="upgrade_prompt",
            resource_id=prompt.id,
            tenant_id=tenant_id,
            actor_id=actor_user_id,
            actor_email=actor_email or "user",
        )
        await db.commit()
        await db.refresh(prompt)
        return prompt

    @classmethod
    async def evaluate_usage_metering(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        period_ym: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Evaluates monthly collection volume & SMS quota thresholds across active tenants
        and triggers idempotent upgrade prompts + email notifications at >= 80% or >= 100%.
        """
        logger = get_structured_logger()
        if tenant_id:
            tenant_ids = [tenant_id]
        else:
            tenant_ids = list(
                (await db.execute(select(Tenant.id).where(Tenant.is_active == True))).scalars().all()
            )

        summary = {"evaluated": 0, "prompts_created": 0, "sms_prompts_created": 0}
        ym_target = period_ym or datetime.now(timezone.utc).strftime("%Y-%m")

        for tid in tenant_ids:
            sub = await TrialService.ensure_subscription(db, tid, commit=False)
            summary["evaluated"] += 1
            plan = get_plan_definition(sub.plan_code)
            next_plan = get_next_upgrade_plan(plan.code)
            if not next_plan:
                continue

            usage = await cls.get_monthly_volume_usage(db, tid, period_ym=ym_target, sub=sub)
            tracked_used = Decimal(usage["tracked_volume_used_kes"])

            if plan.is_paid and plan.monthly_volume_limit_kes is not None:
                limit = plan.monthly_volume_limit_kes
                warn_threshold = (limit * cls.VOLUME_WARNING_RATIO).quantize(Decimal("0.01"))
                if tracked_used >= limit:
                    _, created = await cls.ensure_upgrade_prompt(
                        db=db,
                        tenant_id=tid,
                        trigger_reason="MONTHLY_VOLUME_EXCEEDED",
                        current_plan_code=plan.code,
                        recommended_plan_code=next_plan.code,
                        message=(
                            f"Your {plan.display_name} monthly cap of KSh {limit:,.2f} has been reached "
                            f"(processed: KSh {tracked_used:,.2f}). Upgrade to {next_plan.display_name} to keep collecting."
                        ),
                        period_ym=ym_target,
                        metadata={"used_kes": str(tracked_used), "limit_kes": str(limit)},
                        send_email=True,
                        commit=False,
                    )
                    if created:
                        summary["prompts_created"] += 1
                elif tracked_used >= warn_threshold:
                    pct = int((tracked_used / limit) * Decimal("100"))
                    _, created = await cls.ensure_upgrade_prompt(
                        db=db,
                        tenant_id=tid,
                        trigger_reason="MONTHLY_VOLUME_80PCT",
                        current_plan_code=plan.code,
                        recommended_plan_code=next_plan.code,
                        message=(
                            f"You have processed KSh {tracked_used:,.2f} ({pct}%) of your "
                            f"{plan.display_name} KSh {limit:,.2f} monthly volume limit."
                        ),
                        period_ym=ym_target,
                        metadata={"used_kes": str(tracked_used), "limit_kes": str(limit), "pct": pct},
                        send_email=True,
                        commit=False,
                    )
                    if created:
                        summary["prompts_created"] += 1

            # Check SMS quota exhaustion prompt
            sms_quota = TrialService.get_effective_sms_quota(sub)
            if plan.is_paid and sms_quota > 0:
                sms_rec = (
                    await db.execute(
                        select(SmsUsageMonthly).where(
                            SmsUsageMonthly.tenant_id == tid,
                            SmsUsageMonthly.period_ym == ym_target,
                        )
                    )
                ).scalar_one_or_none()
                if sms_rec and sms_rec.sms_sent_count >= sms_quota:
                    _, created = await cls.ensure_upgrade_prompt(
                        db=db,
                        tenant_id=tid,
                        trigger_reason="SMS_QUOTA_EXCEEDED",
                        current_plan_code=plan.code,
                        recommended_plan_code=next_plan.code,
                        message=(
                            f"You used all {sms_quota:,} monthly SMS credits on {plan.display_name}. "
                            f"Upgrade to {next_plan.display_name} for {next_plan.monthly_sms_quota:,} SMS/month."
                        ),
                        period_ym=ym_target,
                        metadata={"sms_used": sms_rec.sms_sent_count, "sms_quota": sms_quota},
                        send_email=True,
                        commit=False,
                    )
                    if created:
                        summary["sms_prompts_created"] += 1

        if commit:
            await db.commit()
        log_structured(logger, logging.INFO, "billing_metering_evaluated", tenant_id=tenant_id, **summary)
        return summary

    @classmethod
    async def generate_due_monthly_invoices(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = False,
    ) -> Dict[str, Any]:
        """Generates idempotent renewal invoices within 3 days of paid cycle expiry."""
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        horizon = now_utc + timedelta(days=3)

        stmt = select(TenantSubscription).where(
            TenantSubscription.status.in_(["ACTIVE", "PAST_DUE"]),
            TenantSubscription.plan_code != "FREE_TRIAL",
        )
        if tenant_id:
            stmt = stmt.where(TenantSubscription.tenant_id == tenant_id)
        subs = list((await db.execute(stmt)).scalars().all())

        created_count = 0
        for sub in subs:
            plan = get_plan_definition(sub.plan_code)
            if not plan.is_paid:
                continue
            period_end = ensure_utc(sub.current_period_end)
            if period_end is not None and period_end > horizon:
                continue

            due_dt = period_end or now_utc
            ym = due_dt.strftime("%Y-%m")
            existing = (
                await db.execute(
                    select(BillingInvoice).where(
                        BillingInvoice.tenant_id == sub.tenant_id,
                        BillingInvoice.billing_period_ym == ym,
                        BillingInvoice.plan_code == plan.code,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                continue

            inv = BillingInvoice(
                tenant_id=sub.tenant_id,
                subscription_id=sub.id,
                invoice_number=f"SUB-{ym.replace('-', '')}-{uuid.uuid4().hex[:6].upper()}",
                plan_code=plan.code,
                billing_period_ym=ym,
                amount_kes=plan.monthly_price_kes,
                currency="KES",
                status="PENDING",
                due_at=due_dt,
            )
            db.add(inv)
            created_count += 1

        if commit:
            await db.commit()
        return {"invoices_generated": created_count}

    @classmethod
    async def initiate_plan_subscription(
        cls,
        db: AsyncSession,
        tenant_id: str,
        target_plan_code: str,
        billing_phone: Optional[str] = None,
        payment_channel: str = "MPESA_STK",
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Creates or updates a monthly billing invoice for a paid plan and records a payment attempt.
        If platform Tuma STK push credentials are configured and phone is provided, initiates STK push;
        otherwise creates a pending invoice awaiting M-Pesa receipt confirmation.
        """
        plan = get_plan_definition(target_plan_code)
        if not plan.is_paid:
            raise ValueError("Choose a paid subscription plan (STARTER, BUSINESS, GROWTH, or SCALE).")

        sub = await TrialService.ensure_subscription(db, tenant_id, commit=False)
        now_utc = datetime.now(timezone.utc)
        ym = now_utc.strftime("%Y-%m")

        invoice = (
            await db.execute(
                select(BillingInvoice).where(
                    BillingInvoice.tenant_id == tenant_id,
                    BillingInvoice.billing_period_ym == ym,
                    BillingInvoice.plan_code == plan.code,
                )
            )
        ).scalar_one_or_none()

        if invoice and invoice.status == "PAID" and sub.plan_code == plan.code and sub.status == "ACTIVE":
            return {
                "already_active": True,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "plan_code": plan.code,
                "status": "PAID",
                "amount_kes": str(invoice.amount_kes),
            }

        if not invoice:
            invoice = BillingInvoice(
                tenant_id=tenant_id,
                subscription_id=sub.id,
                invoice_number=f"SUB-{ym.replace('-', '')}-{uuid.uuid4().hex[:6].upper()}",
                plan_code=plan.code,
                billing_period_ym=ym,
                amount_kes=plan.monthly_price_kes,
                currency="KES",
                status="PENDING",
                due_at=now_utc,
            )
            db.add(invoice)
            await db.flush()
        else:
            invoice.amount_kes = plan.monthly_price_kes
            if invoice.status in ("FAILED", "CANCELLED"):
                invoice.status = "PENDING"
                invoice.last_dunning_error = None

        checkout_id = f"SUB_CO_{uuid.uuid4().hex[:10].upper()}"
        masked_phone_val = mask_phone(billing_phone) if billing_phone else None
        stk_dispatched = False
        stk_note = "Invoice created awaiting M-Pesa confirmation."

        if payment_channel.upper() == "MPESA_STK" and billing_phone and settings.TUMA_API_KEY and settings.TUMA_BUSINESS_EMAIL:
            try:
                gw = TumaHttpGateway()
                token = await gw.authenticate_parent()
                domain = settings.DOMAIN.rstrip("/")
                if not domain.startswith("http"):
                    domain = f"https://{domain}"
                resp = await gw.initiate_stk_push(
                    child_token=token,
                    amount=plan.monthly_price_kes,
                    phone=TumaHttpGateway.format_phone(billing_phone),
                    callback_url=f"{domain}/api/v1/billing/webhooks/stk",
                    description=f"PayOps {plan.display_name} Plan ({ym})",
                )
                checkout_id = resp.get("checkout_request_id") or checkout_id
                stk_dispatched = True
                stk_note = "STK push prompt sent to billing phone."
            except (TumaError, Exception) as exc:
                stk_note = f"Awaiting payment confirmation ({str(exc)[:120]})."

        invoice.checkout_request_id = checkout_id
        attempt = SubscriptionPaymentAttempt(
            tenant_id=tenant_id,
            billing_invoice_id=invoice.id,
            payment_channel=payment_channel.upper(),
            amount_kes=plan.monthly_price_kes,
            phone_masked=masked_phone_val,
            checkout_request_id=checkout_id,
            status="INITIATED",
            attempted_at=now_utc,
        )
        db.add(attempt)
        await db.flush()

        await AuditService.log_event(
            db=db,
            action="SUBSCRIPTION_INVOICE_CREATED",
            resource_type="billing_invoice",
            resource_id=invoice.id,
            tenant_id=tenant_id,
            actor_id=actor_user_id,
            actor_email=actor_email or "user",
            details={
                "target_plan": plan.code,
                "amount_kes": str(plan.monthly_price_kes),
                "invoice_number": invoice.invoice_number,
                "stk_dispatched": stk_dispatched,
            },
        )
        if commit:
            await db.commit()
            await db.refresh(invoice)
            await db.refresh(attempt)

        return {
            "already_active": False,
            "invoice_id": invoice.id,
            "attempt_id": attempt.id,
            "invoice_number": invoice.invoice_number,
            "plan_code": plan.code,
            "plan_name": plan.display_name,
            "amount_kes": str(invoice.amount_kes),
            "checkout_request_id": checkout_id,
            "stk_dispatched": stk_dispatched,
            "status": invoice.status,
            "message": stk_note,
        }

    @classmethod
    async def record_subscription_payment_result(
        cls,
        db: AsyncSession,
        tenant_id: str,
        billing_invoice_id: str,
        succeeded: bool,
        payment_reference: Optional[str] = None,
        failure_reason: Optional[str] = None,
        attempt_id: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Finalizes a subscription billing payment outcome:
        - succeeded=True: marks invoice PAID, activates target plan (+30d cycle), clears any
          trial/dunning restrictions, converts OPEN upgrade prompts, and sends receipt email.
        - succeeded=False: marks invoice FAILED and schedules Stage 1 dunning immediately.
        """
        invoice = (
            await db.execute(
                select(BillingInvoice).where(
                    BillingInvoice.tenant_id == tenant_id,
                    BillingInvoice.id == billing_invoice_id,
                )
            )
        ).scalar_one_or_none()
        if not invoice:
            raise LookupError("Billing invoice not found for tenant.")

        sub = await TrialService.ensure_subscription(db, tenant_id, commit=False)
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        now_utc = datetime.now(timezone.utc)

        attempt = None
        if attempt_id:
            attempt = (
                await db.execute(
                    select(SubscriptionPaymentAttempt).where(
                        SubscriptionPaymentAttempt.id == attempt_id,
                        SubscriptionPaymentAttempt.billing_invoice_id == invoice.id,
                    )
                )
            ).scalar_one_or_none()
        if not attempt:
            attempt = (
                await db.execute(
                    select(SubscriptionPaymentAttempt)
                    .where(SubscriptionPaymentAttempt.billing_invoice_id == invoice.id)
                    .order_by(SubscriptionPaymentAttempt.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
        if not attempt:
            attempt = SubscriptionPaymentAttempt(
                tenant_id=tenant_id,
                billing_invoice_id=invoice.id,
                payment_channel="MANUAL_REF",
                amount_kes=invoice.amount_kes,
                checkout_request_id=invoice.checkout_request_id,
                status="INITIATED",
                attempted_at=now_utc,
            )
            db.add(attempt)
            await db.flush()

        if succeeded:
            ref = (payment_reference or f"SUBPAY_{uuid.uuid4().hex[:8].upper()}").strip()
            attempt.status = "SUCCEEDED"
            attempt.provider_reference = ref
            attempt.completed_at = now_utc
            attempt.failure_reason = None

            invoice.status = "PAID"
            invoice.paid_at = now_utc
            invoice.payment_reference = ref
            invoice.dunning_stage = 0
            invoice.next_dunning_at = None
            invoice.last_dunning_error = None

            sub.plan_code = invoice.plan_code
            sub.status = "ACTIVE"
            sub.current_period_start = now_utc
            sub.current_period_end = now_utc + timedelta(days=30)
            sub.trial_restricted_at = None
            sub.restriction_reason = None

            open_prompts = list(
                (
                    await db.execute(
                        select(UpgradePrompt).where(
                            UpgradePrompt.tenant_id == tenant_id,
                            UpgradePrompt.status == "OPEN",
                        )
                    )
                ).scalars().all()
            )
            for pr in open_prompts:
                if pr.current_plan_code != invoice.plan_code or pr.trigger_reason == "TRIAL_LIMIT":
                    pr.status = "CONVERTED"

            plan = get_plan_definition(invoice.plan_code)
            if tenant and tenant.email:
                await NotificationService._send_email_idempotent(
                    db=db,
                    tenant_id=tenant_id,
                    to_email=tenant.email,
                    subject=f"Rodstar PayOps - {plan.display_name} Plan Activated ({invoice.invoice_number})",
                    badge="Subscription Active",
                    title=f"{plan.display_name} plan payment confirmed",
                    description=f"Payment {ref} for KSh {invoice.amount_kes:,.2f} cleared. Your billing cycle is active through {sub.current_period_end.date().isoformat()}.",
                    body_html=(
                        f"<p style='font-size:14px;color:#0f172a;'>"
                        f"Invoice <strong>{invoice.invoice_number}</strong> paid (Ref: {ref}). "
                        f"Monthly SMS quota: <strong>{plan.monthly_sms_quota:,}</strong>."
                        f"</p>"
                    ),
                    text_body=f"Subscription payment confirmed: {invoice.invoice_number} (Ref {ref}). {plan.display_name} plan is now active.",
                    event_type="SUBSCRIPTION_ACTIVATED",
                    resource_type="billing_invoice",
                    resource_id=invoice.id,
                    idempotency_key=f"billing:activated:{invoice.id}:{ref}",
                )

            await AuditService.log_event(
                db=db,
                action="SUBSCRIPTION_PAYMENT_SUCCEEDED",
                resource_type="billing_invoice",
                resource_id=invoice.id,
                tenant_id=tenant_id,
                actor_id=actor_user_id,
                actor_email=actor_email or "system",
                details={"plan_code": invoice.plan_code, "amount_kes": str(invoice.amount_kes), "reference": ref},
            )
        else:
            err = (failure_reason or "Subscription M-Pesa payment declined or timed out").strip()[:255]
            attempt.status = "FAILED"
            attempt.failure_reason = err
            attempt.completed_at = now_utc

            invoice.status = "FAILED"
            invoice.last_dunning_error = err
            if invoice.next_dunning_at is None:
                invoice.next_dunning_at = now_utc

            if sub.status == "ACTIVE":
                sub.status = "PAST_DUE"

            await AuditService.log_event(
                db=db,
                action="SUBSCRIPTION_PAYMENT_FAILED",
                resource_type="billing_invoice",
                resource_id=invoice.id,
                tenant_id=tenant_id,
                actor_id=actor_user_id,
                actor_email=actor_email or "system",
                details={"plan_code": invoice.plan_code, "reason": err},
            )

        if commit:
            await db.commit()
            await db.refresh(invoice)
            await db.refresh(sub)

        return {
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "invoice_status": invoice.status,
            "subscription_plan": sub.plan_code,
            "subscription_status": sub.status,
            "restriction_reason": sub.restriction_reason,
            "dunning_stage": invoice.dunning_stage,
        }

    @classmethod
    async def process_dunning(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        sms_transport_fn: Optional[SmsTransportFn] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Executes progressive 3-stage dunning for FAILED / PAST_DUE subscription invoices:
        - Stage 1 (initial failure): marks PAST_DUE, emails payment failed notice, sets +3d retry
        - Stage 2 (+3 days): sends urgent final warning email (+ optional SMS on paid plan), sets +4d grace
        - Stage 3 (+7 days total): suspends account (status='RESTRICTED', reason='SUBSCRIPTION_PAYMENT_FAILED')
        """
        logger = get_structured_logger()
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)

        stmt = select(BillingInvoice).where(
            BillingInvoice.status.in_(["FAILED", "PAST_DUE"]),
        )
        if tenant_id:
            stmt = stmt.where(BillingInvoice.tenant_id == tenant_id)
        invoices = list((await db.execute(stmt)).scalars().all())

        summary = {"checked": 0, "stage_1_sent": 0, "stage_2_sent": 0, "stage_3_restricted": 0}
        for inv in invoices:
            due_next = ensure_utc(inv.next_dunning_at)
            if due_next is not None and due_next > now_utc:
                continue

            sub = await TrialService.ensure_subscription(db, inv.tenant_id, commit=False)
            tenant = (await db.execute(select(Tenant).where(Tenant.id == inv.tenant_id))).scalar_one_or_none()
            summary["checked"] += 1

            if inv.dunning_stage == 0:
                inv.dunning_stage = 1
                inv.dunning_attempts += 1
                inv.status = "PAST_DUE"
                inv.next_dunning_at = now_utc + timedelta(days=cls.DUNNING_STAGE2_DELAY_DAYS)
                inv.last_notified_at = now_utc
                if sub.status == "ACTIVE":
                    sub.status = "PAST_DUE"

                if tenant and tenant.email:
                    await NotificationService._send_email_idempotent(
                        db=db,
                        tenant_id=inv.tenant_id,
                        to_email=tenant.email,
                        subject=f"Rodstar PayOps - Subscription Payment Failed ({inv.invoice_number})",
                        badge="Payment Past Due",
                        title="Action needed: Subscription renewal payment failed",
                        description=(
                            f"We could not collect KSh {inv.amount_kes:,.2f} for invoice {inv.invoice_number}. "
                            f"Update or retry payment within {cls.DUNNING_STAGE2_DELAY_DAYS + cls.DUNNING_STAGE3_DELAY_DAYS} days to avoid interruption."
                        ),
                        body_html=f"<p style='font-size:14px;color:#0f172a;'>Reason: {inv.last_dunning_error or 'Payment failed'}. Please retry in Settings -&gt; Billing.</p>",
                        text_body=f"Payment failed for {inv.invoice_number} (KSh {inv.amount_kes:,.2f}). Retry within 7 days to keep collections active.",
                        event_type="BILLING_DUNNING_STAGE_1",
                        resource_type="billing_invoice",
                        resource_id=inv.id,
                        idempotency_key=f"dunning:{inv.id}:stage1",
                    )
                await AuditService.log_event(
                    db=db,
                    action="SUBSCRIPTION_DUNNING_STAGE_1",
                    resource_type="billing_invoice",
                    resource_id=inv.id,
                    tenant_id=inv.tenant_id,
                    actor_email="system",
                    details={"invoice_number": inv.invoice_number, "attempts": inv.dunning_attempts},
                )
                summary["stage_1_sent"] += 1

            elif inv.dunning_stage == 1:
                inv.dunning_stage = 2
                inv.dunning_attempts += 1
                inv.status = "PAST_DUE"
                inv.next_dunning_at = now_utc + timedelta(days=cls.DUNNING_STAGE3_DELAY_DAYS)
                inv.last_notified_at = now_utc
                if sub.status in ("ACTIVE", "TRIALING"):
                    sub.status = "PAST_DUE"

                if tenant and tenant.email:
                    await NotificationService._send_email_idempotent(
                        db=db,
                        tenant_id=inv.tenant_id,
                        to_email=tenant.email,
                        subject=f"Rodstar PayOps - Final Warning: Past Due Invoice {inv.invoice_number}",
                        badge="Final Payment Warning",
                        title="Collections will pause in 4 days if unpaid",
                        description=(
                            f"Invoice {inv.invoice_number} (KSh {inv.amount_kes:,.2f}) remains unpaid. "
                            "Collections will be automatically restricted after the grace period ends."
                        ),
                        body_html=f"<p style='font-size:14px;color:#0f172a;'>Open Settings -&gt; Billing &amp; Usage to settle {inv.invoice_number} via M-Pesa.</p>",
                        text_body=f"Final warning: Invoice {inv.invoice_number} (KSh {inv.amount_kes:,.2f}) is overdue. Collections pause in 4 days.",
                        event_type="BILLING_DUNNING_STAGE_2",
                        resource_type="billing_invoice",
                        resource_id=inv.id,
                        idempotency_key=f"dunning:{inv.id}:stage2",
                    )
                    if tenant.phone:
                        await SmsService.send_sms_notification(
                            db=db,
                            tenant_id=inv.tenant_id,
                            recipient_phone=tenant.phone,
                            message_body=f"Rodstar PayOps: Invoice {inv.invoice_number} (KES {inv.amount_kes:,.2f}) is overdue. Settle in Settings -> Billing to avoid suspension.",
                            event_type="BILLING_DUNNING_STAGE_2",
                            resource_type="billing_invoice",
                            resource_id=inv.id,
                            idempotency_key=f"dunning:{inv.id}:stage2:sms",
                            transport_fn=sms_transport_fn,
                            commit=False,
                        )
                await AuditService.log_event(
                    db=db,
                    action="SUBSCRIPTION_DUNNING_STAGE_2",
                    resource_type="billing_invoice",
                    resource_id=inv.id,
                    tenant_id=inv.tenant_id,
                    actor_email="system",
                    details={"invoice_number": inv.invoice_number, "attempts": inv.dunning_attempts},
                )
                summary["stage_2_sent"] += 1

            elif inv.dunning_stage == 2:
                inv.dunning_stage = 3
                inv.dunning_attempts += 1
                inv.next_dunning_at = None
                inv.last_notified_at = now_utc

                sub.status = "RESTRICTED"
                sub.trial_restricted_at = now_utc
                sub.restriction_reason = "SUBSCRIPTION_PAYMENT_FAILED"

                if tenant and tenant.email:
                    await NotificationService._send_email_idempotent(
                        db=db,
                        tenant_id=inv.tenant_id,
                        to_email=tenant.email,
                        subject=f"Rodstar PayOps - Collections Restricted Due to Unpaid Invoice ({inv.invoice_number})",
                        badge="Subscription Suspended",
                        title="Account collections paused until invoice is paid",
                        description=(
                            f"After multiple reminders, invoice {inv.invoice_number} (KSh {inv.amount_kes:,.2f}) remains unpaid. "
                            "Live STK collections are temporarily restricted."
                        ),
                        body_html=f"<p style='font-size:14px;color:#0f172a;'>Settle invoice <strong>{inv.invoice_number}</strong> in Settings -&gt; Billing to restore instant access.</p>",
                        text_body=f"Collections suspended due to unpaid invoice {inv.invoice_number}. Settle in Settings -> Billing to resume.",
                        event_type="BILLING_DUNNING_RESTRICTED",
                        resource_type="billing_invoice",
                        resource_id=inv.id,
                        idempotency_key=f"dunning:{inv.id}:stage3",
                    )
                await AuditService.log_event(
                    db=db,
                    action="SUBSCRIPTION_DUNNING_RESTRICTED",
                    resource_type="billing_invoice",
                    resource_id=inv.id,
                    tenant_id=inv.tenant_id,
                    actor_email="system",
                    details={"invoice_number": inv.invoice_number, "subscription_id": sub.id},
                )
                summary["stage_3_restricted"] += 1

        if commit:
            await db.commit()
        log_structured(logger, logging.INFO, "billing_dunning_processed", tenant_id=tenant_id, **summary)
        return summary

    @classmethod
    async def get_billing_overview(cls, db: AsyncSession, tenant_id: str) -> Dict[str, Any]:
        """Aggregates authoritative plans, volume & SMS metering, upgrade prompts, and invoices."""
        sub_summary = await TrialService.get_subscription_summary(db, tenant_id)
        usage = await cls.get_monthly_volume_usage(db, tenant_id, period_ym=sub_summary["sms_period_ym"])
        catalog = get_resolved_plan_catalog()

        prompts = list(
            (
                await db.execute(
                    select(UpgradePrompt)
                    .where(UpgradePrompt.tenant_id == tenant_id)
                    .order_by(UpgradePrompt.created_at.desc())
                    .limit(10)
                )
            ).scalars().all()
        )
        invoices = list(
            (
                await db.execute(
                    select(BillingInvoice)
                    .where(BillingInvoice.tenant_id == tenant_id)
                    .order_by(BillingInvoice.created_at.desc())
                    .limit(24)
                )
            ).scalars().all()
        )
        attempts = list(
            (
                await db.execute(
                    select(SubscriptionPaymentAttempt)
                    .where(SubscriptionPaymentAttempt.tenant_id == tenant_id)
                    .order_by(SubscriptionPaymentAttempt.created_at.desc())
                    .limit(20)
                )
            ).scalars().all()
        )

        return {
            "subscription": sub_summary,
            "metering": usage,
            "plans": [
                {
                    "code": catalog[code].code,
                    "display_name": catalog[code].display_name,
                    "monthly_price_kes": str(catalog[code].monthly_price_kes),
                    "monthly_sms_quota": catalog[code].monthly_sms_quota,
                    "monthly_volume_limit_kes": (
                        str(catalog[code].monthly_volume_limit_kes)
                        if catalog[code].monthly_volume_limit_kes is not None
                        else None
                    ),
                    "is_paid": catalog[code].is_paid,
                }
                for code in PLAN_ORDER
                if code in catalog
            ],
            "upgrade_prompts": [
                {
                    "id": p.id,
                    "current_plan_code": p.current_plan_code,
                    "recommended_plan_code": p.recommended_plan_code,
                    "trigger_reason": p.trigger_reason,
                    "period_ym": p.period_ym,
                    "status": p.status,
                    "message": p.message,
                    "metadata": p.metadata_json or {},
                    "created_at": p.created_at.isoformat(),
                }
                for p in prompts
            ],
            "invoices": [
                {
                    "id": inv.id,
                    "invoice_number": inv.invoice_number,
                    "plan_code": inv.plan_code,
                    "billing_period_ym": inv.billing_period_ym,
                    "amount_kes": str(inv.amount_kes),
                    "currency": inv.currency,
                    "status": inv.status,
                    "due_at": inv.due_at.isoformat(),
                    "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
                    "payment_reference": inv.payment_reference,
                    "checkout_request_id": inv.checkout_request_id,
                    "dunning_stage": inv.dunning_stage,
                    "dunning_attempts": inv.dunning_attempts,
                    "next_dunning_at": inv.next_dunning_at.isoformat() if inv.next_dunning_at else None,
                    "last_dunning_error": inv.last_dunning_error,
                    "created_at": inv.created_at.isoformat(),
                }
                for inv in invoices
            ],
            "payment_attempts": [
                {
                    "id": a.id,
                    "billing_invoice_id": a.billing_invoice_id,
                    "payment_channel": a.payment_channel,
                    "amount_kes": str(a.amount_kes),
                    "phone_masked": a.phone_masked,
                    "checkout_request_id": a.checkout_request_id,
                    "provider_reference": a.provider_reference,
                    "status": a.status,
                    "failure_reason": a.failure_reason,
                    "attempted_at": a.attempted_at.isoformat(),
                    "completed_at": a.completed_at.isoformat() if a.completed_at else None,
                }
                for a in attempts
            ],
        }

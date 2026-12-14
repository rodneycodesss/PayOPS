"""
Phase 5 tests: Payment confirmation notifications (Email always; SMS gated to paid plans
with monthly quotas Starter 500, Business 1000, Growth 2500, Scale 5000),
tenant-configurable payment reminders and overdue follow-ups, and 14-day / KSh 80,000
free trial lifecycle warning emails and auto-restriction.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.core.plans import get_plan_definition
from app.integrations.tuma.gateway import TumaTestRecordedGateway
from app.models.audit import AuditLog
from app.models.automation import AutomationRule, Job
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.subscriptions import SmsUsageMonthly, TenantSubscription
from app.models.tuma import Collection
from app.services.notification_service import NotificationService
from app.services.sms_service import SmsService
from app.services.trial_service import TrialService
from app.services.tuma_collection_service import TumaCollectionService
from app.services.tuma_onboarding_service import TumaOnboardingService


@pytest.mark.asyncio
async def test_plan_sms_quotas_and_payment_confirmation_email_vs_sms(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]

    # Verify authoritative plan catalog SMS quotas
    assert get_plan_definition("FREE_TRIAL").monthly_sms_quota == 0
    assert get_plan_definition("STARTER").monthly_sms_quota == 500
    assert get_plan_definition("BUSINESS").monthly_sms_quota == 1000
    assert get_plan_definition("GROWTH").monthly_sms_quota == 2500
    assert get_plan_definition("SCALE").monthly_sms_quota == 5000

    cust = Customer(
        tenant_id=tid,
        name="Machakos Agro Vet",
        email="finance@machakosagro.co.ke",
        phone="0712345678",
    )
    db_session.add(cust)
    await db_session.flush()

    p_trial = Payment(
        tenant_id=tid,
        customer_id=cust.id,
        provider="DARAJA",
        provider_reference="UAB9TRIAL01",
        account_reference="INV-TRIAL-01",
        status="SUCCEEDED",
        amount=Decimal("2200.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("2200.00"),
        sender_phone="0712345678",
    )
    db_session.add(p_trial)
    await db_session.commit()

    # 1. On FREE_TRIAL: Payment confirmation sends Email ONLY, skips SMS safely
    res_trial = await NotificationService.send_payment_confirmation(
        db=db_session,
        tenant_id=tid,
        payment_id=p_trial.id,
    )
    assert res_trial["email_status"] == "SENT"
    assert res_trial["email_recipient"] == "finance@machakosagro.co.ke"
    assert res_trial["sms_status"] == "SKIPPED_TRIAL"

    # Re-running same payment confirmation is idempotent (no duplicate notifications)
    await NotificationService.send_payment_confirmation(db=db_session, tenant_id=tid, payment_id=p_trial.id)
    email_rows = list(
        (
            await db_session.execute(
                select(Notification).where(
                    Notification.tenant_id == tid,
                    Notification.resource_id == p_trial.id,
                    Notification.channel == "EMAIL",
                )
            )
        ).scalars().all()
    )
    assert len(email_rows) == 1

    # 2. Upgrade tenant to active STARTER plan (500 monthly SMS quota) and run via native job queue
    sub = await TrialService.ensure_subscription(db_session, tid)
    sub.plan_code = "STARTER"
    sub.status = "ACTIVE"
    p_paid = Payment(
        tenant_id=tid,
        customer_id=cust.id,
        provider="TUMA",
        provider_reference="UAB9START01",
        account_reference="INV-START-01",
        status="SUCCEEDED",
        amount=Decimal("4500.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("4500.00"),
        sender_phone="254712345678",
    )
    db_session.add(p_paid)
    await db_session.commit()

    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="notifications.payment_confirmation",
        payload={"payment_id": p_paid.id},
        tenant_id=tid,
    )
    tick_out = await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid)
    assert tick_out["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.last_result["email_status"] == "SENT"
    assert job.last_result["sms_status"] == "SENT"

    ym = datetime.now(timezone.utc).strftime("%Y-%m")
    usage = (
        await db_session.execute(
            select(SmsUsageMonthly).where(
                SmsUsageMonthly.tenant_id == tid,
                SmsUsageMonthly.period_ym == ym,
            )
        )
    ).scalar_one()
    assert usage.sms_sent_count == 1
    assert usage.quota_limit == 500

    # 3. Exhaust STARTER 500 SMS quota -> next payment sends Email ALWAYS, skips SMS with SKIPPED_QUOTA + AuditLog
    usage.sms_sent_count = 500
    p_over_quota = Payment(
        tenant_id=tid,
        customer_id=cust.id,
        provider="DARAJA",
        provider_reference="UAB9QUOTA01",
        account_reference="INV-QUOTA-01",
        status="SUCCEEDED",
        amount=Decimal("1800.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("1800.00"),
        sender_phone="0712345678",
    )
    db_session.add(p_over_quota)
    await db_session.commit()

    res_quota = await NotificationService.send_payment_confirmation(
        db=db_session,
        tenant_id=tid,
        payment_id=p_over_quota.id,
    )
    assert res_quota["email_status"] == "SENT"
    assert res_quota["sms_status"] == "SKIPPED_QUOTA"

    quota_audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid,
                AuditLog.action == "SMS_QUOTA_EXCEEDED",
            )
        )
    ).scalar_one_or_none()
    assert quota_audit is not None

    # Check subscription summary API reflects Starter + 500/500 usage
    sub_res = await client.get("/api/v1/automations/subscription", headers=headers)
    assert sub_res.status_code == 200
    assert sub_res.json()["plan_code"] == "STARTER"
    assert sub_res.json()["sms_used_this_month"] == 500
    assert sub_res.json()["sms_monthly_quota"] == 500


@pytest.mark.asyncio
async def test_configurable_payment_reminders_overdue_followups_and_dedup(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    today = date.today()

    await JobQueueService.ensure_tenant_defaults(db_session, tid)
    # Activate Business plan (1,000 SMS quota) and customize reminder cadence
    sub = await TrialService.ensure_subscription(db_session, tid)
    sub.plan_code = "BUSINESS"
    sub.status = "ACTIVE"

    rule = (
        await db_session.execute(
            select(AutomationRule).where(
                AutomationRule.tenant_id == tid,
                AutomationRule.rule_key == "payment_reminders",
            )
        )
    ).scalar_one()
    rule.config_json = {
        "days_before_due": [5, 2],
        "overdue_cadence_days": [2, 10],
        "send_sms_on_paid_plan": True,
    }

    cust = Customer(
        tenant_id=tid,
        name="Thika Concrete Works",
        email="ap@thikaconcrete.co.ke",
        phone="254722444555",
    )
    db_session.add(cust)
    await db_session.flush()

    inv_pre = Invoice(
        tenant_id=tid,
        customer_id=cust.id,
        invoice_number="INV-REM-PRE2",
        issue_date=today - timedelta(days=12),
        due_date=today + timedelta(days=2),
        total_amount=Decimal("5000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("5000.00"),
        status="ISSUED_INTERNAL",
    )
    inv_overdue = Invoice(
        tenant_id=tid,
        customer_id=cust.id,
        invoice_number="INV-REM-OVR2",
        issue_date=today - timedelta(days=20),
        due_date=today - timedelta(days=2),
        total_amount=Decimal("8000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("8000.00"),
        status="ISSUED_INTERNAL",
    )
    inv_skip = Invoice(
        tenant_id=tid,
        customer_id=cust.id,
        invoice_number="INV-REM-SKIP",
        issue_date=today,
        due_date=today + timedelta(days=7),  # not in [5, 2]
        total_amount=Decimal("3000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("3000.00"),
        status="ISSUED_INTERNAL",
    )
    db_session.add_all([inv_pre, inv_overdue, inv_skip])
    await db_session.commit()

    # Dispatch reminders via native job queue passing as_of_date = today
    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="notifications.payment_reminders",
        payload={"as_of_date": today.isoformat()},
        tenant_id=tid,
    )
    tick_res = await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid)
    assert tick_res["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.last_result["invoices_marked_overdue"] == 1
    assert job.last_result["email_reminders_sent"] == 2
    assert job.last_result["sms_reminders_sent"] == 2

    await db_session.refresh(inv_overdue)
    assert inv_overdue.status == "OVERDUE"

    # Re-running on same date deduplicates cleanly (0 new emails, 0 new SMS)
    second = await NotificationService.process_payment_reminders(
        db=db_session,
        tenant_id=tid,
        as_of_date=today,
    )
    assert second["email_reminders_sent"] == 0
    assert second["sms_reminders_sent"] == 0

    # Check invoice delivery endpoint (WF10) & notification history endpoint
    wf10_res = await client.post(
        "/api/v1/automations/invoices/delivery",
        headers=headers,
        json={"invoice_id": inv_pre.id, "recipient_email": "ap@thikaconcrete.co.ke"},
    )
    assert wf10_res.status_code == 200
    assert wf10_res.json()["summary"]["delivery_status"] == "SENT"

    notif_res = await client.get("/api/v1/automations/notifications", headers=headers)
    assert notif_res.status_code == 200
    assert len(notif_res.json()) >= 5


@pytest.mark.asyncio
async def test_free_trial_14_day_and_80k_warnings_and_auto_restriction(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    tid_a = tenant_a["tenant"].id
    tid_b = tenant_b["tenant"].id
    gw = TumaTestRecordedGateway()

    # Onboard Tenant A to Tuma
    await TumaOnboardingService.submit_settlement_details(
        db=db_session,
        tenant_id=tid_a,
        bank_id="68",
        bank_name="Equity Bank Kenya",
        account_number="0110099112233",
        gateway=gw,
    )

    # Set Tenant A near 80% cap (KSh 65,000) and within 2 days of 14-day expiry
    sub_a = await TrialService.ensure_subscription(db_session, tid_a)
    sub_a.trial_ends_at = datetime.now(timezone.utc) + timedelta(days=2)
    db_session.add(
        Collection(
            tenant_id=tid_a,
            source_transaction_id="TRIAL-WARN-65K",
            channel="TUMA_STK",
            amount=Decimal("65000.00"),
            currency="KES",
            reference="INV-WARN-65K",
            status="CLEARED",
        )
    )
    await db_session.commit()

    # 1. Run trial.lifecycle_check job -> sends BOTH 80% volume + 3-day expiry warning emails, stays TRIALING
    job_warn, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="trial.lifecycle_check",
        payload={"check_warnings": True},
        tenant_id=tid_a,
    )
    await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid_a)
    await db_session.refresh(job_warn)
    assert job_warn.last_result["warnings_sent"] == 2
    assert job_warn.last_result["restricted"] == 0

    await db_session.refresh(sub_a)
    assert sub_a.status == "TRIALING"
    assert sub_a.trial_warning_80pct_sent_at is not None
    assert sub_a.trial_warning_expiry_sent_at is not None

    # Repeat evaluation must not send duplicate warning emails
    repeat = await TrialService.evaluate_trial_lifecycle(db_session, tenant_id=tid_a)
    assert repeat["warnings_sent"] == 0

    # 2. Push processed volume to KSh 80,000 -> auto-restricts + blocks STK push
    db_session.add(
        Collection(
            tenant_id=tid_a,
            source_transaction_id="TRIAL-CAP-15K",
            channel="TUMA_STK",
            amount=Decimal("15000.00"),
            currency="KES",
            reference="INV-CAP-15K",
            status="CLEARED",
        )
    )
    await db_session.commit()

    restrict_res = await client.post("/api/v1/automations/trial/evaluate", headers=tenant_a["headers"])
    assert restrict_res.status_code == 200
    assert restrict_res.json()["restricted"] == 1

    await db_session.refresh(sub_a)
    assert sub_a.status == "RESTRICTED"
    assert sub_a.restriction_reason == "TRIAL_CAP_REACHED"

    # Initiating collection now blocked server-side via both Tuma & /payments/stk-push
    with pytest.raises(ValueError):
        await TumaCollectionService.initiate_collection_request(
            db=db_session,
            tenant_id=tid_a,
            amount=Decimal("500.00"),
            phone="0712345678",
            reference="INV-BLOCKED-CAP",
            gateway=gw,
        )

    stk_api_res = await client.post(
        "/api/v1/payments/stk-push",
        headers=tenant_a["headers"],
        json={"phone_number": "254712345678", "amount": "500.00", "account_reference": "INV-BLK"},
    )
    assert stk_api_res.status_code == 400

    # 3. Tenant B: expired 14-day trial with low volume (< 80K) auto-restricts cleanly
    sub_b = await TrialService.ensure_subscription(db_session, tid_b)
    sub_b.trial_started_at = datetime.now(timezone.utc) - timedelta(days=15)
    sub_b.trial_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db_session.commit()

    eval_b = await TrialService.evaluate_trial_lifecycle(db_session, tenant_id=tid_b)
    assert eval_b["restricted"] == 1
    await db_session.refresh(sub_b)
    assert sub_b.status == "RESTRICTED"
    assert sub_b.restriction_reason == "TRIAL_EXPIRED"

    # 4. Upgrading Tenant B to active GROWTH plan lifts trial restriction
    sub_b.plan_code = "GROWTH"
    sub_b.status = "ACTIVE"
    await db_session.commit()
    allowed_after_upgrade, _, _, reason_after = await TrialService.check_collection_allowed(
        db_session, tid_b, Decimal("120000.00")
    )
    assert allowed_after_upgrade is True
    assert reason_after is None

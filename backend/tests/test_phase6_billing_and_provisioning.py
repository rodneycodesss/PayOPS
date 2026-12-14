"""
Phase 6 tests: Subscription billing, Starter KSh 1,499/mo (100K monthly volume) metering & enforcement,
automated upgrade prompts (80% & 100%), 3-stage dunning escalation & recovery, and durable
Tuma child-account auto-retry provisioning.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.core.plans import get_plan_definition
from app.core.security import decrypt_secret
from app.integrations.tuma.exceptions import TumaNetworkError
from app.integrations.tuma.gateway import TumaTestRecordedGateway
from app.models.audit import AuditLog
from app.models.automation import Job
from app.models.notifications import Notification
from app.models.subscriptions import (
    BillingInvoice,
    SubscriptionPaymentAttempt,
    TenantSubscription,
    UpgradePrompt,
)
from app.models.tuma import (
    Collection,
    IntegrationEvent,
    TumaChildAccount,
    TumaProvisioningJob,
)
from app.services.billing_service import BillingService
from app.services.trial_service import TrialService
from app.services.tuma_collection_service import TumaCollectionService
from app.services.tuma_onboarding_service import TumaOnboardingService


class _TransientFlakyTumaGateway(TumaTestRecordedGateway):
    """Fails child creation for the first N calls with TumaNetworkError before succeeding."""

    def __init__(self, fail_times: int = 1):
        super().__init__()
        self.fail_times = fail_times
        self.create_calls = 0

    async def create_child(
        self,
        name: str,
        email: str,
        mobile: str,
        bank_id: str,
        account_number: str,
        logo: str,
        description=None,
    ):
        self.create_calls += 1
        if self.create_calls <= self.fail_times:
            raise TumaNetworkError(f"Simulated upstream 503 outage #{self.create_calls}")
        return await super().create_child(
            name=name,
            email=email,
            mobile=mobile,
            bank_id=bank_id,
            account_number=account_number,
            logo=logo,
            description=description,
        )


@pytest.mark.asyncio
async def test_starter_plan_100k_metering_upgrade_prompts_and_hard_cap(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    gw = TumaTestRecordedGateway()

    starter = get_plan_definition("STARTER")
    assert starter.monthly_price_kes == Decimal("1499.00")
    assert starter.monthly_volume_limit_kes == Decimal("100000.00")

    # Onboard Tuma child account for Tenant A
    await TumaOnboardingService.submit_settlement_details(
        db=db_session,
        tenant_id=tid,
        bank_id="b1111111-1111-1111-1111-111111111111",
        bank_name="Equity Bank Kenya",
        account_number="011001234567",
        gateway=gw,
    )

    # 1. Subscribe Tenant A to Starter (KSh 1,499/mo) & confirm payment via API
    sub_res = await client.post(
        "/api/v1/billing/subscribe",
        headers=headers,
        json={"plan_code": "STARTER", "billing_phone": "254712345678", "payment_channel": "MPESA_STK"},
    )
    assert sub_res.status_code == 201
    sub_data = sub_res.json()
    assert Decimal(sub_data["amount_kes"]) == Decimal("1499.00")
    inv_id = sub_data["invoice_id"]

    pay_res = await client.post(
        f"/api/v1/billing/invoices/{inv_id}/confirm-payment",
        headers=headers,
        json={"succeeded": True, "payment_reference": "UBI6START001"},
    )
    assert pay_res.status_code == 200
    assert pay_res.json()["invoice_status"] == "PAID"
    assert pay_res.json()["subscription_plan"] == "STARTER"
    assert pay_res.json()["subscription_status"] == "ACTIVE"

    # 2. Record KSh 85,000 processed volume in current month (85% of Starter 100K cap)
    db_session.add(
        Collection(
            tenant_id=tid,
            source_transaction_id="START-VOL-85K",
            channel="TUMA_STK",
            amount=Decimal("85000.00"),
            currency="KES",
            reference="INV-START-85K",
            status="CLEARED",
        )
    )
    await db_session.commit()

    # Run native billing.metering_check job -> generates 80% warning prompt recommending BUSINESS
    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="billing.metering_check",
        payload={"evaluate_prompts": True, "generate_renewals": False},
        tenant_id=tid,
    )
    tick = await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid)
    assert tick["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.last_result["prompts_created"] == 1

    # Overview reflects 85% utilization + open prompt recommending BUSINESS
    ov_res = await client.get("/api/v1/billing/overview", headers=headers)
    assert ov_res.status_code == 200
    ov = ov_res.json()
    assert ov["metering"]["utilization_pct"] == pytest.approx(85.0, rel=1e-2)
    assert ov["metering"]["recommended_upgrade_plan"] == "BUSINESS"
    prompts_80 = [p for p in ov["upgrade_prompts"] if p["trigger_reason"] == "MONTHLY_VOLUME_80PCT"]
    assert len(prompts_80) == 1
    assert prompts_80[0]["status"] == "OPEN"

    # Repeat metering evaluation is strictly idempotent (0 new prompts / emails)
    repeat_eval = await BillingService.evaluate_usage_metering(db_session, tenant_id=tid)
    assert repeat_eval["prompts_created"] == 0

    # Dismiss prompt test
    dis_res = await client.post(
        f"/api/v1/billing/prompts/{prompts_80[0]['id']}/dismiss",
        headers=headers,
    )
    assert dis_res.status_code == 200
    assert dis_res.json()["status"] == "DISMISSED"

    # 3. Push monthly volume to KSh 98,000 and attempt KSh 5,000 STK push (98K + 5K > 100K)
    db_session.add(
        Collection(
            tenant_id=tid,
            source_transaction_id="START-VOL-13K",
            channel="TUMA_STK",
            amount=Decimal("13000.00"),
            currency="KES",
            reference="INV-START-13K",
            status="CLEARED",
        )
    )
    await db_session.commit()

    with pytest.raises(ValueError) as exc_info:
        await TumaCollectionService.initiate_collection_request(
            db=db_session,
            tenant_id=tid,
            amount=Decimal("5000.00"),
            phone="0712345678",
            reference="INV-OVER-100K",
            gateway=gw,
        )
    assert "Monthly volume limit of KSh 100,000.00" in str(exc_info.value)

    exceed_prompt = (
        await db_session.execute(
            select(UpgradePrompt).where(
                UpgradePrompt.tenant_id == tid,
                UpgradePrompt.trigger_reason == "MONTHLY_VOLUME_EXCEEDED",
            )
        )
    ).scalar_one_or_none()
    assert exceed_prompt is not None
    assert exceed_prompt.recommended_plan_code == "BUSINESS"

    # 4. Upgrade to BUSINESS (500K monthly cap) -> lifts cap & marks open prompt CONVERTED
    upg_res = await client.post(
        "/api/v1/billing/subscribe",
        headers=headers,
        json={"plan_code": "BUSINESS", "billing_phone": "254712345678"},
    )
    assert upg_res.status_code == 201
    biz_inv_id = upg_res.json()["invoice_id"]

    biz_pay = await client.post(
        f"/api/v1/billing/invoices/{biz_inv_id}/confirm-payment",
        headers=headers,
        json={"succeeded": True, "payment_reference": "UBI6BIZ002"},
    )
    assert biz_pay.status_code == 200
    assert biz_pay.json()["subscription_plan"] == "BUSINESS"

    await db_session.refresh(exceed_prompt)
    assert exceed_prompt.status == "CONVERTED"

    # Collection for KSh 5,000 now succeeds immediately on BUSINESS plan
    pay_req = await TumaCollectionService.initiate_collection_request(
        db=db_session,
        tenant_id=tid,
        amount=Decimal("5000.00"),
        phone="0712345678",
        reference="INV-OK-BIZ",
        gateway=gw,
    )
    assert pay_req.status == "INITIATED"


@pytest.mark.asyncio
async def test_subscription_dunning_progression_restriction_and_recovery(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_b: dict,
):
    tid = tenant_b["tenant"].id
    headers = tenant_b["headers"]

    # Tenant B is active on STARTER expiring in 1 day -> renewal generator creates invoice
    sub = await TrialService.ensure_subscription(db_session, tid)
    sub.plan_code = "STARTER"
    sub.status = "ACTIVE"
    sub.current_period_start = datetime.now(timezone.utc) - timedelta(days=29)
    sub.current_period_end = datetime.now(timezone.utc) + timedelta(days=1)
    await db_session.commit()

    gen = await BillingService.generate_due_monthly_invoices(db_session, tenant_id=tid, commit=True)
    assert gen["invoices_generated"] == 1

    inv = (
        await db_session.execute(
            select(BillingInvoice).where(BillingInvoice.tenant_id == tid)
        )
    ).scalar_one()
    assert inv.status == "PENDING"
    assert inv.amount_kes == Decimal("1499.00")

    # Renewal attempt fails
    fail_res = await client.post(
        f"/api/v1/billing/invoices/{inv.id}/confirm-payment",
        headers=headers,
        json={"succeeded": False, "failure_reason": "M-Pesa timeout"},
    )
    assert fail_res.status_code == 200
    assert fail_res.json()["invoice_status"] == "FAILED"
    assert fail_res.json()["subscription_status"] == "PAST_DUE"

    # Dunning Stage 1 (Day 0)
    t0 = datetime.now(timezone.utc)
    d1 = await BillingService.process_dunning(db_session, tenant_id=tid, as_of=t0)
    assert d1["stage_1_sent"] == 1
    await db_session.refresh(inv)
    assert inv.dunning_stage == 1
    assert inv.status == "PAST_DUE"

    # Re-running same day respects next_dunning_at (+3d) and does NOT escalate prematurely
    d1_dup = await BillingService.process_dunning(db_session, tenant_id=tid, as_of=t0 + timedelta(days=1))
    assert d1_dup["checked"] == 0

    # Dunning Stage 2 (+3 days): final warning + SMS alert
    d2_res = await client.post(
        "/api/v1/billing/dunning/run",
        headers=headers,
        json={"as_of_iso": (t0 + timedelta(days=3, hours=1)).isoformat()},
    )
    assert d2_res.status_code == 200
    assert d2_res.json()["stage_2_sent"] == 1
    await db_session.refresh(inv)
    assert inv.dunning_stage == 2

    # Dunning Stage 3 (+7 days): auto-restrict account + suspend collections
    d3 = await BillingService.process_dunning(
        db_session, tenant_id=tid, as_of=t0 + timedelta(days=7, hours=2)
    )
    assert d3["stage_3_restricted"] == 1

    await db_session.refresh(sub)
    assert sub.status == "RESTRICTED"
    assert sub.restriction_reason == "SUBSCRIPTION_PAYMENT_FAILED"

    allowed, _, _, reason = await TrialService.check_collection_allowed(
        db_session, tid, Decimal("1000.00")
    )
    assert allowed is False
    assert reason == "SUBSCRIPTION_PAYMENT_FAILED"

    # Verify audit log recorded dunning restriction
    audit_rest = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid,
                AuditLog.action == "SUBSCRIPTION_DUNNING_RESTRICTED",
            )
        )
    ).scalar_one_or_none()
    assert audit_rest is not None

    # Settle overdue invoice -> immediately restores ACTIVE collections & resets dunning
    recover_res = await client.post(
        f"/api/v1/billing/invoices/{inv.id}/confirm-payment",
        headers=headers,
        json={"succeeded": True, "payment_reference": "UBI7RECOVER01"},
    )
    assert recover_res.status_code == 200
    assert recover_res.json()["invoice_status"] == "PAID"
    assert recover_res.json()["subscription_status"] == "ACTIVE"
    assert recover_res.json()["restriction_reason"] is None

    allowed_after, _, _, _ = await TrialService.check_collection_allowed(
        db_session, tid, Decimal("1000.00")
    )
    assert allowed_after is True


@pytest.mark.asyncio
async def test_tuma_child_provisioning_transient_retry_and_recovery(
    db_session: AsyncSession,
    tenant_a: dict,
    tenant_b: dict,
):
    tid = tenant_a["tenant"].id
    flaky_gw = _TransientFlakyTumaGateway(fail_times=1)

    # 1. First submit encounters transient TumaNetworkError -> RETRYING + native Job enqueued
    status_1 = await TumaOnboardingService.submit_settlement_details(
        db=db_session,
        tenant_id=tid,
        bank_id="b2222222-2222-2222-2222-222222222222",
        bank_name="KCB Bank Kenya",
        account_number="112233445566",
        user_id=tenant_a["user"].id,
        user_email=tenant_a["user"].email,
        gateway=flaky_gw,
    )
    assert status_1["status"] == "provisioning"
    assert status_1["is_active"] is False

    prov_job = (
        await db_session.execute(
            select(TumaProvisioningJob).where(TumaProvisioningJob.tenant_id == tid)
        )
    ).scalar_one()
    assert prov_job.status == "RETRYING"
    assert prov_job.attempts == 1
    assert prov_job.next_retry_at is not None

    native_job = (
        await db_session.execute(
            select(Job).where(
                Job.tenant_id == tid,
                Job.job_type == "tuma.provision_child",
            )
        )
    ).scalar_one_or_none()
    assert native_job is not None
    assert native_job.status == "QUEUED"

    # Before next_retry_at arrives, retry sweep skips cleanly
    too_early = await TumaOnboardingService.process_pending_provisioning_retries(
        db=db_session, tenant_id=tid, gateway=flaky_gw
    )
    assert too_early["retried"] == 0

    # 2. Advance retry timestamp into the past -> sweep executes retry & activates child!
    prov_job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    await db_session.commit()

    recovered = await TumaOnboardingService.process_pending_provisioning_retries(
        db=db_session, tenant_id=tid, gateway=flaky_gw
    )
    assert recovered["retried"] == 1
    assert recovered["activated"] == 1

    await db_session.refresh(prov_job)
    assert prov_job.status == "COMPLETED"

    child = (
        await db_session.execute(
            select(TumaChildAccount).where(TumaChildAccount.tenant_id == tid)
        )
    ).scalar_one()
    assert child.status == "active"
    assert child.tuma_business_id is not None
    assert child.api_key_encrypted is not None
    assert decrypt_secret(child.api_key_encrypted).startswith("tuma_child_key_")

    activated_evt = (
        await db_session.execute(
            select(IntegrationEvent).where(
                IntegrationEvent.tenant_id == tid,
                IntegrationEvent.action == "TUMA_CHILD_ACTIVATED",
            )
        )
    ).scalar_one_or_none()
    assert activated_evt is not None

    # 3. Tenant B exhausts MAX_AUTO_PROVISION_ATTEMPTS -> needs_action + admin/merchant notification
    tid_b = tenant_b["tenant"].id
    always_fail_gw = _TransientFlakyTumaGateway(fail_times=99)
    await TumaOnboardingService.submit_settlement_details(
        db=db_session,
        tenant_id=tid_b,
        bank_id="b1111111-1111-1111-1111-111111111111",
        bank_name="Equity Bank Kenya",
        account_number="9988776655",
        gateway=always_fail_gw,
    )
    job_b = (
        await db_session.execute(
            select(TumaProvisioningJob).where(TumaProvisioningJob.tenant_id == tid_b)
        )
    ).scalar_one()
    job_b.attempts = TumaOnboardingService.MAX_AUTO_PROVISION_ATTEMPTS - 1
    job_b.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    exhausted_out = await TumaOnboardingService.process_pending_provisioning_retries(
        db=db_session, tenant_id=tid_b, gateway=always_fail_gw
    )
    assert exhausted_out["needs_action"] == 1

    await db_session.refresh(job_b)
    assert job_b.status == "FAILED"
    child_b = (
        await db_session.execute(
            select(TumaChildAccount).where(TumaChildAccount.tenant_id == tid_b)
        )
    ).scalar_one()
    assert child_b.status == "needs_action"
    assert child_b.last_error_code == "PROVISIONING_MAX_RETRIES"

    notif_b = (
        await db_session.execute(
            select(Notification).where(
                Notification.tenant_id == tid_b,
                Notification.event_type == "PROVISIONING_ACTION_REQUIRED",
            )
        )
    ).scalar_one_or_none()
    assert notif_b is not None

"""
Phase 2 tests: Webhook ingestion, raw-first persistence, HMAC verification,
idempotency, tenant token isolation, Tuma transaction status polling,
and per-bank CSV parsers with auto-reconciliation job enqueueing.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.core.config import settings
from app.integrations.tuma.gateway import TumaTestRecordedGateway
from app.models.accounting import JournalEntry, LedgerEntry
from app.models.audit import AuditLog
from app.models.automation import AutomationRule, Job, ScheduledTask
from app.models.banking import BankTransaction
from app.models.payments import Payment
from app.models.tuma import Collection, TumaChildAccount, TumaPaymentRequest, TumaWebhookEvent
from app.models.webhook import WebhookEvent
from app.services.tuma_collection_service import TumaCollectionService
from app.services.tuma_onboarding_service import TumaOnboardingService


async def _activate_tenant_with_tuma(
    db: AsyncSession,
    tenant_id: str,
    gateway: TumaTestRecordedGateway,
    acct_suffix: str = "01",
) -> TumaChildAccount:
    await TumaOnboardingService.submit_settlement_details(
        db=db,
        tenant_id=tenant_id,
        bank_id="68",
        bank_name="Equity Bank Kenya",
        account_number=f"011223344{acct_suffix}",
        gateway=gateway,
    )
    child = (
        await db.execute(select(TumaChildAccount).where(TumaChildAccount.tenant_id == tenant_id))
    ).scalar_one()
    return child


def _sign_hmac(secret: str, body_bytes: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.mark.asyncio
async def test_tuma_callback_url_and_raw_first_hmac_security(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    monkeypatch,
):
    tid = tenant_a["tenant"].id
    gw = TumaTestRecordedGateway()
    child = await _activate_tenant_with_tuma(db_session, tid, gw, acct_suffix="11")

    # 1. Initiated STK push must generate the canonical route matching tuma router
    pay_req = await TumaCollectionService.initiate_collection_request(
        db=db_session,
        tenant_id=tid,
        amount=Decimal("2500.00"),
        phone="0712345678",
        reference="INV-2026-P2-01",
        gateway=gw,
    )
    assert f"/api/v1/tuma/webhooks/{child.webhook_token}/stk" in gw.initiated_pushes[0]["callback_url"]

    # 2. Enforce HMAC signature verification and confirm raw-first capture on 401
    monkeypatch.setattr(settings, "TUMA_WEBHOOK_SECRET", "phase2_hmac_secret")
    monkeypatch.setattr(settings, "TUMA_REQUIRE_WEBHOOK_SIGNATURE", True)

    valid_payload = {
        "status": "completed",
        "result_code": 0,
        "result_desc": "The service request is processed successfully.",
        "checkout_request_id": pay_req.checkout_request_id,
        "merchant_request_id": pay_req.merchant_request_id,
        "amount": 2500.00,
        "phone": "254712345678",
        "mpesa_receipt_number": "UAB9TUMA01",
    }
    raw_bytes = json.dumps(valid_payload).encode("utf-8")

    # Invalid signature -> 401, raw payload still stored with sanitized sensitive headers + audit log
    bad_res = await client.post(
        f"/api/v1/tuma/webhooks/{child.webhook_token}/stk",
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Tuma-Signature": "sha256=0000bad",
            "Authorization": "Bearer secret-leak-check",
        },
    )
    assert bad_res.status_code == 401

    raw_events = list(
        (await db_session.execute(select(WebhookEvent).where(WebhookEvent.tenant_id == tid))).scalars().all()
    )
    assert len(raw_events) == 1
    assert raw_events[0].processed is False
    assert "HMAC_VERIFIED" not in (raw_events[0].processing_error or "")
    assert raw_events[0].headers["authorization"] == "[REDACTED]"

    audit_row = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid,
                AuditLog.action == "WEBHOOK_SIGNATURE_INVALID",
            )
        )
    ).scalar_one_or_none()
    assert audit_row is not None

    # Malformed JSON -> 400, raw string still stored first
    monkeypatch.setattr(settings, "TUMA_REQUIRE_WEBHOOK_SIGNATURE", False)
    malformed_res = await client.post(
        f"/api/v1/tuma/webhooks/{child.webhook_token}/stk",
        content=b"{not-valid-json",
        headers={"Content-Type": "application/json"},
    )
    assert malformed_res.status_code == 400

    all_raw = list(
        (await db_session.execute(select(WebhookEvent).where(WebhookEvent.tenant_id == tid))).scalars().all()
    )
    assert any(e.raw_payload == "{not-valid-json" and e.processed is False for e in all_raw)


@pytest.mark.asyncio
async def test_tuma_webhook_both_routes_idempotency_ledger_and_tenant_isolation(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
    monkeypatch,
):
    tid_a = tenant_a["tenant"].id
    tid_b = tenant_b["tenant"].id
    gw = TumaTestRecordedGateway()
    child_a = await _activate_tenant_with_tuma(db_session, tid_a, gw, acct_suffix="21")
    child_b = await _activate_tenant_with_tuma(db_session, tid_b, gw, acct_suffix="22")

    req_a = await TumaCollectionService.initiate_collection_request(
        db=db_session,
        tenant_id=tid_a,
        amount=Decimal("4500.00"),
        phone="254712345678",
        reference="INV-2026-A100",
        gateway=gw,
    )
    req_b = await TumaCollectionService.initiate_collection_request(
        db=db_session,
        tenant_id=tid_b,
        amount=Decimal("1800.00"),
        phone="254722111333",
        reference="INV-2026-B200",
        gateway=gw,
    )

    monkeypatch.setattr(settings, "TUMA_WEBHOOK_SECRET", "dual_route_secret")
    monkeypatch.setattr(settings, "TUMA_REQUIRE_WEBHOOK_SIGNATURE", True)

    # Cross-tenant replay attempt: send tenant A checkout_request_id to tenant B webhook token
    cross_bytes = json.dumps({
        "status": "completed",
        "result_code": 0,
        "checkout_request_id": req_a.checkout_request_id,
        "amount": 4500.00,
        "phone": "254712345678",
        "mpesa_receipt_number": "UAB9CROSS01",
    }).encode("utf-8")
    cross_res = await client.post(
        f"/api/v1/tuma/webhooks/{child_b.webhook_token}/stk",
        content=cross_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Tuma-Signature": _sign_hmac("dual_route_secret", cross_bytes),
        },
    )
    assert cross_res.status_code == 200
    assert cross_res.json()["result"]["status"] == "quarantined"

    await db_session.refresh(req_a)
    assert req_a.status == "INITIATED"

    # Valid signed native webhook on canonical route -> settles req_a + Payment + Collection + Ledger + Job
    tuma_bytes = json.dumps({
        "status": "completed",
        "result_code": 0,
        "result_desc": "The service request is processed successfully.",
        "checkout_request_id": req_a.checkout_request_id,
        "merchant_request_id": req_a.merchant_request_id,
        "transaction_id": "tx_tuma_live_001",
        "amount": 4500.00,
        "phone": "254712345678",
        "mpesa_receipt_number": "UAB9NATIV01",
    }).encode("utf-8")
    res1 = await client.post(
        f"/api/v1/tuma/webhooks/{child_a.webhook_token}/stk",
        content=tuma_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Tuma-Signature": _sign_hmac("dual_route_secret", tuma_bytes),
        },
    )
    assert res1.status_code == 200
    assert res1.json()["result"]["status"] == "processed"
    assert res1.json()["result"]["payment_status"] == "SUCCEEDED"
    payment_id = res1.json()["result"]["payment_id"]
    assert payment_id is not None

    # Replay exact same webhook -> idempotent duplicate_skipped
    res2 = await client.post(
        f"/api/v1/tuma/webhooks/{child_a.webhook_token}/stk",
        content=tuma_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Tuma-Signature": _sign_hmac("dual_route_secret", tuma_bytes),
        },
    )
    assert res2.status_code == 200
    assert res2.json()["result"]["status"] == "duplicate_skipped"

    collections_a = list(
        (await db_session.execute(select(Collection).where(Collection.tenant_id == tid_a))).scalars().all()
    )
    payments_a = list(
        (await db_session.execute(select(Payment).where(Payment.tenant_id == tid_a))).scalars().all()
    )
    journals_a = list(
        (await db_session.execute(select(JournalEntry).where(JournalEntry.tenant_id == tid_a))).scalars().all()
    )
    jobs_a = list(
        (
            await db_session.execute(
                select(Job).where(
                    Job.tenant_id == tid_a,
                    Job.job_type == "reconciliation.run",
                    Job.idempotency_key == f"recon:payment:{payment_id}",
                )
            )
        ).scalars().all()
    )
    assert len(collections_a) == 1
    assert collections_a[0].source_transaction_id == "UAB9NATIV01"
    assert len(payments_a) == 1
    assert payments_a[0].status == "SUCCEEDED"
    assert payments_a[0].provider_reference == "UAB9NATIV01"
    assert len(journals_a) == 1
    assert len(jobs_a) == 1

    ledger_lines = list(
        (
            await db_session.execute(
                select(LedgerEntry).where(LedgerEntry.journal_entry_id == journals_a[0].id)
            )
        ).scalars().all()
    )
    debit_sum = sum(line.amount for line in ledger_lines if line.entry_type == "DEBIT")
    credit_sum = sum(line.amount for line in ledger_lines if line.entry_type == "CREDIT")
    assert debit_sum == Decimal("4500.00")
    assert credit_sum == Decimal("4500.00")

    # Alias route /api/v1/webhooks/tuma/{token}/stk with Daraja Body.stkCallback shape on tenant B
    daraja_bytes = json.dumps({
        "Body": {
            "stkCallback": {
                "MerchantRequestID": req_b.merchant_request_id,
                "CheckoutRequestID": req_b.checkout_request_id,
                "ResultCode": 0,
                "ResultDesc": "The service request is processed successfully.",
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": 1800.00},
                        {"Name": "MpesaReceiptNumber", "Value": "UAB9DARAJA2"},
                        {"Name": "PhoneNumber", "Value": 254722111333},
                    ]
                },
            }
        }
    }).encode("utf-8")
    alias_res = await client.post(
        f"/api/v1/webhooks/tuma/{child_b.webhook_token}/stk",
        content=daraja_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Tuma-Signature": _sign_hmac("dual_route_secret", daraja_bytes),
        },
    )
    assert alias_res.status_code == 200
    assert alias_res.json()["result"]["status"] == "processed"
    assert alias_res.json()["result"]["payment_status"] == "SUCCEEDED"

    await db_session.refresh(req_b)
    assert req_b.status == "SUCCEEDED"
    assert req_b.mpesa_receipt == "UAB9DARAJA2"


@pytest.mark.asyncio
async def test_tuma_status_polling_and_webhook_deduplication(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    gw = TumaTestRecordedGateway(support_status_lookup=False)
    child = await _activate_tenant_with_tuma(db_session, tid, gw, acct_suffix="31")

    pay_req = await TumaCollectionService.initiate_collection_request(
        db=db_session,
        tenant_id=tid,
        amount=Decimal("3200.00"),
        phone="254711998877",
        reference="INV-2026-POLL01",
        gateway=gw,
    )
    # Backdate created_at beyond min_age_seconds=60
    pay_req.created_at = datetime.now(timezone.utc) - timedelta(minutes=3)
    await db_session.commit()

    # 1. When status lookup is unconfirmed/disabled (NotSupportedError), never guess completion/failure
    unsupported_summary = await TumaCollectionService.poll_pending_transactions(
        db=db_session,
        min_age_seconds=60,
        tenant_id=tid,
        gateway=gw,
    )
    assert unsupported_summary["checked"] == 1
    assert unsupported_summary["unsupported_skipped"] == 1
    await db_session.refresh(pay_req)
    assert pay_req.status == "INITIATED"

    # 2. Pending lookup keeps status untouched
    poll_gw = TumaTestRecordedGateway(
        support_status_lookup=True,
        recorded_statuses={
            pay_req.checkout_request_id: {
                "status": "pending",
                "checkout_request_id": pay_req.checkout_request_id,
            }
        },
    )
    pending_summary = await TumaCollectionService.poll_pending_transactions(
        db=db_session,
        min_age_seconds=60,
        tenant_id=tid,
        gateway=poll_gw,
    )
    assert pending_summary["checked"] == 1
    assert pending_summary["still_pending"] == 1
    assert pending_summary["updated"] == 0

    # 3. Completed status lookup recovers missed webhook, writes Collection/Payment/Journal & enqueues recon
    poll_gw.recorded_statuses[pay_req.checkout_request_id] = {
        "status": "completed",
        "result_code": 0,
        "result_desc": "Processed",
        "checkout_request_id": pay_req.checkout_request_id,
        "merchant_request_id": pay_req.merchant_request_id,
        "amount": 3200.00,
        "phone": "254711998877",
        "mpesa_receipt_number": "UAB9POLL01",
    }
    settled_summary = await TumaCollectionService.poll_pending_transactions(
        db=db_session,
        min_age_seconds=60,
        tenant_id=tid,
        gateway=poll_gw,
    )
    assert settled_summary["checked"] == 1
    assert settled_summary["updated"] == 1
    assert settled_summary["succeeded"] == 1

    await db_session.refresh(pay_req)
    assert pay_req.status == "SUCCEEDED"
    assert pay_req.mpesa_receipt == "UAB9POLL01"

    # 4. Subsequent webhook arrival for the same transaction must dedupe without duplicate financial rows
    late_webhook_res = await client.post(
        f"/api/v1/tuma/webhooks/{child.webhook_token}/stk",
        json=poll_gw.recorded_statuses[pay_req.checkout_request_id],
    )
    assert late_webhook_res.status_code == 200
    assert late_webhook_res.json()["result"]["status"] == "duplicate_skipped"

    collections = list(
        (await db_session.execute(select(Collection).where(Collection.tenant_id == tid))).scalars().all()
    )
    payments = list(
        (await db_session.execute(select(Payment).where(Payment.tenant_id == tid))).scalars().all()
    )
    assert len(collections) == 1
    assert len(payments) == 1

    # 5. Enqueue & tick native tuma.poll_pending job + verify tenant rules/schedules include it
    await JobQueueService.ensure_tenant_defaults(db_session, tid)
    rule = (
        await db_session.execute(
            select(AutomationRule).where(
                AutomationRule.tenant_id == tid,
                AutomationRule.rule_key == "tuma_status_poll",
            )
        )
    ).scalar_one_or_none()
    sched = (
        await db_session.execute(
            select(ScheduledTask).where(
                ScheduledTask.tenant_id == tid,
                ScheduledTask.task_key == "tuma_status_poll",
            )
        )
    ).scalar_one_or_none()
    assert rule is not None and rule.job_type == "tuma.poll_pending"
    assert sched is not None and sched.job_type == "tuma.poll_pending"

    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="tuma.poll_pending",
        payload={"min_age_seconds": 60, "max_age_hours": 24},
        tenant_id=tid,
    )
    tick_res = await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid)
    assert tick_res["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_legacy_tuma_callback_raw_first_and_recon_enqueue(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    payment = Payment(
        tenant_id=tid,
        provider="TUMA_MPESA",
        provider_reference="ws_CO_legacy_001",
        checkout_request_id="ws_CO_legacy_001",
        status="INITIATED",
        amount=Decimal("1250.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("1250.00"),
        currency="KES",
        sender_phone="254712345678",
        account_reference="INV-LEGACY-01",
    )
    db_session.add(payment)
    await db_session.commit()
    await db_session.refresh(payment)

    res = await client.post(
        "/api/v1/payments/tuma/callback",
        json={
            "status": "completed",
            "result_code": 0,
            "checkout_request_id": "ws_CO_legacy_001",
            "amount": 1250.00,
            "phone": "254712345678",
            "mpesa_receipt_number": "UAB9LEG001",
        },
        headers={"Authorization": "Bearer redaction-check-token"},
    )
    assert res.status_code == 200
    assert res.json()["payment_status"] == "SUCCEEDED"

    raw_evt = (
        await db_session.execute(
            select(WebhookEvent).where(
                WebhookEvent.tenant_id == tid,
                WebhookEvent.event_type == "STK_CALLBACK",
            )
        )
    ).scalar_one()
    assert raw_evt.processed is True
    assert raw_evt.headers["authorization"] == "[REDACTED]"

    recon_job = (
        await db_session.execute(
            select(Job).where(
                Job.tenant_id == tid,
                Job.idempotency_key == f"recon:payment:{payment.id}",
            )
        )
    ).scalar_one_or_none()
    assert recon_job is not None


@pytest.mark.asyncio
async def test_per_bank_csv_parsers_dedup_validation_and_recon_job(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]

    # Create bank account
    acct_res = await client.post(
        "/api/v1/banking/accounts",
        headers=headers,
        json={
            "bank_name": "Equity Bank Kenya",
            "account_number": "0110099887766",
            "account_name": "PayOps Collections KES",
            "currency": "KES",
        },
    )
    assert acct_res.status_code == 201
    bank_account_id = acct_res.json()["id"]

    # 1. Equity split Debit/Credit CSV with auto-detection
    equity_csv = (
        "Transaction Date,Value Date,Reference,Narrative,Debit,Credit,Running Balance\n"
        "2026-12-01,2026-12-01,EQREF001,Customer Invoice 101,,\"5,500.00\",\"5,500.00\"\n"
        "2026-12-02,2026-12-02,EQREF002,Bank Ledger Fee,150.00,,\"5,350.00\"\n"
    )
    eq_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": equity_csv, "bank_format": "auto"},
    )
    assert eq_res.status_code == 200, eq_res.text
    eq_summary = eq_res.json()
    assert eq_summary["bank_format_detected"] == "equity"
    assert eq_summary["rows_imported"] == 2
    assert eq_summary["errors_count"] == 0
    assert Decimal(eq_summary["net_amount_imported"]) == Decimal("5350.00")

    # Verify reconciliation.run job enqueued for CSV import
    recon_jobs = list(
        (
            await db_session.execute(
                select(Job).where(
                    Job.tenant_id == tid,
                    Job.job_type == "reconciliation.run",
                )
            )
        ).scalars().all()
    )
    assert any(j.payload.get("run_type") == "BANK_CSV_IMPORT" for j in recon_jobs)

    # 2. M-Pesa statement CSV with metadata preamble + Failed status skip + negative Withdrawn + duplicate + malformed line
    mpesa_csv = (
        "Organization Name,Rodstar Hardware Ltd\n"
        "Account Number,4005001\n"
        "Receipt No.,Completion Time,Details,Transaction Status,Paid In,Withdrawn,Balance\n"
        "UAB9MP001,2026-12-03 10:15:00,Pay Bill from 254712345678 Acc INV-99,Completed,\"3,000.00\",,8350.00\n"
        "UAB9MP002,2026-12-03 10:20:00,Failed STK attempt,Failed,1000.00,,8350.00\n"
        "UAB9MP003,2026-12-03 10:25:00,Bank settlement sweep,Completed,,-500.00,7850.00\n"
        "UAB9MP001,2026-12-03 10:15:00,Duplicate line,Completed,\"3,000.00\",,8350.00\n"
        ",2026-12-03 10:30:00,Missing receipt ref,Completed,400.00,,8250.00\n"
    )
    mp_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": mpesa_csv, "bank_format": "auto"},
    )
    assert mp_res.status_code == 200, mp_res.text
    mp_summary = mp_res.json()
    assert mp_summary["bank_format_detected"] == "mpesa_statement"
    assert mp_summary["rows_imported"] == 2
    assert mp_summary["duplicates_skipped"] == 1
    assert mp_summary["errors_count"] == 1
    assert mp_summary["errors"][0]["field"] == "reference"

    # 3. KCB format auto-detection
    kcb_csv = (
        "Trans Date,Ref No,Transaction Details,Money Out,Money In,Balance\n"
        "04/12/2026,KCBREF01,Payment INV-77,,\"2,200.00\",\"10,050.00\"\n"
    )
    kcb_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": kcb_csv, "bank_format": "auto"},
    )
    assert kcb_res.status_code == 200
    assert kcb_res.json()["bank_format_detected"] == "kcb"
    assert kcb_res.json()["rows_imported"] == 1

    # 3b. NCBA and Co-op formats auto-detection
    ncba_csv = (
        "Date,Value Date,Cheque/Ref No,Details,Debit Amount,Credit Amount,Balance\n"
        "2026-12-05,2026-12-05,NCBA001,Deposit INV-88,,1500.00,11550.00\n"
    )
    ncba_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": ncba_csv, "bank_format": "auto"},
    )
    assert ncba_res.status_code == 200
    assert ncba_res.json()["bank_format_detected"] == "ncba"
    assert ncba_res.json()["rows_imported"] == 1

    coop_csv = (
        "Trans Date,Ref,Narration,Debit,Credit,Book Balance\n"
        "06-12-2026,COOP001,Payment INV-89,,950.00,12500.00\n"
    )
    coop_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": coop_csv, "bank_format": "auto"},
    )
    assert coop_res.status_code == 200
    assert coop_res.json()["bank_format_detected"] == "coop"
    assert coop_res.json()["rows_imported"] == 1

    # 4. Unsupported bank_format -> HTTP 400
    bad_fmt_res = await client.post(
        f"/api/v1/banking/accounts/{bank_account_id}/import",
        headers=headers,
        data={"csv_text": kcb_csv, "bank_format": "nonexistent_bank"},
    )
    assert bad_fmt_res.status_code == 400

    # Verify stored balance_after on Equity row
    tx_rows = list(
        (
            await db_session.execute(
                select(BankTransaction).where(
                    BankTransaction.bank_account_id == bank_account_id,
                    BankTransaction.reference == "EQREF001",
                )
            )
        ).scalars().all()
    )
    assert len(tx_rows) == 1
    assert tx_rows[0].transaction_type == "CREDIT"
    assert tx_rows[0].amount == Decimal("5500.00")
    assert tx_rows[0].balance_after == Decimal("5500.00")

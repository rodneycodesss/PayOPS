"""
Phase 7 tests:
- KRA eTIMS compliance queue (Manual Mode invariant, clean OSCU/VSCU adapter interfaces, transient retries)
- Real DB-computed WF12 daily summary, CSV/PDF financial exports, and recurring scheduled report dispatch
- Outbound tenant webhooks with encrypted HMAC-SHA256 signing secrets, delivery retries, dead-letter alerts, and replay
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import pytest
import httpx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.integrations.etims.provider import KRAOSCUAdapter, KRAVSCUAdapter
from app.models.audit import AuditLog
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.reports import GeneratedReport, ReportSchedule
from app.models.tax import TaxSubmission
from app.models.tuma import Collection
from app.models.webhooks_outbound import OutboundWebhookDelivery, TenantWebhookEndpoint
from app.services.etims_queue_service import EtimsQueueService
from app.services.invoice_service import InvoiceService
from app.services.outbound_webhook_service import OutboundWebhookService
from app.schemas.invoices import InvoiceCreate, InvoiceItemCreate


@pytest.mark.asyncio
async def test_etims_queue_manual_oscu_vscu_and_retry(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]

    cust = Customer(
        tenant_id=tid,
        name="Nairobi Manufacturing Ltd",
        email="finance@nairobimfg.co.ke",
        kra_pin="P051122334C",
        currency="KES",
    )
    db_session.add(cust)
    await db_session.flush()

    # Invoice 1 -> Issue -> WF08 / queue in Manual Mode
    inv1 = await InvoiceService.create_invoice_draft(
        db_session,
        tid,
        InvoiceCreate(
            customer_id=cust.id,
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=14),
            items=[
                InvoiceItemCreate(
                    description="Steel Plates Batch",
                    quantity=Decimal("2.0"),
                    unit_price=Decimal("25000.00"),
                    tax_rate=Decimal("16.00"),
                )
            ],
        ),
    )
    await InvoiceService.issue_invoice(db_session, tid, inv1.id, user_id=tenant_a["user"].id)

    wf08 = await client.post("/api/v1/automations/tax/etims-queue", headers=headers)
    assert wf08.status_code == 200
    wf08_data = wf08.json()
    assert wf08_data["summary"]["enqueued"] >= 1
    assert wf08_data["summary"]["mode"] == "MANUAL"

    await db_session.refresh(inv1)
    assert inv1.etims_status == "PENDING_SUBMISSION"
    assert inv1.etims_control_number is None

    # Invoice 2 -> Enqueue -> Test unconfigured OSCU stays non-accepted -> Test flaky 503 then OSCU success
    inv2 = await InvoiceService.create_invoice_draft(
        db_session,
        tid,
        InvoiceCreate(
            customer_id=cust.id,
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=14),
            items=[
                InvoiceItemCreate(
                    description="Precision Bearings",
                    quantity=Decimal("1.0"),
                    unit_price=Decimal("10000.00"),
                    tax_rate=Decimal("16.00"),
                )
            ],
        ),
    )
    await InvoiceService.issue_invoice(db_session, tid, inv2.id, user_id=tenant_a["user"].id)

    # Mark Invoice 1 manually so queue only processes Invoice 2 for OSCU
    man_res = await client.post(
        f"/api/v1/invoices/{inv1.id}/etims/manual-record",
        headers=headers,
        json={"manual_recording_ref": "KRA-PORTAL-REF-101", "manual_notes": "Filed on portal"},
    )
    assert man_res.status_code == 200
    assert man_res.json()["etims_status"] == "MANUALLY_RECORDED"

    enq2 = await client.post(
        "/api/v1/tax/etims/queue/enqueue",
        headers=headers,
        json={"invoice_id": inv2.id},
    )
    assert enq2.status_code == 200
    sub2_id = enq2.json()["submission"]["id"]

    # Unconfigured OSCU never marks ACCEPTED
    unconf_oscu = KRAOSCUAdapter(base_url="", cmc_key="")
    unconf_res = await EtimsQueueService.process_queue(
        db_session,
        tenant_id=tid,
        adapter=unconf_oscu,
        mode_override="OSCU",
    )
    assert unconf_res["accepted"] == 0
    assert unconf_res["manual_pending"] == 1

    # Reset next_retry_at to now and simulate OSCU HTTP 503 then success on retry
    sub2 = (await db_session.execute(select(TaxSubmission).where(TaxSubmission.id == sub2_id))).scalar_one()
    sub2.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    calls = {"count": 0}

    def oscu_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"message": "KRA upstream busy"})
        return httpx.Response(
            200,
            json={
                "resultCd": "000",
                "resultMsg": "It is succeeded",
                "data": {
                    "rcptNo": "OSCU-KRA-2026-8899",
                    "qrCodeUrl": "https://etims.kra.go.ke/verify?rcpt=OSCU-KRA-2026-8899",
                },
            },
        )

    oscu_adapter = KRAOSCUAdapter(
        base_url="https://oscu.kra.example.test",
        cmc_key="test-cmc-key",
        transport=httpx.MockTransport(oscu_handler),
    )

    fail_pass = await EtimsQueueService.process_queue(
        db_session,
        tenant_id=tid,
        adapter=oscu_adapter,
        mode_override="OSCU",
    )
    assert fail_pass["retrying"] == 1
    await db_session.refresh(sub2)
    assert sub2.status == "RETRYING"
    assert sub2.attempt_count == 1
    assert sub2.next_retry_at is not None

    # Advance clock/retry timestamp -> second attempt succeeds cleanly
    sub2.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.commit()

    ok_pass = await EtimsQueueService.process_queue(
        db_session,
        tenant_id=tid,
        adapter=oscu_adapter,
        mode_override="OSCU",
    )
    assert ok_pass["accepted"] == 1
    await db_session.refresh(sub2)
    await db_session.refresh(inv2)
    assert sub2.status == "ACCEPTED"
    assert sub2.control_number == "OSCU-KRA-2026-8899"
    assert inv2.etims_status == "ACCEPTED"
    assert inv2.etims_control_number == "OSCU-KRA-2026-8899"

    # Also verify VSCU adapter contract against MockTransport
    vscu_adapter = KRAVSCUAdapter(
        base_url="https://vscu.local.test",
        device_serial="VSCU-DEV-007",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"status": "ACCEPTED", "control_number": "VSCU-777-2026", "qr_code_url": "https://etims.kra.go.ke/q/777"},
            )
        ),
    )
    vscu_out = await vscu_adapter.submit_invoice({"invoice_number": "INV-TEST-VSCU", "total_amount": "1160.00"}, {"kra_pin": "P051122334C"})
    assert vscu_out.status == "ACCEPTED"
    assert vscu_out.control_number == "VSCU-777-2026"

    sum_res = await client.get("/api/v1/tax/etims/summary", headers=headers)
    assert sum_res.status_code == 200
    assert sum_res.json()["manually_recorded"] == 1
    assert sum_res.json()["kra_accepted"] == 1


@pytest.mark.asyncio
async def test_reports_daily_summary_exports_and_scheduled_dispatch(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]

    # Seed real Tuma collection + non-Tuma Bank payment + Issued Invoice
    cust = Customer(tenant_id=tid, name="Savannah Retail", email="ap@savannah.co.ke", kra_pin="P059988776D")
    db_session.add(cust)
    await db_session.flush()

    inv = await InvoiceService.create_invoice_draft(
        db_session,
        tid,
        InvoiceCreate(
            customer_id=cust.id,
            issue_date=date.today(),
            due_date=date.today() - timedelta(days=5),
            items=[
                InvoiceItemCreate(
                    description="POS Subscription Annual",
                    quantity=Decimal("1.0"),
                    unit_price=Decimal("20000.00"),
                    tax_rate=Decimal("16.00"),
                )
            ],
        ),
    )
    await InvoiceService.issue_invoice(db_session, tid, inv.id, user_id=tenant_a["user"].id)

    db_session.add(
        Collection(
            tenant_id=tid,
            source_transaction_id="TUMA-RPT-001",
            channel="TUMA_STK",
            amount=Decimal("15000.00"),
            currency="KES",
            reference=inv.invoice_number,
            status="CLEARED",
        )
    )
    db_session.add(
        Payment(
            tenant_id=tid,
            provider="BANK",
            provider_reference="KCB-EFT-909",
            status="SUCCEEDED",
            amount=Decimal("25000.00"),
            allocated_amount=Decimal("23200.00"),
            unallocated_amount=Decimal("1800.00"),
            currency="KES",
            account_reference=inv.invoice_number,
        )
    )
    await db_session.commit()

    # 1. Verify WF12 Daily Summary returns live computed totals (15,000 + 25,000 = 40,000)
    wf12 = await client.get("/api/v1/automations/reports/daily-summary", headers=headers)
    assert wf12.status_code == 200
    dsum = wf12.json()
    assert Decimal(dsum["collections_today_kes"]) == Decimal("40000.00")
    assert Decimal(dsum["mpesa_total_kes"]) == Decimal("15000.00")
    assert Decimal(dsum["bank_total_kes"]) == Decimal("25000.00")

    # 2. Download real PDF & CSV reports across all types
    pdf_daily = await client.get("/api/v1/reports/export?report_type=DAILY_COLLECTIONS&export_format=PDF", headers=headers)
    assert pdf_daily.status_code == 200
    assert pdf_daily.headers["content-type"] == "application/pdf"
    assert pdf_daily.content.startswith(b"%PDF")

    csv_vat = await client.get("/api/v1/reports/export?report_type=VAT_SUMMARY&export_format=CSV", headers=headers)
    assert csv_vat.status_code == 200
    assert "text/csv" in csv_vat.headers["content-type"]
    csv_text = csv_vat.content.decode("utf-8")
    assert inv.invoice_number in csv_text
    assert "20,000.00" in csv_text

    csv_aged = await client.get("/api/v1/reports/export?report_type=AGED_RECEIVABLES&export_format=CSV", headers=headers)
    assert csv_aged.status_code == 200
    assert "Savannah Retail" in csv_aged.content.decode("utf-8")

    pdf_tb = await client.get("/api/v1/reports/export?report_type=TRIAL_BALANCE&export_format=PDF", headers=headers)
    assert pdf_tb.status_code == 200
    assert pdf_tb.content.startswith(b"%PDF")

    # 3. Create ReportSchedule -> Make it due -> Run native `reports.dispatch_scheduled` job
    sched_res = await client.post(
        "/api/v1/reports/schedules",
        headers=headers,
        json={
            "name": "Owner Morning Digest",
            "report_type": "WEEKLY_SUMMARY",
            "frequency": "WEEKLY",
            "export_format": "PDF",
            "recipients": ["owner@alpha.co.ke"],
            "is_active": True,
        },
    )
    assert sched_res.status_code == 201
    sched_id = sched_res.json()["id"]

    # Tenant B isolation check
    b_list = await client.get("/api/v1/reports/schedules", headers=tenant_b["headers"])
    assert b_list.status_code == 200
    assert len(b_list.json()) == 0

    sched = (await db_session.execute(select(ReportSchedule).where(ReportSchedule.id == sched_id))).scalar_one()
    sched.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    await db_session.commit()

    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="reports.dispatch_scheduled",
        payload={},
        tenant_id=tid,
    )
    tick = await JobQueueService.tick(db=db_session, trigger_source="CRON", tenant_id=tid)
    assert tick["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.last_result["delivered"] == 1

    notifs = (
        await db_session.execute(
            select(Notification).where(
                Notification.tenant_id == tid,
                Notification.event_type == "SCHEDULED_REPORT",
            )
        )
    ).scalars().all()
    assert len(notifs) == 1
    assert notifs[0].status == "SENT"

    hist_res = await client.get("/api/v1/reports/history", headers=headers)
    assert hist_res.status_code == 200
    assert len(hist_res.json()) >= 5


@pytest.mark.asyncio
async def test_outbound_webhooks_signing_retries_dead_letter_and_replay(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]

    # 1. SSRF guard check on metadata IP
    bad_ep = await client.post(
        "/api/v1/webhooks/endpoints",
        headers=headers,
        json={"name": "Metadata", "url": "http://169.254.169.254/latest", "subscribed_events": ["*"]},
    )
    assert bad_ep.status_code == 400

    # 2. Register active HTTPS webhook endpoint and capture raw signing secret ONCE
    ep_res = await client.post(
        "/api/v1/webhooks/endpoints",
        headers=headers,
        json={
            "name": "ERP Receiver",
            "url": "https://erp.alpha.example/webhooks/payops",
            "subscribed_events": ["invoice.issued", "payment.succeeded"],
        },
    )
    assert ep_res.status_code == 201
    ep_data = ep_res.json()
    ep_id = ep_data["id"]
    signing_secret = ep_data["signing_secret"]
    assert signing_secret.startswith("whsec_")

    # Secret is encrypted at rest in DB
    ep_row = (await db_session.execute(select(TenantWebhookEndpoint).where(TenantWebhookEndpoint.id == ep_id))).scalar_one()
    assert signing_secret not in ep_row.signing_secret_encrypted

    # 3. Trigger real domain event: Create & Issue invoice -> automatically enqueues webhook delivery
    cust = Customer(tenant_id=tid, name="Mombasa Ports Co", email="billing@mombasaports.co.ke")
    db_session.add(cust)
    await db_session.flush()

    inv = await InvoiceService.create_invoice_draft(
        db_session,
        tid,
        InvoiceCreate(
            customer_id=cust.id,
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=7),
            items=[InvoiceItemCreate(description="Berth Access", quantity=Decimal("1"), unit_price=Decimal("5000.00"), tax_rate=Decimal("16.00"))],
        ),
    )
    await InvoiceService.issue_invoice(db_session, tid, inv.id, user_id=tenant_a["user"].id)

    delivery = (
        await db_session.execute(
            select(OutboundWebhookDelivery).where(
                OutboundWebhookDelivery.endpoint_id == ep_id,
                OutboundWebhookDelivery.event_type == "invoice.issued",
            )
        )
    ).scalar_one()
    assert delivery.status == "PENDING"

    # Deliver via MockTransport & cryptographically verify X-PayOps-Signature header!
    captured = {}

    def ok_receiver(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"received": True})

    delivered = await OutboundWebhookService.deliver_single(
        db_session,
        delivery.id,
        transport=httpx.MockTransport(ok_receiver),
    )
    assert delivered.status == "DELIVERED"
    assert delivered.response_status_code == 200
    assert captured["headers"]["x-payops-event"] == "invoice.issued"
    assert OutboundWebhookService.verify_signature(
        signing_secret,
        captured["headers"]["x-payops-signature"],
        captured["body"],
    ) is True
    assert json.loads(captured["body"])["data"]["invoice_number"] == inv.invoice_number

    # 4. Retry exponential backoff -> DEAD -> Admin Notification & AuditLog -> Replay recovery
    emitted = await OutboundWebhookService.emit_event(
        db_session,
        tenant_id=tid,
        event_type="payment.succeeded",
        event_id="evt:failover:test:1",
        data={"payment_id": "pay-999", "amount": "4500.00"},
        commit=True,
    )
    fail_del_id = emitted[0].id
    fail_transport = httpx.MockTransport(lambda req: httpx.Response(500, text="Internal Server Error"))

    # Exhaust attempts up to max_attempts
    d_row = (await db_session.execute(select(OutboundWebhookDelivery).where(OutboundWebhookDelivery.id == fail_del_id))).scalar_one()
    d_row.max_attempts = 2
    await db_session.commit()

    res1 = await OutboundWebhookService.deliver_single(db_session, fail_del_id, transport=fail_transport)
    assert res1.status == "RETRYING"
    assert res1.attempts == 1
    assert res1.next_retry_at is not None

    res2 = await OutboundWebhookService.deliver_single(db_session, fail_del_id, transport=fail_transport)
    assert res2.status == "DEAD"
    assert res2.attempts == 2

    dead_notif = (
        await db_session.execute(
            select(Notification).where(
                Notification.tenant_id == tid,
                Notification.event_type == "WEBHOOK_DELIVERY_DEAD",
            )
        )
    ).scalar_one_or_none()
    assert dead_notif is not None

    dead_audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid,
                AuditLog.action == "OUTBOUND_WEBHOOK_DEAD",
            )
        )
    ).scalar_one_or_none()
    assert dead_audit is not None

    # Replay once receiver recovers
    replayed = await OutboundWebhookService.replay_delivery(
        db_session,
        tenant_id=tid,
        delivery_id=fail_del_id,
        transport=httpx.MockTransport(lambda req: httpx.Response(202, text="Accepted")),
        actor_id=tenant_a["user"].id,
    )
    assert replayed.status == "DELIVERED"
    assert replayed.response_status_code == 202

    # Rotate signing secret
    rot_res = await client.post(f"/api/v1/webhooks/endpoints/{ep_id}/rotate-secret", headers=headers)
    assert rot_res.status_code == 200
    assert rot_res.json()["signing_secret"] != signing_secret

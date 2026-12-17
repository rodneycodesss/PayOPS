"""
Phase 8 tests:
- Native health telemetry and anomaly/fraud signal scanner (`monitoring.anomaly_check`)
  covering duplicate payment bursts, abnormal transaction spikes, failed webhook spikes,
  and queue dead-letter backlogs with idempotent alert persistence.
- Hardening checks on malformed inbound webhook JSON, security response headers,
  and strict cross-tenant isolation of health alerts.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.models.audit import AuditLog
from app.models.automation import Job
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.webhook import WebhookEvent
from app.services.monitoring_service import MonitoringService


@pytest.mark.asyncio
async def test_monitoring_anomaly_detection_signals_idempotency_and_isolation(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    tid_a = tenant_a["tenant"].id
    headers_a = tenant_a["headers"]
    now = datetime.now(timezone.utc)

    # 1. Seed 4 normal trailing historical baseline payments (~KES 10,000 each)
    for i in range(4):
        db_session.add(
            Payment(
                tenant_id=tid_a,
                provider="BANK",
                provider_reference=f"BASE-TX-{i}",
                status="SUCCEEDED",
                amount=Decimal("10000.00"),
                allocated_amount=Decimal("10000.00"),
                unallocated_amount=Decimal("0.00"),
                currency="KES",
                sender_phone=f"25470000010{i}",
                payment_date=now - timedelta(days=10 + i),
            )
        )

    # 2. Seed duplicate burst: 3 identical-amount payments from same phone within 5 minutes
    for j in range(3):
        db_session.add(
            Payment(
                tenant_id=tid_a,
                provider="DARAJA",
                provider_reference=f"BURST-TX-{j}",
                status="SUCCEEDED",
                amount=Decimal("2500.00"),
                allocated_amount=Decimal("0.00"),
                unallocated_amount=Decimal("2500.00"),
                currency="KES",
                sender_phone="254712999888",
                payment_date=now - timedelta(minutes=2 + j),
            )
        )

    # 3. Seed abnormal amount spike (KES 250,000 vs KES 10,000 baseline average)
    db_session.add(
        Payment(
            tenant_id=tid_a,
            provider="BANK",
            provider_reference="SPIKE-TX-250K",
            status="SUCCEEDED",
            amount=Decimal("250000.00"),
            allocated_amount=Decimal("0.00"),
            unallocated_amount=Decimal("250000.00"),
            currency="KES",
            sender_phone="254799111222",
            payment_date=now - timedelta(minutes=10),
        )
    )

    # 4. Seed 3 failed inbound webhook events & 1 DEAD automation job
    for k in range(3):
        db_session.add(
            WebhookEvent(
                tenant_id=tid_a,
                provider="TUMA",
                event_type="STK_CALLBACK",
                raw_payload="{}",
                processed=False,
                processing_error=f"Simulated signature error #{k}",
            )
        )

    db_session.add(
        Job(
            tenant_id=tid_a,
            job_type="reconciliation.run",
            payload={},
            status="DEAD",
            attempts=5,
            max_attempts=5,
            last_error="Exhausted retries",
            run_at=now - timedelta(hours=1),
        )
    )
    await db_session.commit()

    # Run native monitoring.anomaly_check job via QueueService
    job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="monitoring.anomaly_check",
        payload={},
        tenant_id=tid_a,
    )
    tick = await JobQueueService.tick(db=db_session, trigger_source="CRON_TEST", tenant_id=tid_a)
    assert tick["succeeded"] >= 1
    await db_session.refresh(job)
    assert job.last_result["signals_detected"] == 4
    assert job.last_result["alerts_emitted"] == 4

    # Repeat scan same day is strictly idempotent (0 new duplicate notifications!)
    second_scan = await client.post("/api/v1/automations/health-alerts/scan", headers=headers_a)
    assert second_scan.status_code == 200
    assert second_scan.json()["signals_detected"] == 4
    assert second_scan.json()["alerts_emitted"] == 0

    # Health & Alerts API reflects degraded health and all 4 alerts
    health_res = await client.get("/api/v1/automations/health-alerts", headers=headers_a)
    assert health_res.status_code == 200
    hdata = health_res.json()
    assert hdata["status"] == "degraded"
    assert hdata["database"]["connected"] is True
    assert hdata["queue"]["dead_letter"] == 1
    assert hdata["webhooks_24h"]["inbound_errors"] == 3
    signal_types = {a["event_type"] for a in hdata["alerts"]}
    assert signal_types == {
        "ANOMALY_DUPLICATE_BURST",
        "ANOMALY_AMOUNT_SPIKE",
        "ANOMALY_WEBHOOK_FAILURE_SPIKE",
        "ANOMALY_AUTOMATION_QUEUE_BACKLOG",
    }

    # Audit log persisted SECURITY_ANOMALY_DETECTED entries
    audits = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid_a,
                AuditLog.action == "SECURITY_ANOMALY_DETECTED",
            )
        )
    ).scalars().all()
    assert len(audits) == 4

    # Tenant B remains healthy and isolated with 0 alerts
    b_health = await client.get("/api/v1/automations/health-alerts", headers=tenant_b["headers"])
    assert b_health.status_code == 200
    assert b_health.json()["status"] == "healthy"
    assert len(b_health.json()["alerts"]) == 0


@pytest.mark.asyncio
async def test_security_hardening_malformed_callback_and_headers(
    db_session: AsyncSession,
    client: AsyncClient,
):
    # Malformed webhook JSON must capture raw payload first and return clean 400 (never 500 tracebacks)
    bad_res = await client.post(
        "/api/v1/payments/tuma/callback",
        content="{broken_json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_res.status_code == 400
    assert bad_res.headers.get("x-content-type-options") == "nosniff"
    assert bad_res.headers.get("x-frame-options") == "DENY"
    assert "geolocation=()" in bad_res.headers.get("permissions-policy", "")

    raw_row = (
        await db_session.execute(
            select(WebhookEvent).where(WebhookEvent.provider == "TUMA")
        )
    ).scalar_one_or_none()
    assert raw_row is not None
    assert raw_row.raw_payload == "{broken_json"

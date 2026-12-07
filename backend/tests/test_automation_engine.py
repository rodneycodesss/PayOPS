import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time
import pytest
from httpx import AsyncClient
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.internal_jobs import reset_cron_rate_limiter
from app.automation.cron_utils import ensure_utc
from app.automation.queue_service import JobQueueService
from app.automation.registry import JobExecutionContext, job_registry
from app.core.config import settings
from app.core.database import Base
from app.models.audit import AuditLog
from app.models.automation import AutomationRule, Job, JobRun, ScheduledTask


class _FlakyPayload(BaseModel):
    should_fail: bool = True
    note: str = "test"


@pytest.mark.asyncio
async def test_job_enqueue_idempotency_and_typed_validation(
    db_session: AsyncSession,
    tenant_a: dict,
    tenant_b: dict,
):
    """
    Verifies typed payload validation on enqueue and per-tenant idempotency key deduplication.
    """
    tid_a = tenant_a["tenant"].id
    tid_b = tenant_b["tenant"].id

    # Invalid job_type must fail
    with pytest.raises(ValueError):
        await JobQueueService.enqueue_job(
            db=db_session,
            job_type="nonexistent.job",
            tenant_id=tid_a,
        )

    # Invalid typed payload must fail
    with pytest.raises(Exception):
        await JobQueueService.enqueue_job(
            db=db_session,
            job_type="reconciliation.run",
            payload={"date_window_days": 999},  # > le=30
            tenant_id=tid_a,
        )

    # Same tenant + same idempotency key -> deduplicates cleanly
    job1, created1 = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="system.heartbeat",
        payload={"source": "unit-test"},
        tenant_id=tid_a,
        idempotency_key="daily-check-2026-12-07",
    )
    job2, created2 = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="system.heartbeat",
        payload={"source": "unit-test"},
        tenant_id=tid_a,
        idempotency_key="daily-check-2026-12-07",
    )
    assert created1 is True
    assert created2 is False
    assert job1.id == job2.id

    # Different tenant with same idempotency_key -> isolated scope allowed
    job_b, created_b = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="system.heartbeat",
        payload={"source": "unit-test"},
        tenant_id=tid_b,
        idempotency_key="daily-check-2026-12-07",
    )
    assert created_b is True
    assert job_b.id != job1.id


@pytest.mark.asyncio
async def test_job_retry_exponential_backoff_dead_letter_and_manual_retry(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    """
    Tests exponential backoff retry transitions (QUEUED -> FAILED -> DEAD)
    and admin manual retry recovery (DEAD -> QUEUED -> SUCCEEDED) with audit trail.
    """
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    fail_switch = {"fail": True}

    async def _flaky_handler(ctx: JobExecutionContext, payload: _FlakyPayload):
        if fail_switch["fail"] and payload.should_fail:
            raise RuntimeError("Transient upstream timeout")
        return {"recovered": True, "note": payload.note}

    job_registry.register_handler(
        job_type="test.flaky_job",
        payload_model=_FlakyPayload,
        handler=_flaky_handler,
        description="Test handler for retry & dead-letter verification",
        default_max_attempts=2,
        default_backoff_seconds=10,
        tenant_scoped=True,
    )

    try:
        job, _ = await JobQueueService.enqueue_job(
            db=db_session,
            job_type="test.flaky_job",
            payload={"should_fail": True, "note": "retry-test"},
            tenant_id=tid,
            max_attempts=2,
            backoff_seconds=10,
        )

        # Tick 1 -> fails attempt 1 -> transitions to FAILED with backoff run_at in future
        tick1 = await JobQueueService.tick(db=db_session, trigger_source="CRON_TICK", tenant_id=tid)
        assert tick1["jobs_claimed"] == 1
        assert tick1["failed_retry"] == 1

        await db_session.refresh(job)
        assert job.status == "FAILED"
        assert job.attempts == 1
        assert "Transient upstream timeout" in (job.last_error or "")
        assert ensure_utc(job.run_at) > datetime.now(timezone.utc)

        # Advance run_at into past to allow attempt 2
        job.run_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db_session.commit()

        # Tick 2 -> fails attempt 2 (max_attempts reached) -> transitions to DEAD
        tick2 = await JobQueueService.tick(db=db_session, trigger_source="APSCHEDULER", tenant_id=tid)
        assert tick2["jobs_claimed"] == 1
        assert tick2["dead"] == 1

        await db_session.refresh(job)
        assert job.status == "DEAD"
        assert job.attempts == 2

        # Dead-letter audit log created
        audit_dead = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == tid,
                    AuditLog.action == "AUTOMATION_JOB_DEAD",
                    AuditLog.resource_id == job.id,
                )
            )
        ).scalar_one_or_none()
        assert audit_dead is not None

        # Handler recovers before admin manual retry
        fail_switch["fail"] = False

        retry_res = await client.post(
            f"/api/v1/automations/native-jobs/{job.id}/retry",
            headers=headers,
            json={"run_now": True},
        )
        assert retry_res.status_code == 200, retry_res.text
        retried_job = retry_res.json()["job"]
        assert retried_job["status"] == "SUCCEEDED"
        assert retried_job["attempts"] == 3
        assert retried_job["last_result"]["recovered"] is True

        # Check JobRun attempt history via detail endpoint
        detail_res = await client.get(
            f"/api/v1/automations/native-jobs/{job.id}",
            headers=headers,
        )
        assert detail_res.status_code == 200
        runs = detail_res.json()["runs"]
        assert len(runs) == 3
        assert [r["status"] for r in runs] == ["SUCCEEDED", "DEAD", "FAILED"]
    finally:
        job_registry._specs.pop("test.flaky_job", None)


@pytest.mark.asyncio
async def test_expired_lease_recovery(db_session: AsyncSession, tenant_a: dict):
    """
    Verifies crashed RUNNING jobs whose locked_until lease expired are reclaimed safely,
    and jobs already at max_attempts move cleanly to DEAD without exceeding max_attempts.
    """
    tid = tenant_a["tenant"].id
    past = datetime.now(timezone.utc) - timedelta(minutes=10)

    reclaimable_job = Job(
        tenant_id=tid,
        job_type="system.heartbeat",
        payload={"source": "lease-recovery"},
        status="RUNNING",
        attempts=1,
        max_attempts=3,
        run_at=past,
        locked_until=past,
        locked_by="dead-worker-1",
    )
    exhausted_job = Job(
        tenant_id=tid,
        job_type="system.heartbeat",
        payload={"source": "lease-exhausted"},
        status="RUNNING",
        attempts=3,
        max_attempts=3,
        run_at=past,
        locked_until=past,
        locked_by="dead-worker-2",
    )
    db_session.add_all([reclaimable_job, exhausted_job])
    await db_session.commit()

    summary = await JobQueueService.tick(db=db_session, trigger_source="CRON_TICK", tenant_id=tid)
    assert summary["succeeded"] == 1
    assert summary["dead"] == 1

    await db_session.refresh(reclaimable_job)
    await db_session.refresh(exhausted_job)
    assert reclaimable_job.status == "SUCCEEDED"
    assert reclaimable_job.attempts == 2
    assert exhausted_job.status == "DEAD"
    assert exhausted_job.attempts == 3


@pytest.mark.asyncio
async def test_concurrent_workers_claim_disjoint_jobs(tmp_path):
    """
    Simulates two concurrent worker loops claiming from the same database simultaneously
    and verifies zero duplicate job claims.
    """
    db_file = tmp_path / "concurrent_jobs.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as seed_db:
        for idx in range(6):
            await JobQueueService.enqueue_job(
                db=seed_db,
                job_type="system.heartbeat",
                payload={"source": f"worker-{idx}"},
                tenant_id=None,
                commit=False,
            )
        await seed_db.commit()

    async def worker_claim(name: str):
        async with session_factory() as w_db:
            ids, _ = await JobQueueService.claim_due_jobs(
                db=w_db,
                worker_id=name,
                trigger_source="CRON_TICK",
                batch_size=4,
            )
            return ids

    res_a, res_b = await asyncio.gather(worker_claim("worker-a"), worker_claim("worker-b"))
    set_a, set_b = set(res_a), set(res_b)
    assert set_a.isdisjoint(set_b), f"Double-claimed jobs detected: {set_a & set_b}"
    assert len(set_a | set_b) == 6

    await engine.dispose()


@pytest.mark.asyncio
async def test_scheduled_task_dispatch_and_admin_isolation(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    """
    Verifies cron ScheduledTask idempotent dispatching across simultaneous ticks
    and strict tenant isolation on Admin Job View APIs.
    """
    tid_a = tenant_a["tenant"].id
    past = datetime.now(timezone.utc) - timedelta(minutes=2)

    sched = ScheduledTask(
        tenant_id=tid_a,
        scope_key=tid_a,
        task_key="test_heartbeat_sched",
        name="Heartbeat Test Schedule",
        job_type="system.heartbeat",
        cron_expression="*/5 * * * *",
        timezone="Africa/Nairobi",
        payload={"source": "cron-schedule"},
        is_active=True,
        next_run_at=past,
    )
    db_session.add(sched)
    await db_session.commit()

    # Two overlapping triggers: first dispatches 1 job & runs it; second sees updated next_run_at
    t1 = await JobQueueService.tick(db=db_session, trigger_source="CRON_TICK", tenant_id=tid_a)
    t2 = await JobQueueService.tick(db=db_session, trigger_source="APSCHEDULER", tenant_id=tid_a)

    assert t1["schedules_dispatched"] == 1
    assert t1["succeeded"] == 1
    assert t2["schedules_dispatched"] == 0
    assert t2["jobs_claimed"] == 0

    await db_session.refresh(sched)
    assert ensure_utc(sched.next_run_at) > datetime.now(timezone.utc)
    assert sched.last_job_id is not None

    # Tenant A sees the job in Admin summary & list; Tenant B cannot see or retry it
    list_a = await client.get("/api/v1/automations/native-jobs", headers=tenant_a["headers"])
    assert list_a.status_code == 200
    assert any(j["id"] == sched.last_job_id for j in list_a.json())

    cross_detail = await client.get(
        f"/api/v1/automations/native-jobs/{sched.last_job_id}",
        headers=tenant_b["headers"],
    )
    assert cross_detail.status_code == 404

    cross_retry = await client.post(
        f"/api/v1/automations/native-jobs/{sched.last_job_id}/retry",
        headers=tenant_b["headers"],
    )
    assert cross_retry.status_code == 404

    # Check summary metrics endpoint for Tenant A
    sum_res = await client.get("/api/v1/automations/summary", headers=tenant_a["headers"])
    assert sum_res.status_code == 200
    assert sum_res.json()["succeeded"] >= 1


@pytest.mark.asyncio
async def test_internal_tick_endpoint_auth_hmac_ip_and_rate_limit(
    client: AsyncClient,
    monkeypatch,
):
    """
    Verifies security controls on POST /internal/jobs/tick:
    - Fails closed when secret missing/invalid
    - Accepts valid X-Cron-Secret or valid HMAC-SHA256 signature
    - Enforces optional IP allowlist
    - Enforces per-IP rate limiting (429)
    """
    reset_cron_rate_limiter()
    secret = "super-secret-host-africa-cron-token-2026"
    monkeypatch.setattr(settings, "INTERNAL_CRON_SECRET", secret)
    monkeypatch.setattr(settings, "INTERNAL_CRON_ALLOWED_IPS", "")
    monkeypatch.setattr(settings, "INTERNAL_CRON_RATE_LIMIT_PER_MIN", 3)

    # 1. Unauthenticated -> 401
    unauth = await client.post("/internal/jobs/tick")
    assert unauth.status_code == 401

    # 2. Invalid secret -> 401
    bad_secret = await client.post("/internal/jobs/tick", headers={"X-Cron-Secret": "wrong-token"})
    assert bad_secret.status_code == 401

    # 3. Valid X-Cron-Secret -> 200
    ok_secret = await client.post("/internal/jobs/tick", headers={"X-Cron-Secret": secret})
    assert ok_secret.status_code == 200
    assert ok_secret.json()["trigger_source"] == "CRON_TICK"

    # 4. Valid HMAC-SHA256 signed request -> 200
    ts = str(int(time.time()))
    raw_body = json.dumps({"batch_size": 5}).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    ok_hmac = await client.post(
        "/internal/jobs/tick",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Cron-Timestamp": ts,
            "X-Cron-Signature": f"sha256={sig}",
        },
    )
    assert ok_hmac.status_code == 200

    # 5. Stale HMAC timestamp -> 401
    old_ts = str(int(time.time()) - 9999)
    old_sig = hmac.new(secret.encode("utf-8"), f"{old_ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    stale_hmac = await client.post(
        "/internal/jobs/tick",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Cron-Timestamp": old_ts,
            "X-Cron-Signature": f"sha256={old_sig}",
        },
    )
    assert stale_hmac.status_code == 401

    # 6. 3rd valid request hits rate limit cap -> allowed; 4th -> 429
    ok_third = await client.post("/internal/jobs/tick", headers={"X-Cron-Secret": secret})
    assert ok_third.status_code == 200

    rate_limited = await client.post("/internal/jobs/tick", headers={"X-Cron-Secret": secret})
    assert rate_limited.status_code == 429

    # 7. IP allowlist enforcement -> 403 when client IP not in CIDR
    reset_cron_rate_limiter()
    monkeypatch.setattr(settings, "INTERNAL_CRON_ALLOWED_IPS", "10.99.0.0/16")
    blocked_ip = await client.post(
        "/internal/jobs/tick",
        headers={"X-Cron-Secret": secret, "X-Forwarded-For": "192.168.1.50"},
    )
    assert blocked_ip.status_code == 403

    allowed_ip = await client.post(
        "/internal/jobs/tick",
        headers={"X-Cron-Secret": secret, "X-Forwarded-For": "10.99.4.12"},
    )
    assert allowed_ip.status_code == 200

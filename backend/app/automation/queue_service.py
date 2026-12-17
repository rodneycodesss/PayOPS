import logging
import os
import socket
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import compute_next_run, ensure_utc
from app.automation.registry import JobExecutionContext, get_structured_logger, job_registry, log_structured
from app.core.config import settings
from app.models.automation import AutomationRule, Job, JobRun, ScheduledTask
from app.services.audit_service import AuditService


DEFAULT_TENANT_RULES: List[Dict[str, Any]] = [
    {
        "rule_key": "auto_reconciliation",
        "name": "Automatic Payment Reconciliation",
        "description": "Runs 5-tier deterministic matching pipeline between incoming payments and open invoices.",
        "job_type": "reconciliation.run",
        "is_enabled": True,
        "config_json": {"date_window_days": 3, "auto_match_threshold": 0.90, "cron": "*/15 * * * *"},
    },
    {
        "rule_key": "tuma_pending_sweep",
        "name": "Pending Checkout Sweep & Status Sync",
        "description": "Sweeps stale STK Push checkouts older than 5 minutes into awaiting confirmation.",
        "job_type": "tuma.sweep_pending",
        "is_enabled": True,
        "config_json": {"timeout_minutes": 5, "cron": "*/5 * * * *"},
    },
    {
        "rule_key": "tuma_status_poll",
        "name": "Tuma Pending Transaction Status Polling",
        "description": "Polls Tuma status lookup API for unconfirmed STK checkouts to recover missed webhooks.",
        "job_type": "tuma.poll_pending",
        "is_enabled": True,
        "config_json": {"min_age_seconds": 60, "max_age_hours": 24, "cron": "*/2 * * * *"},
    },
    {
        "rule_key": "exception_digest",
        "name": "Unmatched Reconciliation Exception Digest",
        "description": "Scans open reconciliation exceptions and posts operator alerts.",
        "job_type": "reconciliation.exception_digest",
        "is_enabled": True,
        "config_json": {"cron": "0 8 * * *"},
    },
    {
        "rule_key": "system_heartbeat",
        "name": "Workspace Automation Heartbeat",
        "description": "Verifies queue health and database connectivity on schedule.",
        "job_type": "system.heartbeat",
        "is_enabled": True,
        "config_json": {"cron": "0 * * * *"},
    },
    {
        "rule_key": "eod_settlement_recon",
        "name": "End-of-Day Settlement & Drift Check",
        "description": "Reconciles Tuma cleared collections vs general ledger vs bank statement credits daily.",
        "job_type": "reconciliation.eod_settlement",
        "is_enabled": True,
        "config_json": {"cron": "0 22 * * *"},
    },
    {
        "rule_key": "payment_reminders",
        "name": "Payment Reminders & Overdue Follow-Ups",
        "description": "Sends upcoming due-date reminders and overdue notices via Email (always) and SMS (paid plans).",
        "job_type": "notifications.payment_reminders",
        "is_enabled": True,
        "config_json": {
            "days_before_due": [3, 1],
            "overdue_cadence_days": [1, 7, 14, 30],
            "send_sms_on_paid_plan": True,
            "cron": "0 8 * * *",
        },
    },
    {
        "rule_key": "trial_lifecycle",
        "name": "Free Trial Usage & Expiry Guard",
        "description": "Checks 14-day / KSh 80,000 trial caps, emails warnings, and restricts expired trials.",
        "job_type": "trial.lifecycle_check",
        "is_enabled": True,
        "config_json": {"warning_volume_ratio": 0.80, "warning_days_left": 3, "cron": "0 */6 * * *"},
    },
    {
        "rule_key": "tuma_provision_retries",
        "name": "Tuma Child Provisioning Auto-Retry",
        "description": "Automatically retries transient Tuma child-account onboarding failures.",
        "job_type": "tuma.provision_retries",
        "is_enabled": True,
        "config_json": {"cron": "*/5 * * * *"},
    },
    {
        "rule_key": "billing_usage_metering",
        "name": "Subscription Volume Metering & Renewals",
        "description": "Evaluates Starter/paid plan monthly volume & SMS thresholds and creates renewal invoices.",
        "job_type": "billing.metering_check",
        "is_enabled": True,
        "config_json": {"cron": "0 */4 * * *"},
    },
    {
        "rule_key": "billing_dunning",
        "name": "Subscription Dunning & Grace Enforcement",
        "description": "Progresses failed subscription invoices through dunning notices and restricts overdue accounts.",
        "job_type": "billing.dunning_check",
        "is_enabled": True,
        "config_json": {"cron": "0 9 * * *"},
    },
    {
        "rule_key": "etims_submission_queue",
        "name": "KRA eTIMS Submission Queue",
        "description": "Queues issued invoices for Manual Review tracking or configured OSCU/VSCU dispatch.",
        "job_type": "etims.submit_queue",
        "is_enabled": True,
        "config_json": {"cron": "*/15 * * * *"},
    },
    {
        "rule_key": "scheduled_reports_dispatch",
        "name": "Scheduled Financial Reports (WF12)",
        "description": "Generates and emails configured daily, weekly, and monthly PDF/CSV reports.",
        "job_type": "reports.dispatch_scheduled",
        "is_enabled": True,
        "config_json": {"cron": "0 * * * *"},
    },
    {
        "rule_key": "outbound_webhooks_retry",
        "name": "Outbound Tenant Webhook Retry Sweep",
        "description": "Retries failed signed webhook deliveries with exponential backoff.",
        "job_type": "webhooks.retry_sweep",
        "is_enabled": True,
        "config_json": {"cron": "*/2 * * * *"},
    },
    {
        "rule_key": "monitoring_anomaly_check",
        "name": "Anomaly & Fraud Signal Scanner",
        "description": "Detects duplicate bursts, unusual amount spikes, failed webhook spikes, and dead-letter backlogs.",
        "job_type": "monitoring.anomaly_check",
        "is_enabled": True,
        "config_json": {
            "duplicate_burst_count": 3,
            "duplicate_burst_minutes": 15,
            "spike_multiplier": 3.0,
            "spike_min_amount_kes": 100000.0,
            "webhook_failure_threshold": 3,
            "backlog_minutes": 15,
            "cron": "*/30 * * * *",
        },
    },
]

DEFAULT_TENANT_SCHEDULES: List[Dict[str, Any]] = [
    {
        "task_key": "reconciliation_periodic",
        "name": "Auto-Match Payments & Invoices",
        "description": "Runs deterministic payment-to-invoice matching every 15 minutes.",
        "job_type": "reconciliation.run",
        "cron_expression": "*/15 * * * *",
        "payload": {"date_window_days": 3, "run_type": "AUTOMATIC"},
        "is_active": True,
    },
    {
        "task_key": "tuma_stale_sweep",
        "name": "Sweep Stale STK Push Checkouts",
        "description": "Moves unconfirmed STK checkouts older than 5 minutes to awaiting confirmation.",
        "job_type": "tuma.sweep_pending",
        "cron_expression": "*/5 * * * *",
        "payload": {"timeout_minutes": 5},
        "is_active": True,
    },
    {
        "task_key": "tuma_status_poll",
        "name": "Poll Pending Tuma Transactions",
        "description": "Polls Tuma transaction-status API for pending checkouts missing webhooks.",
        "job_type": "tuma.poll_pending",
        "cron_expression": "*/2 * * * *",
        "payload": {"min_age_seconds": 60, "max_age_hours": 24},
        "is_active": True,
    },
    {
        "task_key": "reconciliation_exception_digest",
        "name": "Daily Unmatched Exception Digest",
        "description": "Generates daily digest of unresolved reconciliation exceptions at 08:00 EAT.",
        "job_type": "reconciliation.exception_digest",
        "cron_expression": "0 8 * * *",
        "payload": {},
        "is_active": True,
    },
    {
        "task_key": "reconciliation_eod_settlement",
        "name": "End-of-Day Settlement & Drift Check",
        "description": "Compares daily Tuma settlement vs GL clearing accounts vs bank CSV credits.",
        "job_type": "reconciliation.eod_settlement",
        "cron_expression": "0 22 * * *",
        "payload": {},
        "is_active": True,
    },
    {
        "task_key": "payment_reminders_daily",
        "name": "Daily Payment Reminders & Overdue Notices",
        "description": "Sends pre-due and overdue invoice reminders on tenant-configured cadence.",
        "job_type": "notifications.payment_reminders",
        "cron_expression": "0 8 * * *",
        "payload": {},
        "is_active": True,
    },
    {
        "task_key": "trial_lifecycle_monitor",
        "name": "Free Trial Usage & Expiry Evaluation",
        "description": "Evaluates 14-day / KSh 80,000 free trial limits, warning emails, and auto-restriction.",
        "job_type": "trial.lifecycle_check",
        "cron_expression": "0 */6 * * *",
        "payload": {"check_warnings": True},
        "is_active": True,
    },
    {
        "task_key": "tuma_provisioning_retry_sweep",
        "name": "Tuma Child Provisioning Auto-Retry",
        "description": "Sweeps stuck or RETRYING Tuma child-business provisioning jobs every 5 minutes.",
        "job_type": "tuma.provision_retries",
        "cron_expression": "*/5 * * * *",
        "payload": {"scope": "due"},
        "is_active": True,
    },
    {
        "task_key": "billing_metering_and_renewals",
        "name": "Subscription Volume Metering & Upgrade Prompts",
        "description": "Evaluates paid plan monthly volume & SMS thresholds and generates due renewal invoices.",
        "job_type": "billing.metering_check",
        "cron_expression": "0 */4 * * *",
        "payload": {"evaluate_prompts": True, "generate_renewals": True},
        "is_active": True,
    },
    {
        "task_key": "billing_dunning_daily",
        "name": "Subscription Dunning Check",
        "description": "Sends dunning reminders for failed subscription payments and enforces overdue suspension.",
        "job_type": "billing.dunning_check",
        "cron_expression": "0 9 * * *",
        "payload": {},
        "is_active": True,
    },
    {
        "task_key": "etims_queue_periodic",
        "name": "KRA eTIMS Submission Queue",
        "description": "Enqueues issued invoices into manual review tracking or configured OSCU/VSCU transmission.",
        "job_type": "etims.submit_queue",
        "cron_expression": "*/15 * * * *",
        "payload": {"enqueue_eligible": True, "process_pending": True},
        "is_active": True,
    },
    {
        "task_key": "scheduled_reports_hourly",
        "name": "Scheduled Financial Report Dispatch",
        "description": "Evaluates active daily, weekly, and monthly report schedules and emails attachments.",
        "job_type": "reports.dispatch_scheduled",
        "cron_expression": "0 * * * *",
        "payload": {},
        "is_active": True,
    },
    {
        "task_key": "outbound_webhooks_retry_sweep",
        "name": "Outbound Webhook Retry Sweep",
        "description": "Retries due signed outbound tenant webhook deliveries every 2 minutes.",
        "job_type": "webhooks.retry_sweep",
        "cron_expression": "*/2 * * * *",
        "payload": {"limit": 50},
        "is_active": True,
    },
    {
        "task_key": "monitoring_anomaly_scan",
        "name": "Health & Fraud Signal Anomaly Scan",
        "description": "Runs periodic duplicate-burst, amount-spike, webhook-failure, and queue backlog checks.",
        "job_type": "monitoring.anomaly_check",
        "cron_expression": "*/30 * * * *",
        "payload": {},
        "is_active": True,
    },
]


class JobQueueService:
    """
    PostgreSQL-backed durable automation queue with leasing, FOR UPDATE SKIP LOCKED,
    exponential backoff retries, dead-letter handling, and idempotent cron scheduling.
    """

    @staticmethod
    def build_worker_id(trigger_source: str) -> str:
        host = socket.gethostname()[:40]
        return f"{trigger_source.lower()}:{host}:{os.getpid()}"

    @staticmethod
    def _is_postgres(db: AsyncSession) -> bool:
        try:
            bind = db.get_bind()
            return bind is not None and bind.dialect.name == "postgresql"
        except Exception:
            return False

    @classmethod
    async def enqueue_job(
        cls,
        db: AsyncSession,
        job_type: str,
        payload: Optional[Dict[str, Any]] = None,
        tenant_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        priority: int = 100,
        max_attempts: Optional[int] = None,
        backoff_seconds: Optional[int] = None,
        run_at: Optional[datetime] = None,
        scheduled_task_id: Optional[str] = None,
        created_by: Optional[str] = None,
        commit: bool = True,
    ) -> Tuple[Job, bool]:
        """
        Validates payload against the registered job handler and enqueues a durable job.
        Returns (Job, created_new: bool). Idempotent when idempotency_key is supplied.
        """
        spec = job_registry.get(job_type)
        if spec.tenant_scoped and not tenant_id:
            raise ValueError(f"Job '{job_type}' requires a tenant_id.")

        validated_model = spec.payload_model.model_validate(payload or {})
        normalized_payload = validated_model.model_dump(mode="json")

        scope = tenant_id or "__global__"
        clean_idem = idempotency_key.strip() if idempotency_key else None

        if clean_idem:
            existing_stmt = select(Job).where(
                Job.idempotency_scope == scope,
                Job.idempotency_key == clean_idem,
            )
            existing = (await db.execute(existing_stmt)).scalar_one_or_none()
            if existing:
                return existing, False

        job = Job(
            tenant_id=tenant_id,
            job_type=job_type,
            payload=normalized_payload,
            status="QUEUED",
            priority=priority,
            idempotency_scope=scope,
            idempotency_key=clean_idem,
            attempts=0,
            max_attempts=max_attempts if max_attempts is not None else spec.default_max_attempts,
            backoff_seconds=backoff_seconds if backoff_seconds is not None else spec.default_backoff_seconds,
            run_at=ensure_utc(run_at) or datetime.now(timezone.utc),
            scheduled_task_id=scheduled_task_id,
            created_by=created_by,
        )
        db.add(job)

        try:
            if commit:
                await db.commit()
                await db.refresh(job)
            else:
                await db.flush()
            log_structured(
                get_structured_logger(),
                logging.INFO,
                "job_enqueued",
                job_id=job.id,
                job_type=job.job_type,
                tenant_id=job.tenant_id,
                idempotency_key=clean_idem,
                run_at=job.run_at,
            )
            return job, True
        except IntegrityError:
            if commit:
                await db.rollback()
            if clean_idem:
                existing_stmt = select(Job).where(
                    Job.idempotency_scope == scope,
                    Job.idempotency_key == clean_idem,
                )
                existing = (await db.execute(existing_stmt)).scalar_one_or_none()
                if existing:
                    return existing, False
            raise

    @classmethod
    async def dispatch_due_schedules(
        cls,
        db: AsyncSession,
        now_utc: Optional[datetime] = None,
        tenant_id: Optional[str] = None,
    ) -> int:
        """
        Finds active ScheduledTask rows whose next_run_at <= now_utc, enqueues jobs
        idempotently per fire window, and advances next_run_at.
        """
        now_ref = ensure_utc(now_utc) or datetime.now(timezone.utc)
        logger = get_structured_logger()

        stmt = select(ScheduledTask).where(
            ScheduledTask.is_active == True,
            ScheduledTask.next_run_at <= now_ref,
        )
        if tenant_id:
            stmt = stmt.where(ScheduledTask.tenant_id == tenant_id)
        stmt = stmt.order_by(ScheduledTask.next_run_at.asc()).limit(50)

        if cls._is_postgres(db):
            stmt = stmt.with_for_update(skip_locked=True)

        res = await db.execute(stmt)
        due_tasks = list(res.scalars().all())
        if not due_tasks:
            return 0

        dispatched = 0
        for task in due_tasks:
            due_dt = ensure_utc(task.next_run_at) or now_ref
            if due_dt > now_ref:
                continue

            try:
                next_fire = compute_next_run(task.cron_expression, task.timezone, after=now_ref)
            except Exception as exc:
                log_structured(
                    logger,
                    logging.ERROR,
                    "schedule_cron_invalid",
                    schedule_id=task.id,
                    cron=task.cron_expression,
                    error=str(exc),
                )
                task.is_active = False
                continue

            if not cls._is_postgres(db):
                cas_stmt = (
                    update(ScheduledTask)
                    .where(
                        ScheduledTask.id == task.id,
                        ScheduledTask.is_active == True,
                        ScheduledTask.next_run_at == task.next_run_at,
                    )
                    .values(last_run_at=now_ref, next_run_at=next_fire)
                    .execution_options(synchronize_session=False)
                )
                cas_res = await db.execute(cas_stmt)
                if cas_res.rowcount != 1:
                    continue
                task.last_run_at = now_ref
                task.next_run_at = next_fire
            else:
                task.last_run_at = now_ref
                task.next_run_at = next_fire

            # Respect tenant automation_rule toggle if a matching rule exists
            if task.tenant_id:
                rule_stmt = select(AutomationRule).where(
                    AutomationRule.tenant_id == task.tenant_id,
                    AutomationRule.job_type == task.job_type,
                )
                rule = (await db.execute(rule_stmt)).scalar_one_or_none()
                if rule and not rule.is_enabled:
                    continue

            try:
                idem_key = f"sched:{task.id}:{due_dt.strftime('%Y%m%dT%H%M%SZ')}"
                job, created = await cls.enqueue_job(
                    db=db,
                    job_type=task.job_type,
                    payload=task.payload or {},
                    tenant_id=task.tenant_id,
                    idempotency_key=idem_key,
                    scheduled_task_id=task.id,
                    run_at=now_ref,
                    commit=False,
                )
                task.last_job_id = job.id
                if created:
                    dispatched += 1
            except Exception as exc:
                log_structured(
                    logger,
                    logging.ERROR,
                    "schedule_dispatch_error",
                    schedule_id=task.id,
                    job_type=task.job_type,
                    error=str(exc),
                )

        await db.commit()
        return dispatched

    @classmethod
    async def claim_due_jobs(
        cls,
        db: AsyncSession,
        worker_id: str,
        trigger_source: str,
        batch_size: int = 20,
        lease_seconds: Optional[int] = None,
        now_utc: Optional[datetime] = None,
        tenant_id: Optional[str] = None,
    ) -> Tuple[List[str], int]:
        """
        Atomically claims due QUEUED/FAILED jobs and reclaims expired RUNNING leases.
        Returns (claimed_job_ids, dead_on_reclaim_count).
        """
        now_ref = ensure_utc(now_utc) or datetime.now(timezone.utc)
        lease_window = lease_seconds or settings.JOB_LEASE_SECONDS
        lease_until = now_ref + timedelta(seconds=lease_window)
        logger = get_structured_logger()

        due_filter = or_(
            and_(Job.status.in_(["QUEUED", "FAILED"]), Job.run_at <= now_ref),
            and_(
                Job.status == "RUNNING",
                Job.locked_until.is_not(None),
                Job.locked_until <= now_ref,
            ),
        )

        is_pg = cls._is_postgres(db)
        claimed_ids: List[str] = []
        dead_reclaimed = 0
        seen_ids: set[str] = set()
        max_rounds = 1 if is_pg else 4

        for _ in range(max_rounds):
            remaining = batch_size - len(claimed_ids)
            if remaining <= 0:
                break

            stmt = (
                select(Job)
                .where(due_filter)
                .order_by(Job.priority.asc(), Job.run_at.asc())
                .limit(remaining)
            )
            if tenant_id:
                stmt = stmt.where(Job.tenant_id == tenant_id)
            if seen_ids:
                stmt = stmt.where(Job.id.not_in(seen_ids))
            if is_pg:
                stmt = stmt.with_for_update(skip_locked=True)

            candidates = list((await db.execute(stmt)).scalars().all())
            if not candidates:
                break

            round_contended = False
            for candidate in candidates:
                seen_ids.add(candidate.id)
                # Guard expired leases that already exhausted all allowed attempts
                if candidate.status == "RUNNING" and candidate.attempts >= candidate.max_attempts:
                    err_msg = "Job lease expired after reaching max attempts."
                    if is_pg:
                        candidate.status = "DEAD"
                        candidate.locked_until = None
                        candidate.locked_by = None
                        candidate.completed_at = now_ref
                        candidate.last_error = err_msg
                    else:
                        cas_dead = (
                            update(Job)
                            .where(
                                Job.id == candidate.id,
                                Job.status == "RUNNING",
                                Job.locked_until <= now_ref,
                            )
                            .values(
                                status="DEAD",
                                locked_until=None,
                                locked_by=None,
                                completed_at=now_ref,
                                last_error=err_msg,
                            )
                            .execution_options(synchronize_session=False)
                        )
                        if (await db.execute(cas_dead)).rowcount != 1:
                            round_contended = True
                            continue

                    db.add(
                        JobRun(
                            job_id=candidate.id,
                            tenant_id=candidate.tenant_id,
                            attempt_number=candidate.attempts,
                            worker_id=worker_id,
                            trigger_source=trigger_source,
                            status="DEAD",
                            started_at=now_ref,
                            finished_at=now_ref,
                            duration_ms=0,
                            error_message=err_msg,
                        )
                    )
                    await AuditService.log_event(
                        db=db,
                        action="AUTOMATION_JOB_DEAD",
                        resource_type="job",
                        resource_id=candidate.id,
                        tenant_id=candidate.tenant_id,
                        actor_email=worker_id,
                        details={"job_type": candidate.job_type, "attempts": candidate.attempts, "error": err_msg},
                    )
                    dead_reclaimed += 1
                    continue

                if is_pg:
                    candidate.status = "RUNNING"
                    candidate.locked_by = worker_id
                    candidate.locked_until = lease_until
                    candidate.started_at = candidate.started_at or now_ref
                    candidate.attempts = candidate.attempts + 1
                    claimed_ids.append(candidate.id)
                else:
                    cas_claim = (
                        update(Job)
                        .where(
                            Job.id == candidate.id,
                            due_filter,
                        )
                        .values(
                            status="RUNNING",
                            locked_by=worker_id,
                            locked_until=lease_until,
                            started_at=candidate.started_at or now_ref,
                            attempts=candidate.attempts + 1,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    cas_res = await db.execute(cas_claim)
                    if cas_res.rowcount == 1:
                        claimed_ids.append(candidate.id)
                    else:
                        round_contended = True

            await db.commit()
            db.expire_all()
            if not round_contended:
                break

        if claimed_ids:
            log_structured(
                logger,
                logging.INFO,
                "jobs_claimed",
                worker_id=worker_id,
                trigger_source=trigger_source,
                count=len(claimed_ids),
                job_ids=claimed_ids,
            )
        return claimed_ids, dead_reclaimed

    @classmethod
    async def execute_claimed_job(
        cls,
        db: AsyncSession,
        job_id: str,
        worker_id: str,
        trigger_source: str,
    ) -> str:
        """
        Executes a single claimed job inside an isolated transaction boundary,
        recording a JobRun entry and applying exponential backoff or dead-letter transition.
        Returns resulting status: 'SUCCEEDED', 'FAILED' (scheduled retry), or 'DEAD'.
        """
        logger = get_structured_logger()
        job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        if not job:
            return "MISSING"

        start_dt = datetime.now(timezone.utc)
        attempt_no = job.attempts

        job_run = JobRun(
            job_id=job.id,
            tenant_id=job.tenant_id,
            attempt_number=attempt_no,
            worker_id=worker_id,
            trigger_source=trigger_source,
            status="RUNNING",
            started_at=start_dt,
        )
        db.add(job_run)
        await db.commit()
        await db.refresh(job_run)
        run_id = job_run.id

        try:
            spec = job_registry.get(job.job_type)
            validated_payload = spec.payload_model.model_validate(job.payload or {})
            ctx = JobExecutionContext(
                db=db,
                job=job,
                worker_id=worker_id,
                trigger_source=trigger_source,
                logger=logger,
            )
            result_summary = await spec.handler(ctx, validated_payload)

            end_dt = datetime.now(timezone.utc)
            duration_ms = max(0, int((end_dt - start_dt).total_seconds() * 1000))

            job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one()
            job_run = (await db.execute(select(JobRun).where(JobRun.id == run_id))).scalar_one()

            job.status = "SUCCEEDED"
            job.completed_at = end_dt
            job.locked_until = None
            job.locked_by = None
            job.last_error = None
            job.last_result = result_summary

            job_run.status = "SUCCEEDED"
            job_run.finished_at = end_dt
            job_run.duration_ms = duration_ms
            job_run.result_summary = result_summary

            await db.commit()
            log_structured(
                logger,
                logging.INFO,
                "job_succeeded",
                job_id=job.id,
                job_type=job.job_type,
                tenant_id=job.tenant_id,
                attempt=attempt_no,
                duration_ms=duration_ms,
            )
            return "SUCCEEDED"

        except Exception as exc:
            tb_str = traceback.format_exc()[-4000:]
            err_msg = f"{type(exc).__name__}: {str(exc)}"
            await db.rollback()

            end_dt = datetime.now(timezone.utc)
            duration_ms = max(0, int((end_dt - start_dt).total_seconds() * 1000))

            job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one()
            job_run = (await db.execute(select(JobRun).where(JobRun.id == run_id))).scalar_one()

            exhausted = job.attempts >= job.max_attempts
            job.locked_until = None
            job.locked_by = None
            job.last_error = err_msg

            if exhausted:
                job.status = "DEAD"
                job.completed_at = end_dt
                job_run.status = "DEAD"
                await AuditService.log_event(
                    db=db,
                    action="AUTOMATION_JOB_DEAD",
                    resource_type="job",
                    resource_id=job.id,
                    tenant_id=job.tenant_id,
                    actor_email=worker_id,
                    details={
                        "job_type": job.job_type,
                        "attempts": job.attempts,
                        "max_attempts": job.max_attempts,
                        "error": err_msg,
                    },
                )
                final_outcome = "DEAD"
            else:
                delay_seconds = min(3600, max(1, job.backoff_seconds) * (2 ** max(0, job.attempts - 1)))
                job.status = "FAILED"
                job.run_at = end_dt + timedelta(seconds=delay_seconds)
                job_run.status = "FAILED"
                final_outcome = "FAILED"

            job_run.finished_at = end_dt
            job_run.duration_ms = duration_ms
            job_run.error_message = err_msg
            job_run.error_traceback = tb_str

            await db.commit()
            log_structured(
                logger,
                logging.ERROR if exhausted else logging.WARNING,
                "job_dead_lettered" if exhausted else "job_failed_retry_scheduled",
                job_id=job.id,
                job_type=job.job_type,
                tenant_id=job.tenant_id,
                attempt=job.attempts,
                max_attempts=job.max_attempts,
                next_run_at=job.run_at if not exhausted else None,
                error=err_msg,
            )
            return final_outcome

    @classmethod
    async def tick(
        cls,
        db: AsyncSession,
        trigger_source: str = "CRON_TICK",
        worker_id: Optional[str] = None,
        batch_size: Optional[int] = None,
        lease_seconds: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Single unified worker entrypoint invoked by both POST /internal/jobs/tick and APScheduler.
        1. Dispatches due ScheduledTasks into the jobs table.
        2. Claims due QUEUED/FAILED jobs and expired leases safely.
        3. Executes claimed jobs with retry/dead-letter transitions.
        """
        t_start = datetime.now(timezone.utc)
        resolved_worker = worker_id or cls.build_worker_id(trigger_source)
        effective_batch = batch_size or settings.JOB_BATCH_SIZE

        schedules_dispatched = await cls.dispatch_due_schedules(
            db=db, now_utc=t_start, tenant_id=tenant_id
        )
        claimed_ids, dead_reclaimed = await cls.claim_due_jobs(
            db=db,
            worker_id=resolved_worker,
            trigger_source=trigger_source,
            batch_size=effective_batch,
            lease_seconds=lease_seconds,
            now_utc=t_start,
            tenant_id=tenant_id,
        )

        succeeded = 0
        failed_retry = 0
        dead = dead_reclaimed

        for job_id in claimed_ids:
            outcome = await cls.execute_claimed_job(
                db=db,
                job_id=job_id,
                worker_id=resolved_worker,
                trigger_source=trigger_source,
            )
            if outcome == "SUCCEEDED":
                succeeded += 1
            elif outcome == "FAILED":
                failed_retry += 1
            elif outcome == "DEAD":
                dead += 1

        duration_ms = max(0, int((datetime.now(timezone.utc) - t_start).total_seconds() * 1000))
        return {
            "worker_id": resolved_worker,
            "trigger_source": trigger_source,
            "schedules_dispatched": schedules_dispatched,
            "jobs_claimed": len(claimed_ids),
            "succeeded": succeeded,
            "failed_retry": failed_retry,
            "dead": dead,
            "duration_ms": duration_ms,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @classmethod
    async def retry_job(
        cls,
        db: AsyncSession,
        tenant_id: str,
        job_id: str,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Job:
        """
        Re-queues a FAILED or DEAD job for immediate execution by a tenant administrator.
        Enforces strict tenant ownership.
        """
        stmt = select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id)
        job = (await db.execute(stmt)).scalar_one_or_none()
        if not job:
            raise LookupError(f"Job '{job_id}' not found for this organization.")

        if job.status not in ("FAILED", "DEAD"):
            raise ValueError(f"Only FAILED or DEAD jobs can be manually retried (current status: {job.status}).")

        now_utc = datetime.now(timezone.utc)
        job.status = "QUEUED"
        job.run_at = now_utc
        job.locked_until = None
        job.locked_by = None
        job.completed_at = None
        if job.attempts >= job.max_attempts:
            job.max_attempts = job.attempts + 1

        await AuditService.log_event(
            db=db,
            action="AUTOMATION_JOB_MANUAL_RETRY",
            resource_type="job",
            resource_id=job.id,
            tenant_id=tenant_id,
            actor_id=actor_user_id,
            actor_email=actor_email or "admin",
            details={
                "job_type": job.job_type,
                "previous_attempts": job.attempts,
                "new_max_attempts": job.max_attempts,
            },
        )
        await db.commit()
        await db.refresh(job)
        return job

    @classmethod
    async def get_queue_summary(cls, db: AsyncSession, tenant_id: str) -> Dict[str, Any]:
        """Computes tenant-scoped job queue & automation health metrics."""
        counts_stmt = (
            select(Job.status, func.count(Job.id))
            .where(Job.tenant_id == tenant_id)
            .group_by(Job.status)
        )
        rows = (await db.execute(counts_stmt)).all()
        counts = {"QUEUED": 0, "RUNNING": 0, "SUCCEEDED": 0, "FAILED": 0, "DEAD": 0}
        for st, cnt in rows:
            counts[st] = cnt

        sched_active_stmt = select(func.count(ScheduledTask.id)).where(
            ScheduledTask.tenant_id == tenant_id,
            ScheduledTask.is_active == True,
        )
        active_schedules = (await db.execute(sched_active_stmt)).scalar() or 0

        rules_enabled_stmt = select(func.count(AutomationRule.id)).where(
            AutomationRule.tenant_id == tenant_id,
            AutomationRule.is_enabled == True,
        )
        enabled_rules = (await db.execute(rules_enabled_stmt)).scalar() or 0

        last_run_stmt = (
            select(JobRun)
            .where(JobRun.tenant_id == tenant_id)
            .order_by(JobRun.started_at.desc())
            .limit(1)
        )
        last_run = (await db.execute(last_run_stmt)).scalar_one_or_none()

        return {
            "queued": counts["QUEUED"],
            "running": counts["RUNNING"],
            "succeeded": counts["SUCCEEDED"],
            "failed": counts["FAILED"],
            "dead": counts["DEAD"],
            "total_jobs": sum(counts.values()),
            "active_schedules": active_schedules,
            "enabled_rules": enabled_rules,
            "last_run_at": last_run.started_at.isoformat() if last_run and last_run.started_at else None,
            "last_run_status": last_run.status if last_run else None,
        }

    @classmethod
    async def ensure_tenant_defaults(
        cls, db: AsyncSession, tenant_id: str, commit: bool = True
    ) -> None:
        """
        Idempotently seeds default automation_rules and scheduled_tasks for a tenant
        without duplicating existing definitions.
        """
        existing_rules = {
            r.rule_key
            for r in (
                await db.execute(
                    select(AutomationRule).where(AutomationRule.tenant_id == tenant_id)
                )
            ).scalars().all()
        }
        for rule_def in DEFAULT_TENANT_RULES:
            if rule_def["rule_key"] not in existing_rules:
                db.add(
                    AutomationRule(
                        tenant_id=tenant_id,
                        rule_key=rule_def["rule_key"],
                        name=rule_def["name"],
                        description=rule_def["description"],
                        job_type=rule_def["job_type"],
                        is_enabled=rule_def["is_enabled"],
                        config_json=dict(rule_def["config_json"]),
                    )
                )

        existing_tasks = {
            t.task_key
            for t in (
                await db.execute(
                    select(ScheduledTask).where(ScheduledTask.scope_key == tenant_id)
                )
            ).scalars().all()
        }
        now_utc = datetime.now(timezone.utc)
        for sched_def in DEFAULT_TENANT_SCHEDULES:
            if sched_def["task_key"] not in existing_tasks:
                next_fire = compute_next_run(
                    sched_def["cron_expression"],
                    settings.AUTOMATION_DEFAULT_TIMEZONE,
                    after=now_utc,
                )
                db.add(
                    ScheduledTask(
                        tenant_id=tenant_id,
                        scope_key=tenant_id,
                        task_key=sched_def["task_key"],
                        name=sched_def["name"],
                        description=sched_def["description"],
                        job_type=sched_def["job_type"],
                        cron_expression=sched_def["cron_expression"],
                        timezone=settings.AUTOMATION_DEFAULT_TIMEZONE,
                        payload=dict(sched_def["payload"]),
                        is_active=sched_def["is_active"],
                        next_run_at=next_fire,
                    )
                )

        if commit:
            await db.commit()
        else:
            await db.flush()

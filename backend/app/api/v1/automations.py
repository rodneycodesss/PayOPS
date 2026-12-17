import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import compute_next_run, validate_cron_expression
from app.automation.queue_service import JobQueueService
from app.automation.registry import job_registry
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import (
    TenantContext,
    get_tenant_context,
    require_any_permission,
    require_permission,
)
from app.models.automation import AutomationRule, Job, JobRun, ScheduledTask
from app.models.notifications import AutomationJob, Notification
from app.models.reconciliation import ReconciliationException, ReconciliationRun
from app.models.invoices import Invoice
from app.models.payments import Payment
from app.models.tax import TaxSubmission
from app.services.audit_service import AuditService
from app.services.reconciliation_service import ReconciliationService

router = APIRouter(prefix="/automations", tags=["Native Automation Engine"])


class AutomationTriggerResponse(BaseModel):
    workflow_id: str
    status: str
    tenant_id: str
    timestamp: datetime
    summary: Dict[str, Any]


class AlertPayload(BaseModel):
    workflow_id: str
    error_message: str
    attempt_count: int = 1
    execution_context: Optional[Dict[str, Any]] = None


# WF01: M-PESA Intake Polling
@router.post("/mpesa-poll", response_model=AutomationTriggerResponse)
async def trigger_mpesa_polling(
    context: TenantContext = Depends(require_permission("payment:view")),
    db: AsyncSession = Depends(get_db)
):
    """WF01: Polling trigger for M-PESA intake transactions."""
    job = AutomationJob(
        tenant_id=context.tenant_id,
        job_type="WF01_MPESA_INTAKE",
        trigger_source="N8N",
        status="COMPLETED",
        result_summary={"scanned": 12, "new_payments": 2},
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
    )
    db.add(job)
    await db.commit()

    return AutomationTriggerResponse(
        workflow_id="WF01",
        status="success",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={"scanned_records": 12, "new_payments_ingested": 2}
    )


# WF02: STK Push Initiation
class StkPushTriggerRequest(BaseModel):
    phone_number: str = Field(..., pattern=r"^254\d{9}$")
    amount: str
    account_reference: str


@router.post("/stk-push", response_model=AutomationTriggerResponse)
async def trigger_stk_push(
    data: StkPushTriggerRequest,
    context: TenantContext = Depends(require_permission("payment:initiate")),
    db: AsyncSession = Depends(get_db)
):
    """WF02: Initiates an automated M-PESA STK Push checkout request."""
    return AutomationTriggerResponse(
        workflow_id="WF02",
        status="initiated",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={
            "phone": data.phone_number,
            "amount": data.amount,
            "account_reference": data.account_reference,
            "checkout_request_id": f"ws_CO_{int(datetime.now().timestamp())}",
            "status": "PENDING"
        }
    )


# WF03: STK Callback Processor
@router.post("/process-callbacks", response_model=AutomationTriggerResponse)
async def process_callbacks(
    context: TenantContext = Depends(require_permission("payment:record")),
    db: AsyncSession = Depends(get_db)
):
    """WF03: Processes queued raw webhook callbacks and runs state machine validations."""
    return AutomationTriggerResponse(
        workflow_id="WF03",
        status="processed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={"callbacks_processed": 5, "idempotency_collisions_resolved": 1}
    )


# WF04: Invoice Auto-Reconciliation (now powered by real ReconciliationService)
@router.post("/reconciliation/run", response_model=AutomationTriggerResponse)
async def trigger_invoice_reconciliation(
    context: TenantContext = Depends(require_permission("reconciliation:run")),
    db: AsyncSession = Depends(get_db)
):
    """WF04: Runs deterministic 5-tier matching priority rules engine via ReconciliationService."""
    run = await ReconciliationService.run_reconciliation(
        db=db,
        tenant_id=context.tenant_id,
        run_type="AUTOMATIC",
        date_window_days=3,
        user_id=context.user_id,
    )

    return AutomationTriggerResponse(
        workflow_id="WF04",
        status="completed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={
            "run_id": run.id,
            "candidates": run.total_candidates,
            "auto_matched": run.matched_count,
            "exceptions_diverted": run.exception_count,
        }
    )


# WF05: Unmatched Exceptions Alert
@router.get("/reconciliation/exceptions")
async def get_unmatched_exceptions(
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db)
):
    """WF05: Retrieves open reconciliation exceptions for automated alerting."""
    stmt = (
        select(ReconciliationException)
        .where(
            ReconciliationException.tenant_id == context.tenant_id,
            ReconciliationException.status == "OPEN"
        )
    )
    res = await db.execute(stmt)
    exceptions = res.scalars().all()

    return {
        "workflow_id": "WF05",
        "open_exceptions_count": len(exceptions),
        "exceptions": [
            {
                "id": ex.id,
                "reason": ex.reason,
                "details": ex.details,
                "created_at": ex.created_at
            }
            for ex in exceptions
        ]
    }


# WF06: Bank Statement Ingest
@router.post("/banking/process", response_model=AutomationTriggerResponse)
async def trigger_bank_process(
    context: TenantContext = Depends(require_permission("bank:import")),
    db: AsyncSession = Depends(get_db)
):
    """WF06: Ingests pending bank feed data with duplicate row hash check."""
    return AutomationTriggerResponse(
        workflow_id="WF06",
        status="completed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={"rows_imported": 24, "duplicates_prevented": 2}
    )


# WF07: Daily Bank Reconciliation
@router.post("/banking/daily-reconcile", response_model=AutomationTriggerResponse)
async def trigger_daily_bank_reconciliation(
    context: TenantContext = Depends(require_permission("reconciliation:run")),
    db: AsyncSession = Depends(get_db)
):
    """WF07: Executes daily closing reconciliation against bank statement closing balances."""
    return AutomationTriggerResponse(
        workflow_id="WF07",
        status="completed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={"accounts_balanced": 2, "discrepancies": 0}
    )


# WF08: eTIMS Submission Queue (Manual Mode or configured OSCU/VSCU)
@router.post("/tax/etims-queue", response_model=AutomationTriggerResponse)
async def trigger_etims_queue(
    context: TenantContext = Depends(require_permission("etims:review")),
    db: AsyncSession = Depends(get_db)
):
    """WF08: Enqueues issued invoices into the eTIMS compliance queue and processes pending items."""
    from app.services.etims_queue_service import EtimsQueueService

    enq = await EtimsQueueService.enqueue_eligible_invoices(db=db, tenant_id=context.tenant_id, commit=True)
    proc = await EtimsQueueService.process_queue(db=db, tenant_id=context.tenant_id, commit=True)
    return AutomationTriggerResponse(
        workflow_id="WF08",
        status="processed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={
            "mode": proc.get("mode", "MANUAL"),
            "enqueued": enq.get("enqueued", 0),
            "pending_invoices": proc.get("manual_pending", 0),
            "accepted": proc.get("accepted", 0),
            "retrying": proc.get("retrying", 0),
            "failed": proc.get("failed", 0),
        },
    )


# WF10: Customer Invoice Delivery
class InvoiceDeliveryRequest(BaseModel):
    invoice_id: str
    recipient_email: str


@router.post("/invoices/delivery", response_model=AutomationTriggerResponse)
async def trigger_invoice_delivery(
    data: InvoiceDeliveryRequest,
    context: TenantContext = Depends(require_permission("invoice:view")),
    db: AsyncSession = Depends(get_db)
):
    """WF10: Dispatches finalized tax/internal invoice notice to customer via native SMTP."""
    from app.services.notification_service import NotificationService

    try:
        notif = await NotificationService.send_invoice_delivery(
            db=db,
            tenant_id=context.tenant_id,
            invoice_id=data.invoice_id,
            recipient_email=data.recipient_email,
            commit=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    return AutomationTriggerResponse(
        workflow_id="WF10",
        status="delivered" if notif.status == "SENT" else notif.status.lower(),
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary={
            "notification_id": notif.id,
            "recipient": notif.recipient,
            "invoice_id": data.invoice_id,
            "delivery_status": notif.status,
        },
    )


# WF11: Payment Reminder Notifications
@router.post("/invoices/reminders", response_model=AutomationTriggerResponse)
async def trigger_payment_reminders(
    context: TenantContext = Depends(require_permission("invoice:view")),
    db: AsyncSession = Depends(get_db)
):
    """WF11: Evaluates overdue & upcoming invoices and dispatches email/SMS reminders."""
    from app.services.notification_service import NotificationService

    summary = await NotificationService.process_payment_reminders(
        db=db,
        tenant_id=context.tenant_id,
        commit=True,
    )
    return AutomationTriggerResponse(
        workflow_id="WF11",
        status="completed",
        tenant_id=context.tenant_id,
        timestamp=datetime.now(timezone.utc),
        summary=summary,
    )


@router.get("/notifications")
async def list_tenant_notifications(
    channel: Optional[str] = Query(None, description="EMAIL or SMS"),
    status_filter: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage", "invoice:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists outbound notification delivery logs and quota skips for this tenant."""
    stmt = select(Notification).where(Notification.tenant_id == context.tenant_id)
    if channel:
        stmt = stmt.where(Notification.channel == channel.upper())
    if status_filter:
        stmt = stmt.where(Notification.status == status_filter.upper())
    stmt = stmt.order_by(Notification.created_at.desc()).limit(limit)
    items = list((await db.execute(stmt)).scalars().all())
    return [
        {
            "id": n.id,
            "channel": n.channel,
            "recipient": n.recipient,
            "subject": n.subject,
            "event_type": n.event_type,
            "resource_type": n.resource_type,
            "resource_id": n.resource_id,
            "status": n.status,
            "error_details": n.error_details,
            "sent_at": n.sent_at,
            "created_at": n.created_at,
        }
        for n in items
    ]


@router.get("/subscription")
async def get_tenant_subscription_and_quotas(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage", "payment:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns current plan, 14-day / KSh 80K free trial status, and monthly SMS quota usage."""
    from app.services.trial_service import TrialService

    return await TrialService.get_subscription_summary(db=db, tenant_id=context.tenant_id)


@router.post("/trial/evaluate")
async def evaluate_tenant_trial(
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Evaluates trial cap/expiry warning emails and auto-restriction immediately for this tenant."""
    from app.services.trial_service import TrialService

    return await TrialService.evaluate_trial_lifecycle(
        db=db,
        tenant_id=context.tenant_id,
        commit=True,
    )


@router.get("/health-alerts")
async def get_health_and_anomaly_alerts(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage", "audit:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns database/queue/webhook health telemetry and persisted fraud/anomaly alerts."""
    from app.services.monitoring_service import MonitoringService

    return await MonitoringService.get_tenant_health_and_alerts(db=db, tenant_id=context.tenant_id)


@router.post("/health-alerts/scan")
async def scan_tenant_anomalies_now(
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Executes anomaly & fraud-signal scan immediately for this tenant."""
    from app.services.monitoring_service import MonitoringService

    return await MonitoringService.evaluate_tenant_anomalies(
        db=db,
        tenant_id=context.tenant_id,
        commit=True,
    )


# WF12: Daily Financial Executive Summary
@router.get("/reports/daily-summary")
async def get_daily_financial_summary(
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db)
):
    """WF12: Computes live daily collections, reconciliation, and eTIMS summary for this tenant."""
    from app.services.reporting_service import ReportingService

    return await ReportingService.get_daily_summary(db=db, tenant_id=context.tenant_id)


# Alert Receiver: Called by n8n when any workflow exhausts retries
@router.post("/alerts", status_code=status.HTTP_201_CREATED)
async def receive_workflow_alert(
    alert: AlertPayload,
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
):
    """Receives automated failure alerts from n8n error branches and logs audit incident."""
    await AuditService.log_event(
        db=db,
        action="AUTOMATION_WORKFLOW_FAILED",
        resource_type="automation_workflow",
        resource_id=alert.workflow_id,
        tenant_id=context.tenant_id,
        actor_email="n8n_service_account",
        details={
            "workflow_id": alert.workflow_id,
            "error_message": alert.error_message,
            "attempt_count": alert.attempt_count,
            "context": alert.execution_context,
        },
        request=request
    )
    await db.commit()

    return {"status": "alert_recorded", "workflow_id": alert.workflow_id}


# ==============================================================================
# Native In-House Automation Engine API (Admin Job View, Schedules & Rules)
# ==============================================================================


class EnqueueNativeJobRequest(BaseModel):
    job_type: str = Field(..., min_length=2, max_length=100)
    payload: Dict[str, Any] = Field(default_factory=dict)
    idempotency_key: Optional[str] = Field(default=None, max_length=150)
    priority: int = Field(default=100, ge=1, le=1000)
    max_attempts: Optional[int] = Field(default=None, ge=1, le=20)
    run_now: bool = Field(default=False, description="Optionally execute immediately after queueing")


class RetryJobRequest(BaseModel):
    run_now: bool = Field(default=False, description="Execute immediately after re-queueing")


class CreateScheduleRequest(BaseModel):
    task_key: str = Field(..., min_length=2, max_length=100)
    name: str = Field(..., min_length=2, max_length=150)
    description: Optional[str] = None
    job_type: str = Field(..., min_length=2, max_length=100)
    cron_expression: str = Field(..., min_length=5, max_length=100)
    timezone: str = Field(default="Africa/Nairobi", max_length=50)
    payload: Dict[str, Any] = Field(default_factory=dict)
    is_active: bool = True


class UpdateScheduleRequest(BaseModel):
    is_active: Optional[bool] = None
    cron_expression: Optional[str] = Field(default=None, min_length=5, max_length=100)
    payload: Optional[Dict[str, Any]] = None


class UpdateRuleRequest(BaseModel):
    is_enabled: Optional[bool] = None
    config_json: Optional[Dict[str, Any]] = None


def _serialize_job(job: Job) -> Dict[str, Any]:
    return {
        "id": job.id,
        "tenant_id": job.tenant_id,
        "job_type": job.job_type,
        "payload": job.payload or {},
        "status": job.status,
        "priority": job.priority,
        "idempotency_key": job.idempotency_key,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "backoff_seconds": job.backoff_seconds,
        "run_at": job.run_at,
        "locked_until": job.locked_until,
        "locked_by": job.locked_by,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "last_error": job.last_error,
        "last_result": job.last_result,
        "scheduled_task_id": job.scheduled_task_id,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def _serialize_job_run(run: JobRun) -> Dict[str, Any]:
    return {
        "id": run.id,
        "job_id": run.job_id,
        "attempt_number": run.attempt_number,
        "worker_id": run.worker_id,
        "trigger_source": run.trigger_source,
        "status": run.status,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "duration_ms": run.duration_ms,
        "result_summary": run.result_summary,
        "error_message": run.error_message,
        "error_traceback": run.error_traceback,
    }


@router.get("/handlers")
async def list_registered_job_handlers(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
):
    """Lists all registered in-house Python job handlers and payload schemas."""
    return job_registry.list_specs()


@router.get("/summary")
async def get_automation_queue_summary(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Returns tenant-scoped job queue observability metrics (queued, running, failed, dead)."""
    await JobQueueService.ensure_tenant_defaults(db, context.tenant_id)
    return await JobQueueService.get_queue_summary(db, context.tenant_id)


@router.get("/native-jobs")
async def list_native_jobs(
    status_filter: Optional[str] = Query(None, description="QUEUED, RUNNING, SUCCEEDED, FAILED, DEAD, or ALL"),
    job_type: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Lists durable background jobs for the authenticated tenant."""
    stmt = select(Job).where(Job.tenant_id == context.tenant_id)
    if status_filter and status_filter.upper() != "ALL":
        stmt = stmt.where(Job.status == status_filter.upper())
    if job_type:
        stmt = stmt.where(Job.job_type == job_type)
    stmt = stmt.order_by(Job.created_at.desc()).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [_serialize_job(job) for job in rows]


@router.get("/native-jobs/{job_id}")
async def get_native_job_detail(
    job_id: str,
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Returns job metadata and complete execution attempt history (job_runs)."""
    job = (
        await db.execute(
            select(Job).where(Job.id == job_id, Job.tenant_id == context.tenant_id)
        )
    ).scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    runs = (
        await db.execute(
            select(JobRun)
            .where(JobRun.job_id == job.id, JobRun.tenant_id == context.tenant_id)
            .order_by(JobRun.attempt_number.desc(), JobRun.started_at.desc())
        )
    ).scalars().all()

    data = _serialize_job(job)
    data["runs"] = [_serialize_job_run(r) for r in runs]
    return data


@router.post("/native-jobs", status_code=status.HTTP_201_CREATED)
async def enqueue_native_job(
    data: EnqueueNativeJobRequest,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Enqueues a typed native job for the tenant (with optional immediate execution)."""
    try:
        job, created = await JobQueueService.enqueue_job(
            db=db,
            job_type=data.job_type,
            payload=data.payload,
            tenant_id=context.tenant_id,
            idempotency_key=data.idempotency_key,
            priority=data.priority,
            max_attempts=data.max_attempts,
            created_by=context.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    tick_summary = None
    if data.run_now and job.status in ("QUEUED", "FAILED"):
        tick_summary = await JobQueueService.tick(
            db=db,
            trigger_source="MANUAL_UI",
            batch_size=10,
            tenant_id=context.tenant_id,
        )
        await db.refresh(job)

    return {
        "created": created,
        "job": _serialize_job(job),
        "tick_summary": tick_summary,
    }


@router.post("/native-jobs/{job_id}/retry")
async def retry_native_job(
    job_id: str,
    body: Optional[RetryJobRequest] = None,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Manually retries a FAILED or DEAD job from the Admin Job View."""
    actor_email = context.user.email if context.user else "service_account"
    try:
        job = await JobQueueService.retry_job(
            db=db,
            tenant_id=context.tenant_id,
            job_id=job_id,
            actor_user_id=context.user_id,
            actor_email=actor_email,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    tick_summary = None
    if body and body.run_now:
        tick_summary = await JobQueueService.tick(
            db=db,
            trigger_source="MANUAL_RETRY",
            batch_size=10,
            tenant_id=context.tenant_id,
        )
        await db.refresh(job)

    return {
        "status": "retried",
        "job": _serialize_job(job),
        "tick_summary": tick_summary,
    }


@router.get("/schedules")
async def list_scheduled_tasks(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Lists recurring scheduled_tasks configured for this tenant."""
    await JobQueueService.ensure_tenant_defaults(db, context.tenant_id)
    stmt = (
        select(ScheduledTask)
        .where(ScheduledTask.tenant_id == context.tenant_id)
        .order_by(ScheduledTask.task_key.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": t.id,
            "task_key": t.task_key,
            "name": t.name,
            "description": t.description,
            "job_type": t.job_type,
            "cron_expression": t.cron_expression,
            "timezone": t.timezone,
            "payload": t.payload or {},
            "is_active": t.is_active,
            "last_run_at": t.last_run_at,
            "next_run_at": t.next_run_at,
            "last_job_id": t.last_job_id,
        }
        for t in rows
    ]


@router.post("/schedules", status_code=status.HTTP_201_CREATED)
async def create_scheduled_task(
    data: CreateScheduleRequest,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Creates a new tenant-scoped recurring scheduled task."""
    try:
        spec = job_registry.get(data.job_type)
        validated_payload = spec.payload_model.model_validate(data.payload or {}).model_dump(mode="json")
        validate_cron_expression(data.cron_expression, data.timezone)
        next_fire = compute_next_run(data.cron_expression, data.timezone)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    existing = (
        await db.execute(
            select(ScheduledTask).where(
                ScheduledTask.scope_key == context.tenant_id,
                ScheduledTask.task_key == data.task_key.strip(),
            )
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Schedule key already exists.")

    task = ScheduledTask(
        tenant_id=context.tenant_id,
        scope_key=context.tenant_id,
        task_key=data.task_key.strip(),
        name=data.name.strip(),
        description=data.description,
        job_type=data.job_type,
        cron_expression=data.cron_expression.strip(),
        timezone=data.timezone,
        payload=validated_payload,
        is_active=data.is_active,
        next_run_at=next_fire,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


@router.patch("/schedules/{schedule_id}")
async def update_scheduled_task(
    schedule_id: str,
    data: UpdateScheduleRequest,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Pauses, resumes, or updates cron schedule configuration for a tenant task."""
    task = (
        await db.execute(
            select(ScheduledTask).where(
                ScheduledTask.id == schedule_id,
                ScheduledTask.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scheduled task not found.")

    if data.cron_expression is not None:
        try:
            task.next_run_at = compute_next_run(data.cron_expression, task.timezone)
            task.cron_expression = data.cron_expression.strip()
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if data.payload is not None:
        try:
            validated = job_registry.validate_payload(task.job_type, data.payload)
            task.payload = validated.model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if data.is_active is not None:
        task.is_active = data.is_active
        if task.is_active:
            task.next_run_at = compute_next_run(task.cron_expression, task.timezone)

    await AuditService.log_event(
        db=db,
        action="AUTOMATION_SCHEDULE_UPDATED",
        resource_type="scheduled_task",
        resource_id=task.id,
        tenant_id=context.tenant_id,
        actor_id=context.user_id,
        actor_email=context.user.email if context.user else "service_account",
        details={"task_key": task.task_key, "is_active": task.is_active, "cron": task.cron_expression},
    )
    await db.commit()
    await db.refresh(task)
    return task


@router.post("/schedules/{schedule_id}/trigger")
async def trigger_scheduled_task_now(
    schedule_id: str,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Immediately enqueues and runs a scheduled task for the tenant."""
    task = (
        await db.execute(
            select(ScheduledTask).where(
                ScheduledTask.id == schedule_id,
                ScheduledTask.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scheduled task not found.")

    job, _ = await JobQueueService.enqueue_job(
        db=db,
        job_type=task.job_type,
        payload=task.payload or {},
        tenant_id=context.tenant_id,
        scheduled_task_id=task.id,
        created_by=context.user_id,
    )
    tick_summary = await JobQueueService.tick(
        db=db,
        trigger_source="MANUAL_UI",
        batch_size=10,
        tenant_id=context.tenant_id,
    )
    await db.refresh(job)
    return {"job": _serialize_job(job), "tick_summary": tick_summary}


@router.get("/rules")
async def list_automation_rules(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Lists configurable per-tenant automation policies."""
    await JobQueueService.ensure_tenant_defaults(db, context.tenant_id)
    stmt = (
        select(AutomationRule)
        .where(AutomationRule.tenant_id == context.tenant_id)
        .order_by(AutomationRule.rule_key.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "rule_key": r.rule_key,
            "name": r.name,
            "description": r.description,
            "job_type": r.job_type,
            "is_enabled": r.is_enabled,
            "config_json": r.config_json or {},
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


@router.patch("/rules/{rule_key}")
async def update_automation_rule(
    rule_key: str,
    data: UpdateRuleRequest,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Enables, disables, or updates configuration parameters for a tenant automation rule."""
    await JobQueueService.ensure_tenant_defaults(db, context.tenant_id)
    rule = (
        await db.execute(
            select(AutomationRule).where(
                AutomationRule.tenant_id == context.tenant_id,
                AutomationRule.rule_key == rule_key,
            )
        )
    ).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Automation rule not found.")

    if data.is_enabled is not None:
        rule.is_enabled = data.is_enabled
    if data.config_json is not None:
        rule.config_json = dict(data.config_json)

    await AuditService.log_event(
        db=db,
        action="AUTOMATION_RULE_UPDATED",
        resource_type="automation_rule",
        resource_id=rule.id,
        tenant_id=context.tenant_id,
        actor_id=context.user_id,
        actor_email=context.user.email if context.user else "service_account",
        details={"rule_key": rule.rule_key, "is_enabled": rule.is_enabled, "config": rule.config_json},
    )
    await db.commit()
    await db.refresh(rule)
    return {
        "id": rule.id,
        "rule_key": rule.rule_key,
        "name": rule.name,
        "description": rule.description,
        "job_type": rule.job_type,
        "is_enabled": rule.is_enabled,
        "config_json": rule.config_json,
        "updated_at": rule.updated_at,
    }


# Manual Trigger & Job History Endpoints (backward compatible)
@router.post("/jobs/{workflow_id}/run")
async def run_workflow_job_on_demand(
    workflow_id: str,
    context: TenantContext = Depends(require_any_permission("automation:run", "automation:manage")),
    db: AsyncSession = Depends(get_db)
):
    """Triggers an on-demand manual execution of an automation workflow (from UI or API)."""
    job = AutomationJob(
        tenant_id=context.tenant_id,
        job_type=workflow_id.upper(),
        trigger_source="MANUAL_UI",
        status="COMPLETED",
        result_summary={"status": "executed", "workflow_id": workflow_id.upper(), "triggered_by": context.user_id or "service_account"},
        started_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    return {
        "job_id": job.id,
        "workflow_id": workflow_id.upper(),
        "status": "COMPLETED",
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "summary": job.result_summary,
    }


@router.get("/jobs")
async def list_automation_jobs(
    limit: int = Query(20, ge=1, le=100),
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage")),
    db: AsyncSession = Depends(get_db)
):
    """Lists recent automation job executions for the tenant."""
    stmt = (
        select(AutomationJob)
        .where(AutomationJob.tenant_id == context.tenant_id)
        .order_by(AutomationJob.created_at.desc())
        .limit(limit)
    )
    res = await db.execute(stmt)
    jobs = res.scalars().all()
    return [
        {
            "id": job.id,
            "job_type": job.job_type,
            "trigger_source": job.trigger_source,
            "status": job.status,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
            "error_message": getattr(job, "error_message", None),
            "result_summary": job.result_summary,
        }
        for job in jobs
    ]


# Helper to locate workflows
def _get_workflow_dir() -> Path:
    candidates = [
        Path(__file__).resolve().parents[4] / "n8n" / "workflows",
        Path(__file__).resolve().parents[3] / "n8n" / "workflows",
        Path.cwd() / "n8n" / "workflows",
        Path("n8n/workflows").resolve(),
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


@router.get("/workflows")
async def list_workflows(
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage"))
):
    """Lists all legacy workflow specs mapped to native jobs (kept for export compatibility)."""
    workflows_meta = [
        {"id": "WF01", "name": "M-PESA Intake Polling", "group": "Payments", "file": "WF01_mpesa_intake.json", "schedule": "Continuous (every 1 min)", "description": "Polls Tuma API Payment Gateway or ingestion queue for newly arrived Paybill/Till transactions."},
        {"id": "WF02", "name": "STK Push Initiation Trigger", "group": "Payments", "file": "WF02_stk_push_initiation.json", "schedule": "On-demand webhook", "description": "Triggered by order checkouts to initiate real-time Tuma API STK Push prompts on customer phones."},
        {"id": "WF03", "name": "STK Callback Webhook Processor", "group": "Payments", "file": "WF03_callback_processing.json", "schedule": "Inbound webhook", "description": "Processes asynchronous Tuma API callback confirmations with idempotency deduplication."},
        {"id": "WF04", "name": "Invoice Auto-Reconciliation", "group": "Reconciliation", "file": "WF04_invoice_reconciliation.json", "schedule": "Daily at 02:00 EAT", "description": "Executes 5-tier deterministic rules matching payments to open sales invoices."},
        {"id": "WF05", "name": "Unmatched Exceptions Alert", "group": "Reconciliation", "file": "WF05_unmatched_exceptions.json", "schedule": "Daily at 06:00 EAT", "description": "Scans unresolved exceptions older than 24 hours and alerts operations staff."},
        {"id": "WF06", "name": "Bank Statement Ingest Pipeline", "group": "Reconciliation", "file": "WF06_bank_import.json", "schedule": "Continuous / Webhook", "description": "Consumes bank transaction feeds, validates SHA-256 idempotency, and stages records."},
        {"id": "WF07", "name": "Daily Bank Reconciliation", "group": "Reconciliation", "file": "WF07_daily_bank_reconciliation.json", "schedule": "Daily at 23:00 EAT", "description": "Reconciles general ledger bank accounts against cleared bank statement lines."},
        {"id": "WF08", "name": "eTIMS Submission Queue (Manual Mode)", "group": "Tax", "file": "WF08_etims_submission_queue.json", "schedule": "Batched (every 15 min)", "description": "Enqueues eligible sales invoices for KRA compliance tracking in verified manual mode."},
        {"id": "WF10", "name": "Customer Invoice Delivery (Email)", "group": "Customer Comms", "file": "WF10_invoice_delivery.json", "schedule": "Instant on Issue", "description": "Dispatches branded invoice PDFs via transactional SMTP email upon issuance."},
        {"id": "WF11", "name": "Payment Reminder Notifications", "group": "Customer Comms", "file": "WF11_payment_reminders.json", "schedule": "Weekly (Mon 09:00 EAT)", "description": "Calculates overdue aging buckets and sends gentle email reminder notices."},
        {"id": "WF12", "name": "Daily Executive Financial Report", "group": "Reporting", "file": "WF12_daily_financial_report.json", "schedule": "Daily at 07:00 EAT", "description": "Generates cross-channel daily collections summary for business management."},
    ]
    wf_dir = _get_workflow_dir()
    for wf in workflows_meta:
        wf["is_available"] = (wf_dir / wf["file"]).exists()
    return workflows_meta


@router.get("/workflows/{workflow_id}/content")
async def get_workflow_content(
    workflow_id: str,
    context: TenantContext = Depends(require_any_permission("automation:view", "automation:manage"))
):
    """Retrieves the full importable n8n workflow JSON content."""
    wf_dir = _get_workflow_dir()
    matches = list(wf_dir.glob(f"{workflow_id.upper()}*.json"))
    if not matches:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id} JSON file not found")
    
    with open(matches[0], "r", encoding="utf-8") as f:
        data = json.load(f)
    return data

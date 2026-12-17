import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from pydantic import BaseModel, Field
from sqlalchemy import select, text

from app.automation.registry import JobExecutionContext, job_registry, log_structured
from app.models.notifications import Notification
from app.models.reconciliation import ReconciliationException
from app.services.reconciliation_service import ReconciliationService
from app.services.tuma_collection_service import TumaCollectionService


class HeartbeatPayload(BaseModel):
    source: str = Field(default="scheduler", max_length=64)


class ReconciliationRunPayload(BaseModel):
    date_window_days: int = Field(default=3, ge=1, le=30)
    run_type: str = Field(default="AUTOMATIC", max_length=30)


class TumaSweepPayload(BaseModel):
    timeout_minutes: int = Field(default=5, ge=1, le=1440)


class TumaPollPayload(BaseModel):
    min_age_seconds: int = Field(default=60, ge=5, le=86400)
    max_age_hours: int = Field(default=24, ge=1, le=168)


class ExceptionDigestPayload(BaseModel):
    notify_channel: str = Field(default="INTERNAL", max_length=30)


class EodSettlementPayload(BaseModel):
    target_date: Optional[str] = Field(default=None, max_length=10)


class PaymentConfirmationPayload(BaseModel):
    payment_id: str = Field(..., min_length=1, max_length=64)


class PaymentRemindersPayload(BaseModel):
    as_of_date: Optional[str] = Field(default=None, max_length=10)


class TrialLifecyclePayload(BaseModel):
    check_warnings: bool = Field(default=True)


class TumaProvisionChildPayload(BaseModel):
    provisioning_job_id: Optional[str] = Field(default=None, max_length=64)


class TumaProvisionRetriesPayload(BaseModel):
    scope: str = Field(default="due", max_length=30)


class BillingMeteringPayload(BaseModel):
    evaluate_prompts: bool = Field(default=True)
    generate_renewals: bool = Field(default=True)


class BillingDunningPayload(BaseModel):
    as_of_iso: Optional[str] = Field(default=None, max_length=40)


class EtimsQueuePayload(BaseModel):
    enqueue_eligible: bool = Field(default=True)
    process_pending: bool = Field(default=True)


class ScheduledReportsPayload(BaseModel):
    as_of_iso: Optional[str] = Field(default=None, max_length=40)


class OutboundWebhookDeliverPayload(BaseModel):
    delivery_id: str = Field(..., min_length=1, max_length=64)


class OutboundWebhookSweepPayload(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)


class MonitoringAnomalyPayload(BaseModel):
    as_of_iso: Optional[str] = Field(default=None, max_length=40)


@job_registry.register(
    job_type="system.heartbeat",
    payload_model=HeartbeatPayload,
    description="Verifies database readiness and automation worker liveness.",
    default_max_attempts=3,
    default_backoff_seconds=15,
    tenant_scoped=False,
)
async def handle_system_heartbeat(ctx: JobExecutionContext, payload: HeartbeatPayload) -> Dict[str, Any]:
    await ctx.db.execute(text("SELECT 1"))
    result = {
        "status": "healthy",
        "source": payload.source,
        "worker_id": ctx.worker_id,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    log_structured(ctx.logger, logging.INFO, "handler_heartbeat_ok", job_id=ctx.job.id, **result)
    return result


@job_registry.register(
    job_type="reconciliation.run",
    payload_model=ReconciliationRunPayload,
    description="Runs the 5-tier deterministic payment-to-invoice reconciliation engine.",
    default_max_attempts=4,
    default_backoff_seconds=60,
    tenant_scoped=True,
)
async def handle_reconciliation_run(ctx: JobExecutionContext, payload: ReconciliationRunPayload) -> Dict[str, Any]:
    run = await ReconciliationService.run_reconciliation(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        run_type=payload.run_type,
        date_window_days=payload.date_window_days,
        user_id=ctx.job.created_by,
    )
    return {
        "run_id": run.id,
        "status": run.status,
        "total_candidates": run.total_candidates,
        "matched_count": run.matched_count,
        "exception_count": run.exception_count,
        "summary_notes": run.summary_notes,
    }


@job_registry.register(
    job_type="tuma.sweep_pending",
    payload_model=TumaSweepPayload,
    description="Moves stale INITIATED Tuma STK checkouts into AWAITING_CONFIRMATION.",
    default_max_attempts=3,
    default_backoff_seconds=30,
    tenant_scoped=False,
)
async def handle_tuma_sweep_pending(ctx: JobExecutionContext, payload: TumaSweepPayload) -> Dict[str, Any]:
    moved_count = await TumaCollectionService.sweep_pending_requests(
        db=ctx.db,
        timeout_minutes=payload.timeout_minutes,
    )
    return {
        "transitioned_to_awaiting_confirmation": moved_count,
        "timeout_minutes": payload.timeout_minutes,
    }


@job_registry.register(
    job_type="tuma.poll_pending",
    payload_model=TumaPollPayload,
    description="Polls Tuma transaction-status lookup for unconfirmed checkouts to recover missed webhooks.",
    default_max_attempts=3,
    default_backoff_seconds=30,
    tenant_scoped=False,
)
async def handle_tuma_poll_pending(ctx: JobExecutionContext, payload: TumaPollPayload) -> Dict[str, Any]:
    summary = await TumaCollectionService.poll_pending_transactions(
        db=ctx.db,
        min_age_seconds=payload.min_age_seconds,
        max_age_hours=payload.max_age_hours,
        tenant_id=ctx.job.tenant_id,
    )
    log_structured(ctx.logger, logging.INFO, "handler_tuma_poll_completed", job_id=ctx.job.id, **summary)
    return summary


@job_registry.register(
    job_type="reconciliation.exception_digest",
    payload_model=ExceptionDigestPayload,
    description="Counts open reconciliation exceptions for tenant review alerting.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=True,
)
async def handle_exception_digest(ctx: JobExecutionContext, payload: ExceptionDigestPayload) -> Dict[str, Any]:
    stmt = select(ReconciliationException).where(
        ReconciliationException.tenant_id == ctx.job.tenant_id,
        ReconciliationException.status == "OPEN",
    )
    open_exceptions = list((await ctx.db.execute(stmt)).scalars().all())

    if open_exceptions:
        ctx.db.add(
            Notification(
                tenant_id=ctx.job.tenant_id,
                channel="EMAIL",
                recipient="ops@tenant",
                subject=f"{len(open_exceptions)} Open Reconciliation Exceptions Require Review",
                message_body=(
                    f"PayOps detected {len(open_exceptions)} unresolved reconciliation exceptions "
                    f"awaiting manual allocation."
                ),
                status="PENDING",
            )
        )
        await ctx.db.commit()

    return {
        "open_exceptions_count": len(open_exceptions),
        "exception_ids": [ex.id for ex in open_exceptions[:20]],
    }


@job_registry.register(
    job_type="reconciliation.eod_settlement",
    payload_model=EodSettlementPayload,
    description="Reconciles daily Tuma collections, GL clearing accounts, and bank CSV credits for drift.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=True,
)
async def handle_eod_settlement_reconciliation(
    ctx: JobExecutionContext, payload: EodSettlementPayload
) -> Dict[str, Any]:
    from datetime import date

    parsed_date = date.fromisoformat(payload.target_date) if payload.target_date else None
    result = await ReconciliationService.run_eod_settlement_reconciliation(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        target_date=parsed_date,
        user_id=ctx.job.created_by,
    )
    log_structured(ctx.logger, logging.INFO, "handler_eod_settlement_completed", job_id=ctx.job.id, **result)
    return result


@job_registry.register(
    job_type="notifications.payment_confirmation",
    payload_model=PaymentConfirmationPayload,
    description="Sends email payment confirmation (always) and plan/quota-gated SMS receipt.",
    default_max_attempts=4,
    default_backoff_seconds=30,
    tenant_scoped=True,
)
async def handle_payment_confirmation_notification(
    ctx: JobExecutionContext, payload: PaymentConfirmationPayload
) -> Dict[str, Any]:
    from app.services.notification_service import NotificationService

    result = await NotificationService.send_payment_confirmation(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        payment_id=payload.payment_id,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_payment_confirmation_sent", job_id=ctx.job.id, **result)
    return result


@job_registry.register(
    job_type="notifications.payment_reminders",
    payload_model=PaymentRemindersPayload,
    description="Dispatches tenant-configurable due-date payment reminders and overdue follow-ups.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_payment_reminders(
    ctx: JobExecutionContext, payload: PaymentRemindersPayload
) -> Dict[str, Any]:
    from datetime import date
    from app.services.notification_service import NotificationService

    parsed_date = date.fromisoformat(payload.as_of_date) if payload.as_of_date else None
    result = await NotificationService.process_payment_reminders(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        as_of_date=parsed_date,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_payment_reminders_completed", job_id=ctx.job.id, **result)
    return result


@job_registry.register(
    job_type="trial.lifecycle_check",
    payload_model=TrialLifecyclePayload,
    description="Monitors 14-day / KSh 80,000 free trial thresholds, sends warning emails, and auto-restricts.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_trial_lifecycle_check(
    ctx: JobExecutionContext, payload: TrialLifecyclePayload
) -> Dict[str, Any]:
    from app.services.trial_service import TrialService

    result = await TrialService.evaluate_trial_lifecycle(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_trial_lifecycle_completed", job_id=ctx.job.id, **result)
    return result


@job_registry.register(
    job_type="tuma.provision_child",
    payload_model=TumaProvisionChildPayload,
    description="Executes automated Tuma child-business provisioning retry for a tenant.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=True,
)
async def handle_tuma_provision_child(
    ctx: JobExecutionContext, payload: TumaProvisionChildPayload
) -> Dict[str, Any]:
    from app.services.tuma_onboarding_service import TumaOnboardingService

    child = await TumaOnboardingService.provision_child_business(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
    )
    res = {
        "tenant_id": ctx.job.tenant_id,
        "child_status": child.status,
        "tuma_business_id": child.tuma_business_id,
        "last_error": child.last_error_message,
    }
    log_structured(ctx.logger, logging.INFO, "handler_tuma_provision_child", job_id=ctx.job.id, **res)
    return res


@job_registry.register(
    job_type="tuma.provision_retries",
    payload_model=TumaProvisionRetriesPayload,
    description="Sweeps stuck or due RETRYING Tuma child-account provisioning jobs.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_tuma_provision_retries(
    ctx: JobExecutionContext, payload: TumaProvisionRetriesPayload
) -> Dict[str, Any]:
    from app.services.tuma_onboarding_service import TumaOnboardingService

    res = await TumaOnboardingService.process_pending_provisioning_retries(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
    )
    log_structured(ctx.logger, logging.INFO, "handler_tuma_provision_retries", job_id=ctx.job.id, **res)
    return res


@job_registry.register(
    job_type="billing.metering_check",
    payload_model=BillingMeteringPayload,
    description="Evaluates monthly plan volume & SMS caps for upgrade prompts and generates due renewal invoices.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_billing_metering_check(
    ctx: JobExecutionContext, payload: BillingMeteringPayload
) -> Dict[str, Any]:
    from app.services.billing_service import BillingService

    renewals = {"invoices_generated": 0}
    if payload.generate_renewals:
        renewals = await BillingService.generate_due_monthly_invoices(
            db=ctx.db,
            tenant_id=ctx.job.tenant_id,
            commit=True,
        )
    metering = {"evaluated": 0, "prompts_created": 0, "sms_prompts_created": 0}
    if payload.evaluate_prompts:
        metering = await BillingService.evaluate_usage_metering(
            db=ctx.db,
            tenant_id=ctx.job.tenant_id,
            commit=True,
        )
    out = {**renewals, **metering}
    log_structured(ctx.logger, logging.INFO, "handler_billing_metering_check", job_id=ctx.job.id, **out)
    return out


@job_registry.register(
    job_type="billing.dunning_check",
    payload_model=BillingDunningPayload,
    description="Processes overdue/failed subscription billing invoices through dunning stages and restrictions.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_billing_dunning_check(
    ctx: JobExecutionContext, payload: BillingDunningPayload
) -> Dict[str, Any]:
    from app.services.billing_service import BillingService

    as_of = datetime.fromisoformat(payload.as_of_iso) if payload.as_of_iso else None
    out = await BillingService.process_dunning(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        as_of=as_of,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_billing_dunning_check", job_id=ctx.job.id, **out)
    return out


@job_registry.register(
    job_type="etims.submit_queue",
    payload_model=EtimsQueuePayload,
    description="Enqueues eligible issued invoices and processes pending eTIMS compliance queue items.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_etims_submit_queue(
    ctx: JobExecutionContext, payload: EtimsQueuePayload
) -> Dict[str, Any]:
    from app.services.etims_queue_service import EtimsQueueService

    enq = {"scanned": 0, "enqueued": 0, "already_queued": 0}
    if payload.enqueue_eligible:
        enq = await EtimsQueueService.enqueue_eligible_invoices(
            db=ctx.db,
            tenant_id=ctx.job.tenant_id,
            commit=True,
        )
    proc = {"checked": 0}
    if payload.process_pending:
        proc = await EtimsQueueService.process_queue(
            db=ctx.db,
            tenant_id=ctx.job.tenant_id,
            commit=True,
        )
    out = {"enqueue": enq, "process": proc}
    log_structured(ctx.logger, logging.INFO, "handler_etims_submit_queue", job_id=ctx.job.id, **enq)
    return out


@job_registry.register(
    job_type="reports.dispatch_scheduled",
    payload_model=ScheduledReportsPayload,
    description="Generates and emails scheduled financial reports (Daily/Weekly/Monthly) via SMTP.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_reports_dispatch_scheduled(
    ctx: JobExecutionContext, payload: ScheduledReportsPayload
) -> Dict[str, Any]:
    from app.services.reporting_service import ReportingService

    as_of = datetime.fromisoformat(payload.as_of_iso) if payload.as_of_iso else None
    out = await ReportingService.dispatch_scheduled_reports(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        as_of=as_of,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_reports_dispatch_scheduled", job_id=ctx.job.id, **out)
    return out


@job_registry.register(
    job_type="webhooks.deliver",
    payload_model=OutboundWebhookDeliverPayload,
    description="Delivers a single HMAC-signed outbound tenant webhook event.",
    default_max_attempts=1,
    default_backoff_seconds=30,
    tenant_scoped=True,
)
async def handle_outbound_webhook_deliver(
    ctx: JobExecutionContext, payload: OutboundWebhookDeliverPayload
) -> Dict[str, Any]:
    from app.services.outbound_webhook_service import OutboundWebhookService

    delivery = await OutboundWebhookService.deliver_single(
        db=ctx.db,
        delivery_id=payload.delivery_id,
        schedule_retry_job=True,
        commit=True,
    )
    out = {
        "delivery_id": delivery.id,
        "event_type": delivery.event_type,
        "status": delivery.status,
        "attempts": delivery.attempts,
        "response_status_code": delivery.response_status_code,
    }
    log_structured(ctx.logger, logging.INFO, "handler_outbound_webhook_deliver", job_id=ctx.job.id, **out)
    return out


@job_registry.register(
    job_type="webhooks.retry_sweep",
    payload_model=OutboundWebhookSweepPayload,
    description="Sweeps due pending/retrying outbound tenant webhook deliveries.",
    default_max_attempts=3,
    default_backoff_seconds=30,
    tenant_scoped=False,
)
async def handle_outbound_webhook_retry_sweep(
    ctx: JobExecutionContext, payload: OutboundWebhookSweepPayload
) -> Dict[str, Any]:
    from app.services.outbound_webhook_service import OutboundWebhookService

    out = await OutboundWebhookService.sweep_due_deliveries(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        limit=payload.limit,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_outbound_webhook_sweep", job_id=ctx.job.id, **out)
    return out


@job_registry.register(
    job_type="monitoring.anomaly_check",
    payload_model=MonitoringAnomalyPayload,
    description="Scans duplicate bursts, amount spikes, webhook failure spikes, and queue dead-letter backlogs.",
    default_max_attempts=3,
    default_backoff_seconds=60,
    tenant_scoped=False,
)
async def handle_monitoring_anomaly_check(
    ctx: JobExecutionContext, payload: MonitoringAnomalyPayload
) -> Dict[str, Any]:
    from app.services.monitoring_service import MonitoringService

    as_of = datetime.fromisoformat(payload.as_of_iso) if payload.as_of_iso else None
    out = await MonitoringService.run_anomaly_checks(
        db=ctx.db,
        tenant_id=ctx.job.tenant_id,
        as_of=as_of,
        commit=True,
    )
    log_structured(ctx.logger, logging.INFO, "handler_monitoring_anomaly_check", job_id=ctx.job.id, **out)
    return out

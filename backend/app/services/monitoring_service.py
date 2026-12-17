"""
Phase 8 Native Monitoring, Health & Anomaly/Fraud Signal Service:
- Detects duplicate payment bursts, abnormal transaction amount spikes vs trailing tenant baseline,
  inbound/outbound webhook failure spikes, and automation queue dead-letter / backlog conditions.
- Persists idempotent admin alert notifications and immutable SECURITY_ANOMALY_DETECTED audit logs.
"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import time
from typing import Any, Dict, List, Optional
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.models.audit import AuditLog
from app.models.automation import AutomationRule, Job
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.reconciliation import ReconciliationException
from app.models.tax import TaxSubmission
from app.models.tenants import Tenant
from app.models.tuma import Collection, TumaProvisioningJob, TumaWebhookEvent
from app.models.webhook import WebhookEvent
from app.models.webhooks_outbound import OutboundWebhookDelivery
from app.services.audit_service import AuditService


class MonitoringService:
    """Runs deterministic anomaly/fraud signal scans and aggregates health telemetry."""

    DEFAULT_CONFIG = {
        "duplicate_burst_count": 3,
        "duplicate_burst_minutes": 15,
        "spike_multiplier": 3.0,
        "spike_min_amount_kes": 100000.0,
        "spike_min_baseline_count": 3,
        "webhook_failure_threshold": 3,
        "backlog_minutes": 15,
    }

    @classmethod
    async def _load_config(cls, db: AsyncSession, tenant_id: str) -> Dict[str, Any]:
        rule = (
            await db.execute(
                select(AutomationRule).where(
                    AutomationRule.tenant_id == tenant_id,
                    AutomationRule.rule_key == "monitoring_anomaly_check",
                )
            )
        ).scalar_one_or_none()
        cfg = dict(cls.DEFAULT_CONFIG)
        if rule and isinstance(rule.config_json, dict):
            for k, v in rule.config_json.items():
                if k in cfg and v is not None:
                    cfg[k] = v
        return cfg

    @classmethod
    async def evaluate_tenant_anomalies(
        cls,
        db: AsyncSession,
        tenant_id: str,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        cfg = await cls._load_config(db, tenant_id)
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()

        lookback_24h = now_utc - timedelta(hours=24)
        lookback_30d = now_utc - timedelta(days=30)
        burst_window = timedelta(minutes=int(cfg["duplicate_burst_minutes"]))

        payments_30d = list(
            (
                await db.execute(
                    select(Payment)
                    .where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                        Payment.payment_date >= lookback_30d,
                    )
                    .order_by(Payment.payment_date.asc())
                )
            )
            .scalars()
            .all()
        )
        colls_24h = list(
            (
                await db.execute(
                    select(Collection).where(
                        Collection.tenant_id == tenant_id,
                        Collection.status.in_(("CLEARED", "MATCHED", "PARTIALLY_MATCHED")),
                        Collection.created_at >= lookback_24h,
                    )
                )
            )
            .scalars()
            .all()
        )

        signals: List[Dict[str, Any]] = []

        # 1. Duplicate Burst Detection (same amount + sender/reference repeating in short window OR >=2 DUPLICATE_PAYMENT exceptions)
        burst_buckets: Dict[str, List[datetime]] = defaultdict(list)
        recent_pays = [p for p in payments_30d if ensure_utc(p.payment_date) >= lookback_24h]
        for p in recent_pays:
            dt = ensure_utc(p.payment_date) or now_utc
            key = f"{p.amount}:{(p.sender_phone or p.account_reference or p.provider_reference or '').strip().lower()}"
            burst_buckets[key].append(dt)

        max_burst = 0
        burst_key_hit = None
        for key, timestamps in burst_buckets.items():
            timestamps.sort()
            if len(timestamps) >= int(cfg["duplicate_burst_count"]):
                for i in range(len(timestamps) - int(cfg["duplicate_burst_count"]) + 1):
                    span = timestamps[i + int(cfg["duplicate_burst_count"]) - 1] - timestamps[i]
                    if span <= burst_window:
                        max_burst = max(max_burst, len(timestamps))
                        burst_key_hit = key
                        break

        dup_exceptions = (
            await db.execute(
                select(ReconciliationException).where(
                    ReconciliationException.tenant_id == tenant_id,
                    ReconciliationException.status == "OPEN",
                    ReconciliationException.reason == "DUPLICATE_PAYMENT",
                    ReconciliationException.created_at >= lookback_24h,
                )
            )
        ).scalars().all()

        if max_burst >= int(cfg["duplicate_burst_count"]) or len(dup_exceptions) >= 2:
            signals.append(
                {
                    "signal_type": "DUPLICATE_BURST",
                    "severity": "HIGH",
                    "title": "Duplicate Payment Burst Detected",
                    "details": (
                        f"Detected rapid repeated transactions ({max_burst} identical amount/sender hits "
                        f"within {cfg['duplicate_burst_minutes']}m, {len(dup_exceptions)} duplicate exceptions)."
                    ),
                    "metrics": {
                        "burst_count": max_burst,
                        "duplicate_exceptions_24h": len(dup_exceptions),
                        "pattern": burst_key_hit,
                    },
                }
            )

        # 2. Abnormal Amount Spike vs 30-day trailing baseline
        historical_baseline = [
            Decimal(str(p.amount))
            for p in payments_30d
            if ensure_utc(p.payment_date) < lookback_24h and p.amount is not None
        ]
        if len(historical_baseline) < int(cfg["spike_min_baseline_count"]) and len(payments_30d) > int(cfg["spike_min_baseline_count"]):
            # Fall back to prior payments excluding max single payment when all data is recent
            sorted_vals = sorted(Decimal(str(p.amount)) for p in payments_30d if p.amount is not None)
            historical_baseline = sorted_vals[:-1]

        if len(historical_baseline) >= int(cfg["spike_min_baseline_count"]):
            baseline_mean = sum(historical_baseline, Decimal("0.00")) / Decimal(len(historical_baseline))
            threshold = max(
                baseline_mean * Decimal(str(cfg["spike_multiplier"])),
                Decimal(str(cfg["spike_min_amount_kes"])),
            )
            spiked = [
                p
                for p in recent_pays
                if Decimal(str(p.amount or "0.00")) >= threshold
            ]
            if spiked:
                peak = max(spiked, key=lambda p: Decimal(str(p.amount)))
                signals.append(
                    {
                        "signal_type": "AMOUNT_SPIKE",
                        "severity": "HIGH",
                        "title": "Abnormal Collection Amount Spike",
                        "details": (
                            f"Transaction {peak.provider_reference} for KES {Decimal(str(peak.amount)):,.2f} "
                            f"exceeded baseline threshold KES {threshold:,.2f} "
                            f"(30-day average KES {baseline_mean:,.2f})."
                        ),
                        "metrics": {
                            "peak_amount_kes": str(peak.amount),
                            "baseline_mean_kes": str(baseline_mean.quantize(Decimal("0.01"))),
                            "threshold_kes": str(threshold.quantize(Decimal("0.01"))),
                            "payment_id": peak.id,
                        },
                    }
                )

        # 3. Inbound & Outbound Webhook Failure Spike
        inbound_errs = (
            await db.execute(
                select(WebhookEvent).where(
                    WebhookEvent.tenant_id == tenant_id,
                    WebhookEvent.processing_error.isnot(None),
                    WebhookEvent.created_at >= lookback_24h,
                )
            )
        ).scalars().all()
        tuma_quarantined = (
            await db.execute(
                select(TumaWebhookEvent).where(
                    TumaWebhookEvent.tenant_id == tenant_id,
                    TumaWebhookEvent.status == "QUARANTINED",
                    TumaWebhookEvent.created_at >= lookback_24h,
                )
            )
        ).scalars().all()
        outbound_failed = (
            await db.execute(
                select(OutboundWebhookDelivery).where(
                    OutboundWebhookDelivery.tenant_id == tenant_id,
                    OutboundWebhookDelivery.status.in_(["RETRYING", "FAILED", "DEAD"]),
                    OutboundWebhookDelivery.created_at >= lookback_24h,
                )
            )
        ).scalars().all()

        total_wh_failures = len(inbound_errs) + len(tuma_quarantined) + len(outbound_failed)
        if total_wh_failures >= int(cfg["webhook_failure_threshold"]):
            signals.append(
                {
                    "signal_type": "WEBHOOK_FAILURE_SPIKE",
                    "severity": "MEDIUM" if not any(d.status == "DEAD" for d in outbound_failed) else "HIGH",
                    "title": "Webhook Processing / Delivery Failure Spike",
                    "details": (
                        f"Detected {total_wh_failures} failed/quarantined webhook events in 24h "
                        f"({len(inbound_errs)} inbound errors, {len(tuma_quarantined)} quarantined, "
                        f"{len(outbound_failed)} outbound failures)."
                    ),
                    "metrics": {
                        "inbound_errors_24h": len(inbound_errs),
                        "tuma_quarantined_24h": len(tuma_quarantined),
                        "outbound_failures_24h": len(outbound_failed),
                    },
                }
            )

        # 4. Automation Queue Dead-Letter & Stale Backlog Check
        dead_jobs = (
            await db.execute(
                select(Job).where(Job.tenant_id == tenant_id, Job.status == "DEAD")
            )
        ).scalars().all()
        queued_jobs = (
            await db.execute(
                select(Job).where(Job.tenant_id == tenant_id, Job.status == "QUEUED")
            )
        ).scalars().all()
        backlog_cutoff = now_utc - timedelta(minutes=int(cfg["backlog_minutes"]))
        overdue_jobs = [j for j in queued_jobs if ensure_utc(j.run_at) and ensure_utc(j.run_at) < backlog_cutoff]
        failed_etims = (
            await db.execute(
                select(TaxSubmission).where(
                    TaxSubmission.tenant_id == tenant_id,
                    TaxSubmission.status == "FAILED",
                )
            )
        ).scalars().all()
        failed_prov = (
            await db.execute(
                select(TumaProvisioningJob).where(
                    TumaProvisioningJob.tenant_id == tenant_id,
                    TumaProvisioningJob.status == "FAILED",
                )
            )
        ).scalars().all()

        if dead_jobs or overdue_jobs or failed_etims or failed_prov:
            signals.append(
                {
                    "signal_type": "AUTOMATION_QUEUE_BACKLOG",
                    "severity": "HIGH" if (dead_jobs or failed_prov) else "MEDIUM",
                    "title": "Automation Queue / Compliance Backlog Alert",
                    "details": (
                        f"Found {len(dead_jobs)} dead-letter jobs, {len(overdue_jobs)} overdue queued jobs, "
                        f"{len(failed_etims)} failed eTIMS submissions, and {len(failed_prov)} failed provisioning jobs."
                    ),
                    "metrics": {
                        "dead_jobs": len(dead_jobs),
                        "overdue_jobs": len(overdue_jobs),
                        "failed_etims": len(failed_etims),
                        "failed_provisioning": len(failed_prov),
                    },
                }
            )

        day_bucket = now_utc.strftime("%Y-%m-%d")
        alerts_emitted = 0
        for sig in signals:
            idem = f"anomaly:{tenant_id}:{sig['signal_type']}:{day_bucket}"
            existing = (
                await db.execute(
                    select(Notification).where(
                        Notification.tenant_id == tenant_id,
                        Notification.idempotency_key == idem,
                    )
                )
            ).scalar_one_or_none()
            if not existing:
                db.add(
                    Notification(
                        tenant_id=tenant_id,
                        channel="EMAIL",
                        recipient=tenant.email,
                        subject=f"[PayOps Alert - {sig['severity']}] {sig['title']}",
                        message_body=sig["details"],
                        event_type=f"ANOMALY_{sig['signal_type']}",
                        resource_type="monitoring_signal",
                        resource_id=sig["signal_type"],
                        idempotency_key=idem,
                        metadata_json=sig["metrics"],
                        status="PENDING",
                    )
                )
                await AuditService.log_event(
                    db=db,
                    action="SECURITY_ANOMALY_DETECTED",
                    resource_type="monitoring_signal",
                    resource_id=sig["signal_type"],
                    tenant_id=tenant_id,
                    actor_email="system_monitoring_engine",
                    details=sig,
                )
                alerts_emitted += 1

        if commit:
            await db.commit()

        return {
            "tenant_id": tenant_id,
            "checked_at": now_utc.isoformat(),
            "signals_detected": len(signals),
            "alerts_emitted": alerts_emitted,
            "signals": signals,
        }

    @classmethod
    async def run_anomaly_checks(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        logger = get_structured_logger()
        if tenant_id:
            tenant_ids = [tenant_id]
        else:
            tenant_ids = list(
                (await db.execute(select(Tenant.id).where(Tenant.status == "ACTIVE"))).scalars().all()
            )

        total_signals = 0
        total_emitted = 0
        for tid in tenant_ids:
            out = await cls.evaluate_tenant_anomalies(
                db=db,
                tenant_id=tid,
                as_of=as_of,
                commit=False,
            )
            total_signals += out["signals_detected"]
            total_emitted += out["alerts_emitted"]

        summary = {
            "tenants_scanned": len(tenant_ids),
            "signals_detected": total_signals,
            "alerts_emitted": total_emitted,
        }
        log_structured(logger, logging.INFO, "monitoring_anomaly_scan_completed", **summary)
        if commit:
            await db.commit()
        return summary

    @classmethod
    async def get_tenant_health_and_alerts(
        cls,
        db: AsyncSession,
        tenant_id: str,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        db_ok = True
        try:
            await db.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        db_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)

        now_utc = datetime.now(timezone.utc)
        lookback_24h = now_utc - timedelta(hours=24)

        jobs = list((await db.execute(select(Job).where(Job.tenant_id == tenant_id))).scalars().all())
        wh_in = list(
            (
                await db.execute(
                    select(WebhookEvent).where(
                        WebhookEvent.tenant_id == tenant_id,
                        WebhookEvent.created_at >= lookback_24h,
                    )
                )
            )
            .scalars()
            .all()
        )
        wh_out = list(
            (
                await db.execute(
                    select(OutboundWebhookDelivery).where(
                        OutboundWebhookDelivery.tenant_id == tenant_id,
                        OutboundWebhookDelivery.created_at >= lookback_24h,
                    )
                )
            )
            .scalars()
            .all()
        )
        open_exceptions = len(
            (
                await db.execute(
                    select(ReconciliationException.id).where(
                        ReconciliationException.tenant_id == tenant_id,
                        ReconciliationException.status == "OPEN",
                    )
                )
            )
            .scalars()
            .all()
        )
        alerts = list(
            (
                await db.execute(
                    select(Notification)
                    .where(
                        Notification.tenant_id == tenant_id,
                        Notification.event_type.like("ANOMALY_%"),
                    )
                    .order_by(Notification.created_at.desc())
                    .limit(30)
                )
            )
            .scalars()
            .all()
        )

        dead_jobs = sum(1 for j in jobs if j.status == "DEAD")
        failed_jobs = sum(1 for j in jobs if j.status == "FAILED")
        queued_jobs = sum(1 for j in jobs if j.status == "QUEUED")
        out_dead_or_retry = sum(1 for d in wh_out if d.status in ("DEAD", "FAILED", "RETRYING"))
        in_errors = sum(1 for w in wh_in if w.processing_error)

        overall_status = "healthy"
        if not db_ok or dead_jobs > 0 or out_dead_or_retry >= 3 or in_errors >= 3:
            overall_status = "degraded"

        return {
            "status": overall_status,
            "checked_at": now_utc.isoformat(),
            "database": {"connected": db_ok, "latency_ms": db_latency_ms},
            "queue": {
                "queued": queued_jobs,
                "failed_retrying": failed_jobs,
                "dead_letter": dead_jobs,
            },
            "webhooks_24h": {
                "inbound_total": len(wh_in),
                "inbound_errors": in_errors,
                "outbound_total": len(wh_out),
                "outbound_delivered": sum(1 for d in wh_out if d.status == "DELIVERED"),
                "outbound_failures": out_dead_or_retry,
            },
            "open_reconciliation_exceptions": open_exceptions,
            "alerts": [
                {
                    "id": a.id,
                    "event_type": a.event_type,
                    "subject": a.subject,
                    "message": a.message_body,
                    "metadata": a.metadata_json or {},
                    "status": a.status,
                    "created_at": a.created_at,
                }
                for a in alerts
            ],
        }

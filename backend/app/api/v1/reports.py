from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import TenantContext, require_any_permission, require_permission
from app.models.reports import GeneratedReport, ReportSchedule
from app.services.audit_service import AuditService
from app.services.reporting_service import ReportingService, SUPPORTED_REPORT_TYPES

router = APIRouter(prefix="/reports", tags=["Financial Reports & Exports"])


class CreateReportScheduleRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    report_type: str = Field(
        default="DAILY_COLLECTIONS",
        description="DAILY_COLLECTIONS, WEEKLY_SUMMARY, MONTHLY_STATEMENT, RECONCILIATION_REPORT, AGED_RECEIVABLES, VAT_SUMMARY, TRIAL_BALANCE",
    )
    frequency: str = Field(default="DAILY", description="DAILY, WEEKLY, MONTHLY")
    export_format: str = Field(default="PDF", description="PDF or CSV")
    recipients: List[str] = Field(default_factory=list)
    is_active: bool = True


class UpdateReportScheduleRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    frequency: Optional[str] = None
    export_format: Optional[str] = None
    recipients: Optional[List[str]] = None
    is_active: Optional[bool] = None


def _serialize_schedule(s: ReportSchedule) -> Dict[str, Any]:
    return {
        "id": s.id,
        "name": s.name,
        "report_type": s.report_type,
        "frequency": s.frequency,
        "export_format": s.export_format,
        "recipients": s.recipients_json or [],
        "is_active": s.is_active,
        "last_sent_at": s.last_sent_at,
        "next_run_at": s.next_run_at,
        "last_status": s.last_status,
        "last_error": s.last_error,
        "created_at": s.created_at,
    }


def _serialize_generated(r: GeneratedReport) -> Dict[str, Any]:
    return {
        "id": r.id,
        "schedule_id": r.schedule_id,
        "report_type": r.report_type,
        "export_format": r.export_format,
        "period_start": r.period_start,
        "period_end": r.period_end,
        "row_count": r.row_count,
        "file_checksum": r.file_checksum,
        "summary": r.summary_json or {},
        "delivered_to": r.delivered_to_json or [],
        "status": r.status,
        "error_message": r.error_message,
        "created_at": r.created_at,
    }


@router.get("/daily-summary")
async def get_daily_summary_report(
    target_date: Optional[date] = Query(None),
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns live database-computed daily collections, reconciliation, and eTIMS summary."""
    return await ReportingService.get_daily_summary(
        db=db,
        tenant_id=context.tenant_id,
        target_date=target_date,
    )


@router.get("/preview")
async def preview_report(
    report_type: str = Query("DAILY_COLLECTIONS"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns structured JSON preview dataset for any supported financial report."""
    try:
        ds = await ReportingService.build_report_dataset(
            db=db,
            tenant_id=context.tenant_id,
            report_type=report_type,
            start_date=start_date,
            end_date=end_date,
        )
        return {
            "report_type": ds["report_type"],
            "title": ds["title"],
            "period_start": ds["period_start"],
            "period_end": ds["period_end"],
            "summary": ds["summary"],
            "headers": ds["headers"],
            "rows": ds["rows"],
            "footer_note": ds.get("footer_note"),
        }
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/export")
async def export_report(
    report_type: str = Query(...),
    export_format: str = Query("PDF", description="PDF or CSV"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db),
):
    """Generates and streams a real PDF or CSV report file with audit tracking."""
    try:
        _, content, filename, mime_type, _ = await ReportingService.generate_and_record_report(
            db=db,
            tenant_id=context.tenant_id,
            report_type=report_type,
            export_format=export_format,
            start_date=start_date,
            end_date=end_date,
            generated_by=context.user_id,
            commit=True,
        )
        return Response(
            content=content,
            media_type=mime_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/history")
async def list_generated_reports(
    limit: int = Query(30, ge=1, le=200),
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists previously exported or scheduled generated reports for this tenant."""
    rows = (
        await db.execute(
            select(GeneratedReport)
            .where(GeneratedReport.tenant_id == context.tenant_id)
            .order_by(GeneratedReport.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    return [_serialize_generated(r) for r in rows]


@router.get("/schedules")
async def list_report_schedules(
    context: TenantContext = Depends(require_permission("report:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists scheduled automated report rules configured for the tenant."""
    rows = (
        await db.execute(
            select(ReportSchedule)
            .where(ReportSchedule.tenant_id == context.tenant_id)
            .order_by(ReportSchedule.created_at.desc())
        )
    ).scalars().all()
    return [_serialize_schedule(s) for s in rows]


@router.post("/schedules", status_code=status.HTTP_201_CREATED)
async def create_report_schedule(
    data: CreateReportScheduleRequest,
    context: TenantContext = Depends(require_any_permission("report:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Creates a recurring daily, weekly, or monthly automated report schedule."""
    rt = data.report_type.strip().upper()
    if rt not in SUPPORTED_REPORT_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported report_type: {rt}")
    freq = data.frequency.strip().upper()
    if freq not in ("DAILY", "WEEKLY", "MONTHLY"):
        raise HTTPException(status_code=400, detail="frequency must be DAILY, WEEKLY, or MONTHLY.")
    fmt = data.export_format.strip().upper()
    if fmt not in ("PDF", "CSV"):
        raise HTTPException(status_code=400, detail="export_format must be PDF or CSV.")

    recipients = [r.strip() for r in data.recipients if r and r.strip()]
    now_utc = datetime.now(timezone.utc)
    sched = ReportSchedule(
        tenant_id=context.tenant_id,
        name=data.name.strip(),
        report_type=rt,
        frequency=freq,
        export_format=fmt,
        recipients_json=recipients,
        is_active=data.is_active,
        next_run_at=ReportingService.compute_next_schedule_run(freq, now_utc),
        created_by=context.user_id,
    )
    db.add(sched)
    await db.flush()
    await AuditService.log_event(
        db=db,
        action="REPORT_SCHEDULE_CREATED",
        resource_type="report_schedule",
        resource_id=sched.id,
        tenant_id=context.tenant_id,
        actor_id=context.user_id,
        details={"report_type": rt, "frequency": freq, "export_format": fmt},
    )
    await db.commit()
    await db.refresh(sched)
    return _serialize_schedule(sched)


@router.patch("/schedules/{schedule_id}")
async def update_report_schedule(
    schedule_id: str,
    data: UpdateReportScheduleRequest,
    context: TenantContext = Depends(require_any_permission("report:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    sched = (
        await db.execute(
            select(ReportSchedule).where(
                ReportSchedule.id == schedule_id,
                ReportSchedule.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not sched:
        raise HTTPException(status_code=404, detail="Report schedule not found.")

    if data.name is not None:
        sched.name = data.name.strip()
    if data.frequency is not None:
        freq = data.frequency.strip().upper()
        if freq not in ("DAILY", "WEEKLY", "MONTHLY"):
            raise HTTPException(status_code=400, detail="Invalid frequency.")
        sched.frequency = freq
    if data.export_format is not None:
        fmt = data.export_format.strip().upper()
        if fmt not in ("PDF", "CSV"):
            raise HTTPException(status_code=400, detail="Invalid export_format.")
        sched.export_format = fmt
    if data.recipients is not None:
        sched.recipients_json = [r.strip() for r in data.recipients if r and r.strip()]
    if data.is_active is not None:
        sched.is_active = data.is_active

    await db.commit()
    await db.refresh(sched)
    return _serialize_schedule(sched)


@router.delete("/schedules/{schedule_id}")
async def delete_report_schedule(
    schedule_id: str,
    context: TenantContext = Depends(require_any_permission("report:manage", "tenant:manage")),
    db: AsyncSession = Depends(get_db),
):
    sched = (
        await db.execute(
            select(ReportSchedule).where(
                ReportSchedule.id == schedule_id,
                ReportSchedule.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not sched:
        raise HTTPException(status_code=404, detail="Report schedule not found.")
    await db.delete(sched)
    await db.commit()
    return {"status": "deleted", "id": schedule_id}


@router.post("/schedules/{schedule_id}/send-now")
async def send_scheduled_report_now(
    schedule_id: str,
    context: TenantContext = Depends(require_any_permission("report:manage", "tenant:manage", "automation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Generates and immediately emails the specified scheduled report."""
    sched = (
        await db.execute(
            select(ReportSchedule).where(
                ReportSchedule.id == schedule_id,
                ReportSchedule.tenant_id == context.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if not sched:
        raise HTTPException(status_code=404, detail="Report schedule not found.")

    rec = await ReportingService.execute_schedule(
        db=db,
        schedule=sched,
        actor_id=context.user_id,
        commit=True,
    )
    return _serialize_generated(rec)

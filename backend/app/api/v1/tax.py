from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.dependencies import TenantContext, require_any_permission, require_permission
from app.models.invoices import Invoice
from app.models.tax import TaxConfiguration, TaxSubmission
from app.services.etims_queue_service import EtimsQueueService

router = APIRouter(prefix="/tax", tags=["Tax & eTIMS Compliance"])


class EnqueueEtimsRequest(BaseModel):
    invoice_id: Optional[str] = None


def _serialize_submission(s: TaxSubmission, inv: Optional[Invoice] = None) -> Dict[str, Any]:
    return {
        "id": s.id,
        "invoice_id": s.invoice_id,
        "invoice_number": inv.invoice_number if inv else None,
        "provider": s.provider,
        "adapter_mode": s.adapter_mode,
        "status": s.status,
        "attempt_count": s.attempt_count,
        "max_attempts": s.max_attempts,
        "next_retry_at": s.next_retry_at,
        "last_attempt_at": s.last_attempt_at,
        "control_number": s.control_number,
        "qr_code_url": s.qr_code_url,
        "error_message": s.error_message,
        "submitted_at": s.submitted_at or s.created_at,
        "created_at": s.created_at,
    }


@router.get("/configurations")
async def list_tax_configurations(
    context: TenantContext = Depends(require_permission("tax:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Lists configured tax rates (16% Standard VAT, Zero-Rated, Exempt)."""
    stmt = (
        select(TaxConfiguration)
        .where(TaxConfiguration.tenant_id == context.tenant_id)
        .order_by(TaxConfiguration.rate.desc())
    )
    res = await db.execute(stmt)
    configs = res.scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "code": c.code,
            "rate": str(c.rate),
            "is_default": c.is_default,
            "is_active": c.is_active,
        }
        for c in configs
    ]


@router.get("/submissions")
async def list_tax_submissions(
    status_filter: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_permission("etims:review")),
    db: AsyncSession = Depends(get_db),
):
    """Lists historical eTIMS tax submissions, queue items, and manual records."""
    stmt = select(TaxSubmission).where(TaxSubmission.tenant_id == context.tenant_id)
    if status_filter and status_filter.upper() != "ALL":
        stmt = stmt.where(TaxSubmission.status == status_filter.upper())
    stmt = stmt.order_by(TaxSubmission.created_at.desc()).offset(offset).limit(limit)
    submissions = list((await db.execute(stmt)).scalars().all())

    inv_ids = {s.invoice_id for s in submissions}
    inv_map: Dict[str, Invoice] = {}
    if inv_ids:
        invs = (
            await db.execute(
                select(Invoice).where(Invoice.tenant_id == context.tenant_id, Invoice.id.in_(inv_ids))
            )
        ).scalars().all()
        inv_map = {inv.id: inv for inv in invs}

    return [_serialize_submission(s, inv_map.get(s.invoice_id)) for s in submissions]


@router.get("/etims/summary")
async def get_etims_queue_summary(
    context: TenantContext = Depends(require_any_permission("etims:review", "tax:manage", "invoice:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns active eTIMS adapter mode (MANUAL/OSCU/VSCU) and submission queue counts."""
    return await EtimsQueueService.get_queue_summary(db=db, tenant_id=context.tenant_id)


@router.post("/etims/queue/enqueue")
async def enqueue_etims_invoices(
    payload: Optional[EnqueueEtimsRequest] = None,
    context: TenantContext = Depends(require_any_permission("etims:review", "etims:record_manual")),
    db: AsyncSession = Depends(get_db),
):
    """Enqueues an issued invoice (or all eligible issued invoices) into the eTIMS queue."""
    if payload and payload.invoice_id:
        try:
            sub, created = await EtimsQueueService.enqueue_invoice(
                db=db,
                tenant_id=context.tenant_id,
                invoice_id=payload.invoice_id,
                commit=True,
            )
            return {"enqueued": 1 if created else 0, "submission": _serialize_submission(sub)}
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    return await EtimsQueueService.enqueue_eligible_invoices(
        db=db,
        tenant_id=context.tenant_id,
        commit=True,
    )


@router.post("/etims/queue/process")
async def process_etims_queue_now(
    context: TenantContext = Depends(require_any_permission("etims:review", "automation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Processes due PENDING/RETRYING eTIMS queue items using configured adapter."""
    return await EtimsQueueService.process_queue(
        db=db,
        tenant_id=context.tenant_id,
        commit=True,
    )


@router.post("/etims/submissions/{submission_id}/retry")
async def retry_etims_submission(
    submission_id: str,
    context: TenantContext = Depends(require_any_permission("etims:review", "automation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Re-queues and processes a failed or rejected eTIMS queue item."""
    try:
        sub = await EtimsQueueService.retry_submission(
            db=db,
            tenant_id=context.tenant_id,
            submission_id=submission_id,
            actor_id=context.user_id,
        )
        return _serialize_submission(sub)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

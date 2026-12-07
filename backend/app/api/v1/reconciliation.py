from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.dependencies import TenantContext, require_permission
from app.models.reconciliation import (
    ReconciliationRun,
    ReconciliationMatch,
    ReconciliationException,
)
from app.schemas.reconciliation import (
    ReconciliationRunCreate,
    ReconciliationRunResponse,
    ReconciliationMatchResponse,
    ReconciliationMetricsResponse,
    ReconciliationExceptionResponse,
    ExceptionResolveRequest,
)
from app.services.reconciliation_service import ReconciliationService

router = APIRouter(prefix="/reconciliation", tags=["Reconciliation Engine"])


@router.post("/runs", response_model=ReconciliationRunResponse, status_code=status.HTTP_201_CREATED)
async def trigger_reconciliation_run(
    run_params: Optional[ReconciliationRunCreate] = None,
    context: TenantContext = Depends(require_permission("reconciliation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Triggers an on-demand 5-tier deterministic reconciliation matching run."""
    date_window = run_params.date_window_days if run_params else 3
    run = await ReconciliationService.run_reconciliation(
        db=db,
        tenant_id=context.tenant_id,
        run_type="MANUAL",
        date_window_days=date_window,
        user_id=context.user_id,
    )
    return run


@router.get("/runs", response_model=List[ReconciliationRunResponse])
async def list_reconciliation_runs(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists past reconciliation runs for this tenant."""
    stmt = (
        select(ReconciliationRun)
        .where(ReconciliationRun.tenant_id == context.tenant_id)
        .order_by(ReconciliationRun.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@router.get("/runs/{run_id}", response_model=ReconciliationRunResponse)
async def get_reconciliation_run(
    run_id: str,
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db),
):
    """Retrieves specific reconciliation run details."""
    stmt = (
        select(ReconciliationRun)
        .where(
            ReconciliationRun.id == run_id,
            ReconciliationRun.tenant_id == context.tenant_id,
        )
    )
    res = await db.execute(stmt)
    run = res.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Reconciliation run not found")
    return run


@router.get("/matches", response_model=List[ReconciliationMatchResponse])
async def list_matches(
    run_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists successful reconciliation matches and allocations."""
    stmt = select(ReconciliationMatch).where(ReconciliationMatch.tenant_id == context.tenant_id)
    if run_id:
        stmt = stmt.where(ReconciliationMatch.run_id == run_id)
    stmt = stmt.order_by(ReconciliationMatch.created_at.desc()).offset(offset).limit(limit)
    res = await db.execute(stmt)
    return res.scalars().all()


@router.get("/metrics", response_model=ReconciliationMetricsResponse)
async def get_reconciliation_metrics(
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db),
):
    """Returns reconciliation observability metrics: auto-match %, exception count, avg match latency."""
    return await ReconciliationService.get_reconciliation_metrics(db=db, tenant_id=context.tenant_id)


@router.post("/eod-settlement")
async def trigger_eod_settlement_reconciliation(
    target_date: Optional[date] = Query(None, description="YYYY-MM-DD (defaults to today UTC)"),
    context: TenantContext = Depends(require_permission("reconciliation:run")),
    db: AsyncSession = Depends(get_db),
):
    """Runs end-of-day three-way settlement & drift check (Tuma vs GL vs Bank CSV)."""
    return await ReconciliationService.run_eod_settlement_reconciliation(
        db=db,
        tenant_id=context.tenant_id,
        target_date=target_date,
        user_id=context.user_id,
    )


@router.get("/exceptions", response_model=List[ReconciliationExceptionResponse])
async def list_exceptions(
    status_filter: Optional[str] = Query("OPEN", description="OPEN, SUGGESTED, RESOLVED, DISMISSED, or ALL"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_permission("reconciliation:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists reconciliation exceptions and suggested matches in the human review queue."""
    stmt = select(ReconciliationException).where(ReconciliationException.tenant_id == context.tenant_id)
    if status_filter:
        upper = status_filter.upper()
        if upper == "SUGGESTED":
            stmt = stmt.where(
                ReconciliationException.status == "OPEN",
                ReconciliationException.outcome == "SUGGESTED",
            )
        elif upper != "ALL":
            stmt = stmt.where(ReconciliationException.status == upper)
    stmt = stmt.order_by(ReconciliationException.created_at.desc()).offset(offset).limit(limit)
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/exceptions/{exception_id}/approve-suggested", response_model=ReconciliationExceptionResponse)
async def approve_suggested_match(
    exception_id: str,
    notes: Optional[str] = Body(None, embed=True),
    context: TenantContext = Depends(require_permission("reconciliation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """One-click approval of a SUGGESTED reconciliation match with full ledger posting and audit log."""
    try:
        return await ReconciliationService.resolve_exception(
            db=db,
            tenant_id=context.tenant_id,
            exception_id=exception_id,
            action="ALLOCATE_INVOICE",
            invoice_id=None,
            resolution_notes=(notes or "One-click approval of suggested reconciliation match")[:500],
            user_id=context.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/exceptions/{exception_id}/resolve", response_model=ReconciliationExceptionResponse)
async def resolve_exception(
    exception_id: str,
    payload: ExceptionResolveRequest,
    context: TenantContext = Depends(require_permission("reconciliation:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Manually resolves an exception with full audit tracking."""
    try:
        resolved = await ReconciliationService.resolve_exception(
            db=db,
            tenant_id=context.tenant_id,
            exception_id=exception_id,
            action=payload.action,
            invoice_id=payload.invoice_id,
            resolution_notes=payload.resolution_notes,
            user_id=context.user_id,
        )
        return resolved
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

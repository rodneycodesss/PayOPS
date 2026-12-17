import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, TenantMixin


class ReportSchedule(Base, TimestampMixin, TenantMixin):
    """Per-tenant scheduled financial report distribution rules (replaces n8n WF12)."""

    __tablename__ = "report_schedules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # DAILY_COLLECTIONS, WEEKLY_SUMMARY, MONTHLY_STATEMENT, RECONCILIATION_REPORT, AGED_RECEIVABLES, VAT_SUMMARY, TRIAL_BALANCE
    report_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # DAILY, WEEKLY, MONTHLY
    frequency: Mapped[str] = mapped_column(String(20), nullable=False, default="DAILY")
    # PDF, CSV
    export_format: Mapped[str] = mapped_column(String(10), nullable=False, default="PDF")

    recipients_json: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    last_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)

    __table_args__ = (
        Index("ix_report_schedules_due", "tenant_id", "is_active", "next_run_at"),
    )


class GeneratedReport(Base, TimestampMixin, TenantMixin):
    """Immutable audit record of generated CSV/PDF financial reports."""

    __tablename__ = "generated_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    schedule_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("report_schedules.id", ondelete="SET NULL"), nullable=True, index=True
    )

    report_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    export_format: Mapped[str] = mapped_column(String(10), nullable=False)
    period_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    period_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    summary_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    delivered_to_json: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)

    # GENERATED, DELIVERED, FAILED
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="GENERATED", index=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    generated_by: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)

    __table_args__ = (
        Index("ix_generated_reports_tenant_created", "tenant_id", "created_at"),
    )

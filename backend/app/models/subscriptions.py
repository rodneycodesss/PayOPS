import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, TenantMixin


class TenantSubscription(Base, TimestampMixin, TenantMixin):
    """
    Authoritative per-tenant subscription plan, 14-day / KSh 80K free trial state,
    warning timestamps, and auto-restriction tracking.
    """

    __tablename__ = "tenant_subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # FREE_TRIAL | STARTER | BUSINESS | GROWTH | SCALE
    plan_code: Mapped[str] = mapped_column(String(40), default="FREE_TRIAL", nullable=False, index=True)
    # TRIALING | ACTIVE | PAST_DUE | RESTRICTED | CANCELLED
    status: Mapped[str] = mapped_column(String(40), default="TRIALING", nullable=False, index=True)

    trial_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    trial_ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc) + timedelta(days=14),
        nullable=False,
    )
    trial_collection_cap_kes: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("80000.00"), nullable=False
    )

    trial_warning_80pct_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_warning_expiry_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_restricted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    restriction_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sms_quota_override: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class SmsUsageMonthly(Base, TimestampMixin, TenantMixin):
    """Tracks per-tenant monthly outbound SMS count against plan quotas."""

    __tablename__ = "sms_usage_monthly"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    sms_sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_limit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "period_ym", name="uq_sms_usage_tenant_period"),
        Index("ix_sms_usage_tenant_period", "tenant_id", "period_ym"),
    )

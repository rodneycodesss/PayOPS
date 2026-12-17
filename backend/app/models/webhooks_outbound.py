import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, TenantMixin


class TenantWebhookEndpoint(Base, TimestampMixin, TenantMixin):
    """Per-tenant outbound webhook subscription with Fernet-encrypted HMAC signing secret."""

    __tablename__ = "tenant_webhook_endpoints"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    subscribed_events: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)

    signing_secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    secret_hint: Mapped[str] = mapped_column(String(24), nullable=False)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)

    __table_args__ = (
        Index("ix_tenant_webhook_endpoints_active", "tenant_id", "is_active"),
    )


class OutboundWebhookDelivery(Base, TimestampMixin, TenantMixin):
    """Durable outbound webhook delivery log with exponential backoff & replay support."""

    __tablename__ = "outbound_webhook_deliveries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    endpoint_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenant_webhook_endpoints.id", ondelete="CASCADE"), nullable=False, index=True
    )

    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(120), nullable=False)

    payload_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_text: Mapped[str] = mapped_column(Text, nullable=False)
    signature_header: Mapped[str] = mapped_column(String(160), nullable=False)

    # PENDING, DELIVERED, RETRYING, FAILED, DEAD
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    response_status_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    response_body_excerpt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("endpoint_id", "event_id", name="uq_outbound_webhook_endpoint_event"),
        Index("ix_outbound_webhook_deliveries_tenant_status", "tenant_id", "status", "created_at"),
        Index("ix_outbound_webhook_deliveries_retry", "status", "next_retry_at"),
    )

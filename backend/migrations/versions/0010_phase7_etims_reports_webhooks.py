"""Add Phase 7 eTIMS queue columns, report schedules, generated reports, and outbound webhooks

Revision ID: 0010_phase7_etims_reports_webhooks
Revises: 0009_phase6_billing_dunning
Create Date: 2026-12-17 14:35:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0010_phase7_etims_reports_webhooks"
down_revision: Union[str, None] = "0009_phase6_billing_dunning"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend tax_submissions with queue, retry & OSCU/VSCU tracking fields
    with op.batch_alter_table("tax_submissions") as batch_op:
        batch_op.add_column(
            sa.Column("adapter_mode", sa.String(30), nullable=False, server_default="MANUAL")
        )
        batch_op.add_column(
            sa.Column("idempotency_key", sa.String(120), nullable=True)
        )
        batch_op.add_column(
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.add_column(
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5")
        )
        batch_op.add_column(
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.create_unique_constraint(
            "uq_tax_sub_tenant_idem",
            ["tenant_id", "idempotency_key"],
        )
    op.create_index("ix_tax_submissions_idempotency_key", "tax_submissions", ["idempotency_key"])
    op.create_index("ix_tax_submissions_queue", "tax_submissions", ["status", "next_retry_at"])

    # 2. Scheduled Reports & Generated Reports Audit Tables
    op.create_table(
        "report_schedules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("report_type", sa.String(50), nullable=False),
        sa.Column("frequency", sa.String(20), nullable=False, server_default="DAILY"),
        sa.Column("export_format", sa.String(10), nullable=False, server_default="PDF"),
        sa.Column("recipients_json", sa.JSON(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(30), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_report_schedules_tenant_id", "report_schedules", ["tenant_id"])
    op.create_index("ix_report_schedules_report_type", "report_schedules", ["report_type"])
    op.create_index("ix_report_schedules_due", "report_schedules", ["tenant_id", "is_active", "next_run_at"])

    op.create_table(
        "generated_reports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "schedule_id",
            sa.String(36),
            sa.ForeignKey("report_schedules.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("report_type", sa.String(50), nullable=False),
        sa.Column("export_format", sa.String(10), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("file_checksum", sa.String(64), nullable=False),
        sa.Column("summary_json", sa.JSON(), nullable=True),
        sa.Column("delivered_to_json", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="GENERATED"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("generated_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_generated_reports_tenant_id", "generated_reports", ["tenant_id"])
    op.create_index("ix_generated_reports_schedule_id", "generated_reports", ["schedule_id"])
    op.create_index("ix_generated_reports_report_type", "generated_reports", ["report_type"])
    op.create_index("ix_generated_reports_status", "generated_reports", ["status"])
    op.create_index("ix_generated_reports_tenant_created", "generated_reports", ["tenant_id", "created_at"])

    # 3. Tenant Outbound Webhook Endpoints & Deliveries
    op.create_table(
        "tenant_webhook_endpoints",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("url", sa.String(500), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("subscribed_events", sa.JSON(), nullable=False),
        sa.Column("signing_secret_encrypted", sa.Text(), nullable=False),
        sa.Column("secret_hint", sa.String(24), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tenant_webhook_endpoints_tenant_id", "tenant_webhook_endpoints", ["tenant_id"])
    op.create_index("ix_tenant_webhook_endpoints_is_active", "tenant_webhook_endpoints", ["is_active"])
    op.create_index("ix_tenant_webhook_endpoints_active", "tenant_webhook_endpoints", ["tenant_id", "is_active"])

    op.create_table(
        "outbound_webhook_deliveries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "endpoint_id",
            sa.String(36),
            sa.ForeignKey("tenant_webhook_endpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(80), nullable=False),
        sa.Column("event_id", sa.String(120), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("payload_text", sa.Text(), nullable=False),
        sa.Column("signature_header", sa.String(160), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("response_status_code", sa.Integer(), nullable=True),
        sa.Column("response_body_excerpt", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("endpoint_id", "event_id", name="uq_outbound_webhook_endpoint_event"),
    )
    op.create_index("ix_outbound_webhook_deliveries_tenant_id", "outbound_webhook_deliveries", ["tenant_id"])
    op.create_index("ix_outbound_webhook_deliveries_endpoint_id", "outbound_webhook_deliveries", ["endpoint_id"])
    op.create_index("ix_outbound_webhook_deliveries_event_type", "outbound_webhook_deliveries", ["event_type"])
    op.create_index("ix_outbound_webhook_deliveries_status", "outbound_webhook_deliveries", ["status"])
    op.create_index(
        "ix_outbound_webhook_deliveries_tenant_status",
        "outbound_webhook_deliveries",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "ix_outbound_webhook_deliveries_retry",
        "outbound_webhook_deliveries",
        ["status", "next_retry_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_outbound_webhook_deliveries_retry", table_name="outbound_webhook_deliveries")
    op.drop_index("ix_outbound_webhook_deliveries_tenant_status", table_name="outbound_webhook_deliveries")
    op.drop_index("ix_outbound_webhook_deliveries_status", table_name="outbound_webhook_deliveries")
    op.drop_index("ix_outbound_webhook_deliveries_event_type", table_name="outbound_webhook_deliveries")
    op.drop_index("ix_outbound_webhook_deliveries_endpoint_id", table_name="outbound_webhook_deliveries")
    op.drop_index("ix_outbound_webhook_deliveries_tenant_id", table_name="outbound_webhook_deliveries")
    op.drop_table("outbound_webhook_deliveries")

    op.drop_index("ix_tenant_webhook_endpoints_active", table_name="tenant_webhook_endpoints")
    op.drop_index("ix_tenant_webhook_endpoints_is_active", table_name="tenant_webhook_endpoints")
    op.drop_index("ix_tenant_webhook_endpoints_tenant_id", table_name="tenant_webhook_endpoints")
    op.drop_table("tenant_webhook_endpoints")

    op.drop_index("ix_generated_reports_tenant_created", table_name="generated_reports")
    op.drop_index("ix_generated_reports_status", table_name="generated_reports")
    op.drop_index("ix_generated_reports_report_type", table_name="generated_reports")
    op.drop_index("ix_generated_reports_schedule_id", table_name="generated_reports")
    op.drop_index("ix_generated_reports_tenant_id", table_name="generated_reports")
    op.drop_table("generated_reports")

    op.drop_index("ix_report_schedules_due", table_name="report_schedules")
    op.drop_index("ix_report_schedules_report_type", table_name="report_schedules")
    op.drop_index("ix_report_schedules_tenant_id", table_name="report_schedules")
    op.drop_table("report_schedules")

    op.drop_index("ix_tax_submissions_queue", table_name="tax_submissions")
    op.drop_index("ix_tax_submissions_idempotency_key", table_name="tax_submissions")
    with op.batch_alter_table("tax_submissions") as batch_op:
        batch_op.drop_constraint("uq_tax_sub_tenant_idem", type_="unique")
        batch_op.drop_column("last_attempt_at")
        batch_op.drop_column("next_retry_at")
        batch_op.drop_column("max_attempts")
        batch_op.drop_column("attempt_count")
        batch_op.drop_column("idempotency_key")
        batch_op.drop_column("adapter_mode")

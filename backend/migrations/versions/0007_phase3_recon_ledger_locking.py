"""Add optimistic locking, financial check constraints, reconciliation scoring/suggested columns, and PG balance trigger

Revision ID: 0007_phase3_recon_ledger_locking
Revises: 0006_phase2_webhook_and_ingest
Create Date: 2026-12-08 00:46:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0007_phase3_recon_ledger_locking"
down_revision: Union[str, None] = "0006_phase2_webhook_and_ingest"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Customers: optional account_number + optimistic locking version
    with op.batch_alter_table("customers") as batch_op:
        batch_op.add_column(sa.Column("account_number", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        batch_op.create_index("ix_customers_account_number", ["account_number"])

    # 2. Invoices: optimistic locking version + non-negative amounts check constraint
    with op.batch_alter_table("invoices") as batch_op:
        batch_op.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        batch_op.create_check_constraint(
            "ck_invoices_amounts_non_negative",
            "total_amount >= 0 AND paid_amount >= 0",
        )

    # 3. Payments: optimistic locking version + positive/non-negative check constraints
    with op.batch_alter_table("payments") as batch_op:
        batch_op.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        batch_op.create_check_constraint("ck_payments_amount_positive", "amount > 0")
        batch_op.create_check_constraint(
            "ck_payments_alloc_non_negative",
            "allocated_amount >= 0 AND unallocated_amount >= 0",
        )

    # 4. LedgerEntries: entry_type + positive amount check constraints
    with op.batch_alter_table("ledger_entries") as batch_op:
        batch_op.create_check_constraint("ck_ledger_entry_type", "entry_type IN ('DEBIT', 'CREDIT')")
        batch_op.create_check_constraint("ck_ledger_amount_positive", "amount > 0")

    # 5. ReconciliationMatches: confidence_score, outcome, ledger link, reasons, timing
    with op.batch_alter_table("reconciliation_matches") as batch_op:
        batch_op.add_column(
            sa.Column("confidence_score", sa.Numeric(5, 4), nullable=False, server_default="1.0000")
        )
        batch_op.add_column(
            sa.Column("outcome", sa.String(30), nullable=False, server_default="MATCHED")
        )
        batch_op.add_column(sa.Column("journal_entry_id", sa.String(36), nullable=True))
        batch_op.add_column(sa.Column("match_reasons", sa.JSON(), nullable=True))
        batch_op.add_column(
            sa.Column("is_late_payment", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("time_to_match_seconds", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_reconciliation_matches_journal_entry_id",
            "journal_entries",
            ["journal_entry_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_reconciliation_matches_journal_entry_id", ["journal_entry_id"])

    # 6. ReconciliationExceptions: outcome, suggested match fields, score & reasons
    with op.batch_alter_table("reconciliation_exceptions") as batch_op:
        batch_op.add_column(
            sa.Column("outcome", sa.String(30), nullable=False, server_default="UNMATCHED")
        )
        batch_op.add_column(sa.Column("suggested_invoice_id", sa.String(36), nullable=True))
        batch_op.add_column(sa.Column("suggested_rule", sa.String(100), nullable=True))
        batch_op.add_column(sa.Column("confidence_score", sa.Numeric(5, 4), nullable=True))
        batch_op.add_column(sa.Column("match_reasons", sa.JSON(), nullable=True))
        batch_op.create_foreign_key(
            "fk_reconciliation_exceptions_suggested_invoice_id",
            "invoices",
            ["suggested_invoice_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "ix_reconciliation_exceptions_suggested_invoice_id", ["suggested_invoice_id"]
        )

    # 7. PostgreSQL deferred constraint trigger enforcing debits == credits per POSTED journal
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION fn_enforce_journal_balance()
            RETURNS TRIGGER AS $$
            DECLARE
                v_journal_id VARCHAR(36);
                v_status VARCHAR(50);
                v_debits NUMERIC(18, 2);
                v_credits NUMERIC(18, 2);
                v_lines INTEGER;
            BEGIN
                IF TG_TABLE_NAME = 'ledger_entries' THEN
                    v_journal_id := COALESCE(NEW.journal_entry_id, OLD.journal_entry_id);
                ELSE
                    v_journal_id := COALESCE(NEW.id, OLD.id);
                END IF;

                SELECT status INTO v_status FROM journal_entries WHERE id = v_journal_id;
                IF v_status IS NULL OR v_status <> 'POSTED' THEN
                    RETURN NULL;
                END IF;

                SELECT
                    COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount ELSE 0 END), 0),
                    COUNT(*)
                INTO v_debits, v_credits, v_lines
                FROM ledger_entries
                WHERE journal_entry_id = v_journal_id;

                IF v_lines < 2 OR v_debits <> v_credits THEN
                    RAISE EXCEPTION 'Journal % violates double-entry balance: lines=%, debits=%, credits=%',
                        v_journal_id, v_lines, v_debits, v_credits;
                END IF;
                RETURN NULL;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS trg_check_ledger_balance ON ledger_entries;
            CREATE CONSTRAINT TRIGGER trg_check_ledger_balance
            AFTER INSERT OR UPDATE OR DELETE ON ledger_entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION fn_enforce_journal_balance();

            DROP TRIGGER IF EXISTS trg_check_journal_posted_balance ON journal_entries;
            CREATE CONSTRAINT TRIGGER trg_check_journal_posted_balance
            AFTER INSERT OR UPDATE ON journal_entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION fn_enforce_journal_balance();
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_check_journal_posted_balance ON journal_entries;")
        op.execute("DROP TRIGGER IF EXISTS trg_check_ledger_balance ON ledger_entries;")
        op.execute("DROP FUNCTION IF EXISTS fn_enforce_journal_balance();")

    with op.batch_alter_table("reconciliation_exceptions") as batch_op:
        batch_op.drop_index("ix_reconciliation_exceptions_suggested_invoice_id")
        batch_op.drop_constraint(
            "fk_reconciliation_exceptions_suggested_invoice_id", type_="foreignkey"
        )
        batch_op.drop_column("match_reasons")
        batch_op.drop_column("confidence_score")
        batch_op.drop_column("suggested_rule")
        batch_op.drop_column("suggested_invoice_id")
        batch_op.drop_column("outcome")

    with op.batch_alter_table("reconciliation_matches") as batch_op:
        batch_op.drop_index("ix_reconciliation_matches_journal_entry_id")
        batch_op.drop_constraint(
            "fk_reconciliation_matches_journal_entry_id", type_="foreignkey"
        )
        batch_op.drop_column("time_to_match_seconds")
        batch_op.drop_column("is_late_payment")
        batch_op.drop_column("match_reasons")
        batch_op.drop_column("journal_entry_id")
        batch_op.drop_column("outcome")
        batch_op.drop_column("confidence_score")

    with op.batch_alter_table("ledger_entries") as batch_op:
        batch_op.drop_constraint("ck_ledger_amount_positive", type_="check")
        batch_op.drop_constraint("ck_ledger_entry_type", type_="check")

    with op.batch_alter_table("payments") as batch_op:
        batch_op.drop_constraint("ck_payments_alloc_non_negative", type_="check")
        batch_op.drop_constraint("ck_payments_amount_positive", type_="check")
        batch_op.drop_column("version")

    with op.batch_alter_table("invoices") as batch_op:
        batch_op.drop_constraint("ck_invoices_amounts_non_negative", type_="check")
        batch_op.drop_column("version")

    with op.batch_alter_table("customers") as batch_op:
        batch_op.drop_index("ix_customers_account_number")
        batch_op.drop_column("version")
        batch_op.drop_column("account_number")

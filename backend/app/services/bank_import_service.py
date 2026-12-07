import csv
import hashlib
import io
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.banking import BankAccount, BankTransaction
from app.schemas.banking import BankImportSummary
from app.services.bank_csv_parsers import (
    BANK_CSV_PROFILES,
    detect_bank_format,
    find_csv_header_index,
    normalize_bank_format_name,
    parse_bank_csv_row,
    parse_flexible_statement_date,
)


class BankImportService:
    """
    Parses and ingests bank statement feeds with SHA-256 row hash deduplication,
    safe handling of malformed rows, and account balance updates.
    """

    @classmethod
    def compute_row_hash(
        cls,
        bank_account_id: str,
        tx_date: date,
        reference: str,
        amount: Decimal,
        tx_type: str,
    ) -> str:
        """Computes deterministic SHA-256 hash identifying a unique bank statement line."""
        normalized = f"{bank_account_id}:{tx_date.isoformat()}:{reference.strip().upper()}:{amount:.2f}:{tx_type.strip().upper()}"
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @classmethod
    def _parse_date(cls, date_str: str) -> Optional[date]:
        """Tries multiple date formats common in Kenyan bank statements."""
        return parse_flexible_statement_date(date_str)

    @classmethod
    async def import_csv_statement(
        cls,
        db: AsyncSession,
        tenant_id: str,
        bank_account_id: str,
        csv_text: str,
        bank_format: str = "auto",
    ) -> BankImportSummary:
        """
        Processes bank statement CSV content line-by-line using per-bank column profiles.
        Safely captures malformed rows without failing the entire file,
        and prevents duplicate transactions via row hash.
        """
        requested_format = normalize_bank_format_name(bank_format)

        # 1. Verify Bank Account exists and belongs to tenant
        stmt = (
            select(BankAccount)
            .where(
                BankAccount.id == bank_account_id,
                BankAccount.tenant_id == tenant_id,
            )
        )
        res = await db.execute(stmt)
        account = res.scalar_one_or_none()
        if not account:
            raise ValueError(f"Bank account {bank_account_id} not found for this tenant")

        # 2. Parse CSV and locate header row (handles optional M-Pesa/bank metadata preamble)
        all_rows = list(csv.reader(io.StringIO(csv_text.strip()))) if csv_text and csv_text.strip() else []
        headers: Optional[List[str]] = None
        data_start_idx = 0
        resolved_format = "generic" if requested_format == "auto" else requested_format

        if all_rows:
            header_idx = find_csv_header_index(all_rows)
            raw_headers = all_rows[header_idx]
            if raw_headers and any(cell.strip() for cell in raw_headers):
                headers = [h.strip().lower().lstrip("\ufeff") for h in raw_headers]
                resolved_format = detect_bank_format(headers) if requested_format == "auto" else requested_format
                data_start_idx = header_idx + 1

        profile = BANK_CSV_PROFILES[resolved_format]
        total_rows = 0
        rows_imported = 0
        duplicates_skipped = 0
        errors: List[Dict[str, Any]] = []
        net_amount_change = Decimal("0.00")

        # Fetch existing hashes for this account to optimize deduplication
        existing_hashes_stmt = (
            select(BankTransaction.row_hash)
            .where(
                BankTransaction.tenant_id == tenant_id,
                BankTransaction.bank_account_id == bank_account_id,
            )
        )
        hash_res = await db.execute(existing_hashes_stmt)
        existing_hashes = set(hash_res.scalars().all())

        if headers is not None:
            for offset, row in enumerate(all_rows[data_start_idx:], start=data_start_idx + 1):
                if not row or not any(field.strip() for field in row):
                    continue

                total_rows += 1
                raw_line_str = ",".join(row)
                row_dict = {
                    headers[idx]: col_val.strip()
                    for idx, col_val in enumerate(row)
                    if idx < len(headers)
                }

                try:
                    parsed = parse_bank_csv_row(row=row, row_dict=row_dict, profile=profile)
                except ValueError as exc:
                    reason = str(exc)
                    lowered = reason.lower()
                    field_name = "row"
                    if "date" in lowered:
                        field_name = "date"
                    elif "reference" in lowered:
                        field_name = "reference"
                    elif "amount" in lowered:
                        field_name = "amount"
                    errors.append({
                        "line": offset,
                        "field": field_name,
                        "value": raw_line_str[:120],
                        "reason": f"{reason} on line {offset}",
                    })
                    continue

                if parsed.skip_reason:
                    continue

                row_hash = cls.compute_row_hash(
                    bank_account_id=bank_account_id,
                    tx_date=parsed.tx_date,
                    reference=parsed.reference,
                    amount=parsed.amount,
                    tx_type=parsed.tx_type,
                )

                if row_hash in existing_hashes:
                    duplicates_skipped += 1
                    continue

                tx = BankTransaction(
                    tenant_id=tenant_id,
                    bank_account_id=bank_account_id,
                    transaction_date=parsed.tx_date,
                    reference=parsed.reference,
                    description=parsed.description,
                    transaction_type=parsed.tx_type,
                    amount=parsed.amount,
                    currency=account.currency,
                    balance_after=parsed.balance_after,
                    row_hash=row_hash,
                    raw_row_data=raw_line_str,
                    is_reconciled=False,
                )
                db.add(tx)
                existing_hashes.add(row_hash)
                rows_imported += 1

                if parsed.tx_type == "CREDIT":
                    net_amount_change += parsed.amount
                else:
                    net_amount_change -= parsed.amount

        # Update account balance
        account.current_balance += net_amount_change
        await db.commit()
        await db.refresh(account)

        return BankImportSummary(
            bank_account_id=bank_account_id,
            bank_format_detected=resolved_format,
            total_rows_read=total_rows,
            rows_imported=rows_imported,
            duplicates_skipped=duplicates_skipped,
            errors_count=len(errors),
            errors=errors,
            net_amount_imported=net_amount_change,
            new_account_balance=account.current_balance,
        )

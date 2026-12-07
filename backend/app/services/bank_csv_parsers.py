"""
Per-bank CSV statement parser strategies for Kenyan collections reconciliation.

Normalizes column mappings across Equity, KCB, NCBA, Co-op, M-Pesa statements,
and generic single-amount CSVs into a single validated row structure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class BankCsvProfile:
    """Declarative column alias table for one bank statement CSV format."""

    name: str
    date_cols: Tuple[str, ...]
    reference_cols: Tuple[str, ...]
    description_cols: Tuple[str, ...]
    amount_cols: Tuple[str, ...] = ()
    type_cols: Tuple[str, ...] = ()
    credit_cols: Tuple[str, ...] = ()
    debit_cols: Tuple[str, ...] = ()
    balance_cols: Tuple[str, ...] = ()
    status_cols: Tuple[str, ...] = ()
    completed_status_values: Tuple[str, ...] = ("completed",)
    positional_fallback: bool = False


BANK_CSV_PROFILES: Dict[str, BankCsvProfile] = {
    "generic": BankCsvProfile(
        name="generic",
        date_cols=("date", "transaction date", "trans date", "value date", "completion time"),
        reference_cols=("reference", "ref", "ref no", "receipt no.", "receipt no", "transaction reference"),
        description_cols=("description", "particulars", "narrative", "narration", "details"),
        amount_cols=("amount",),
        type_cols=("type", "transaction type", "dr/cr"),
        credit_cols=("credit", "credit amount", "paid in", "money in", "deposits", "deposit"),
        debit_cols=("debit", "debit amount", "withdrawn", "money out", "withdrawals", "withdrawal"),
        balance_cols=("balance", "running balance", "book balance"),
        positional_fallback=True,
    ),
    "equity": BankCsvProfile(
        name="equity",
        date_cols=("transaction date", "trans date", "value date", "date"),
        reference_cols=("reference", "ref", "ref no", "transaction reference", "cheque no"),
        description_cols=("narrative", "particulars", "description", "details"),
        amount_cols=("amount",),
        type_cols=("type", "dr/cr"),
        credit_cols=("credit", "credit amount", "money in", "deposits"),
        debit_cols=("debit", "debit amount", "money out", "withdrawals"),
        balance_cols=("running balance", "balance"),
    ),
    "kcb": BankCsvProfile(
        name="kcb",
        date_cols=("trans date", "transaction date", "date", "value date"),
        reference_cols=("ref no", "transaction reference", "reference", "ref"),
        description_cols=("transaction details", "description", "particulars", "narration"),
        amount_cols=("amount",),
        type_cols=("type", "dr/cr"),
        credit_cols=("money in", "credit", "deposits", "credit amount"),
        debit_cols=("money out", "debit", "withdrawals", "debit amount"),
        balance_cols=("balance", "running balance"),
    ),
    "ncba": BankCsvProfile(
        name="ncba",
        date_cols=("date", "value date", "transaction date", "trans date"),
        reference_cols=("cheque/ref no", "reference", "ref no", "ref"),
        description_cols=("details", "description", "narrative", "particulars"),
        amount_cols=("amount",),
        type_cols=("type", "dr/cr"),
        credit_cols=("credit amount", "credit", "paid in", "deposits"),
        debit_cols=("debit amount", "debit", "withdrawn", "withdrawals"),
        balance_cols=("balance", "available balance"),
    ),
    "coop": BankCsvProfile(
        name="coop",
        date_cols=("trans date", "transaction date", "date", "value date"),
        reference_cols=("ref", "ref no", "reference", "doc no"),
        description_cols=("narration", "particulars", "description", "details"),
        amount_cols=("amount",),
        type_cols=("type", "dr/cr"),
        credit_cols=("credit", "money in", "deposits", "credit amount"),
        debit_cols=("debit", "money out", "withdrawals", "debit amount"),
        balance_cols=("book balance", "balance", "running balance"),
    ),
    "mpesa_statement": BankCsvProfile(
        name="mpesa_statement",
        date_cols=("completion time", "initiation time", "transaction date", "date"),
        reference_cols=("receipt no.", "receipt no", "receipt number", "reference"),
        description_cols=("details", "other party info", "description", "particulars"),
        amount_cols=(),
        type_cols=(),
        credit_cols=("paid in", "credit"),
        debit_cols=("withdrawn", "debit"),
        balance_cols=("balance",),
        status_cols=("transaction status", "status"),
        completed_status_values=("completed",),
    ),
}


@dataclass(frozen=True)
class NormalizedBankCsvRow:
    """Validated, normalized transaction parsed from a bank or M-Pesa CSV row."""

    tx_date: date
    reference: str
    description: str
    tx_type: str  # CREDIT | DEBIT
    amount: Decimal
    balance_after: Optional[Decimal]
    skip_reason: Optional[str] = None


def normalize_bank_format_name(bank_format: Optional[str]) -> str:
    """Normalize user-supplied bank format aliases to canonical profile keys."""
    raw = (bank_format or "auto").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "": "auto",
        "auto": "auto",
        "equity_bank": "equity",
        "kcb_bank": "kcb",
        "ncba_bank": "ncba",
        "co_op": "coop",
        "cooperative": "coop",
        "coop_bank": "coop",
        "mpesa": "mpesa_statement",
        "m_pesa": "mpesa_statement",
    }
    resolved = aliases.get(raw, raw)
    if resolved != "auto" and resolved not in BANK_CSV_PROFILES:
        supported = ", ".join(["auto", *BANK_CSV_PROFILES.keys()])
        raise ValueError(f"Unsupported bank_format '{bank_format}'. Supported: {supported}")
    return resolved


def is_csv_header_row(row: List[str]) -> bool:
    """Detect the real header row (skipping bank/M-Pesa banner metadata lines)."""
    normalized = {cell.strip().lower() for cell in row if cell and cell.strip()}
    if len(normalized) < 2:
        return False
    header_markers = {
        "date",
        "transaction date",
        "trans date",
        "completion time",
        "reference",
        "ref",
        "ref no",
        "receipt no.",
        "receipt no",
        "amount",
        "credit",
        "debit",
        "paid in",
        "withdrawn",
        "money in",
        "money out",
    }
    return bool(normalized & header_markers)


def detect_bank_format(headers: List[str]) -> str:
    """Infer Kenyan bank statement CSV format from lowercase header names."""
    header_set = {h.strip().lower() for h in headers if h and h.strip()}
    if {"receipt no.", "receipt no", "completion time", "paid in", "withdrawn"} & header_set:
        return "mpesa_statement"
    if {"money in", "money out", "transaction details"} & header_set:
        return "kcb"
    if {"narrative", "running balance"} & header_set:
        return "equity"
    if {"book balance", "narration"} & header_set:
        return "coop"
    if {"debit amount", "credit amount", "cheque/ref no"} & header_set:
        return "ncba"
    return "generic"


def find_csv_header_index(rows: List[List[str]]) -> int:
    """Return index of the first real CSV header row, skipping banner metadata lines."""
    scan_limit = min(len(rows), 20)
    for idx in range(scan_limit):
        if is_csv_header_row(rows[idx]):
            return idx
    for idx, row in enumerate(rows):
        if row and any(cell.strip() for cell in row):
            return idx
    return 0


def parse_flexible_statement_date(raw_value: str) -> Optional[date]:
    """Parse common Kenyan bank and M-Pesa CSV date/timestamp strings into a date."""
    value = (raw_value or "").strip()
    if not value:
        return None
    for fmt in (
        "%Y-%m-%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y",
        "%d-%m-%Y %H:%M:%S",
        "%Y/%m/%d",
        "%d-%b-%Y",
        "%d %b %Y",
        "%d %B %Y",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _clean_decimal(raw_value: str) -> Optional[Decimal]:
    cleaned = re.sub(r"KES|KSH|\$|,", "", (raw_value or "").upper()).strip()
    if not cleaned or cleaned in {"-", "--", "N/A"}:
        return None
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = f"-{cleaned[1:-1].strip()}"
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _first_non_empty(row_dict: Dict[str, str], columns: Tuple[str, ...]) -> str:
    for col in columns:
        val = (row_dict.get(col) or "").strip()
        if val:
            return val
    return ""


def parse_bank_csv_row(
    row: List[str],
    row_dict: Dict[str, str],
    profile: BankCsvProfile,
) -> NormalizedBankCsvRow:
    """
    Parse and validate a single CSV row according to the selected BankCsvProfile.
    Raises ValueError with an actionable message if required fields are invalid.
    """
    if profile.status_cols:
        status_val = _first_non_empty(row_dict, profile.status_cols).lower()
        if status_val and status_val not in profile.completed_status_values:
            return NormalizedBankCsvRow(
                tx_date=date.today(),
                reference="",
                description="",
                tx_type="CREDIT",
                amount=Decimal("0.00"),
                balance_after=None,
                skip_reason=f"Skipped non-completed transaction status '{status_val}'",
            )

    date_raw = _first_non_empty(row_dict, profile.date_cols)
    ref_raw = _first_non_empty(row_dict, profile.reference_cols)
    desc_raw = _first_non_empty(row_dict, profile.description_cols)

    if profile.positional_fallback and not date_raw:
        date_raw = row[0].strip() if len(row) > 0 else ""
    if profile.positional_fallback and not ref_raw:
        ref_raw = row[1].strip() if len(row) > 1 else ""
    if profile.positional_fallback and not desc_raw:
        desc_raw = row[2].strip() if len(row) > 2 else ""

    tx_date = parse_flexible_statement_date(date_raw)
    if not tx_date:
        raise ValueError(f"Invalid or missing date value '{date_raw}'")

    credit_val = _clean_decimal(_first_non_empty(row_dict, profile.credit_cols))
    debit_val = _clean_decimal(_first_non_empty(row_dict, profile.debit_cols))
    single_amt_raw = _first_non_empty(row_dict, profile.amount_cols)
    if profile.positional_fallback and not single_amt_raw and credit_val is None and debit_val is None:
        single_amt_raw = row[3].strip() if len(row) > 3 else ""

    tx_type: Optional[str] = None
    amount: Optional[Decimal] = None

    if credit_val is not None and credit_val > Decimal("0.00"):
        tx_type = "CREDIT"
        amount = credit_val
    elif debit_val is not None and abs(debit_val) > Decimal("0.00"):
        tx_type = "DEBIT"
        amount = abs(debit_val)
    elif credit_val is not None or debit_val is not None:
        raise ValueError("Transaction amount must be greater than zero")
    else:
        parsed_amount = _clean_decimal(single_amt_raw)
        if parsed_amount is None:
            raise ValueError(f"Invalid or missing amount value '{single_amt_raw}'")
        type_raw = _first_non_empty(row_dict, profile.type_cols)
        if profile.positional_fallback and not type_raw:
            type_raw = row[4].strip() if len(row) > 4 else ""
        type_norm = type_raw.upper()
        if type_norm in {"DR", "DEBIT", "OUT", "WITHDRAWAL"}:
            tx_type = "DEBIT"
        elif type_norm in {"CR", "CREDIT", "IN", "DEPOSIT"}:
            tx_type = "CREDIT"
        elif parsed_amount < Decimal("0.00"):
            tx_type = "DEBIT"
        else:
            tx_type = "CREDIT"
        amount = abs(parsed_amount)

    if amount <= Decimal("0.00"):
        raise ValueError("Transaction amount must be greater than zero")

    balance_raw = _first_non_empty(row_dict, profile.balance_cols)
    balance_after = _clean_decimal(balance_raw) if balance_raw else None

    if not ref_raw:
        raise ValueError("Missing transaction reference")

    return NormalizedBankCsvRow(
        tx_date=tx_date,
        reference=ref_raw[:120],
        description=(desc_raw or "Bank CSV statement entry")[:500],
        tx_type=tx_type,
        amount=amount,
        balance_after=balance_after,
    )

"""
Deterministic multi-tier reconciliation matching & fuzzy scoring pipeline.

Priority order:
1. Exact transaction reference match (R1_EXACT_TX_REF)
2. Account number / invoice number extraction (R2_EXACT_INVOICE_REF, R2_ACCOUNT_NUMBER_MATCH)
3. Phone number match + exact open invoice balance (R3_EXACT_AMOUNT_CUSTOMER)
4. Exact amount + customer/date within window (R4_EXACT_AMOUNT_DATE)
5. Fuzzy match with deterministic confidence score (R5_FUZZY_MATCH)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from difflib import SequenceMatcher
import re
from typing import Dict, List, Optional, Tuple

from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.payments import Payment


_INVOICE_CODE_RE = re.compile(r"\bINV[-_ /]?\d{2,4}(?:[-_ /]?[A-Z0-9]+)*\b", re.IGNORECASE)


@dataclass(frozen=True)
class MatchCandidateResult:
    """Outcome from evaluating one unallocated payment against open receivables."""

    status: str  # CANDIDATE | AMBIGUOUS | UNMATCHED
    invoice: Optional[Invoice]
    resolved_customer: Optional[Customer]
    rule_applied: str
    confidence_label: str  # EXACT | HIGH | MEDIUM | LOW | AMBIGUOUS
    confidence_score: Decimal
    reasons: List[str]


def normalize_kenya_phone(raw: Optional[str]) -> Optional[str]:
    """
    Canonicalize Kenyan mobile formats (07xx, 01xx, +2547xx, 2547xx) to 254XXXXXXXXX.
    Masked strings (containing '*') return None so masked receipts never false-match.
    """
    if not raw or "*" in raw:
        return None
    digits = re.sub(r"\D", "", raw.strip())
    if not digits:
        return None
    if len(digits) == 10 and digits.startswith(("07", "01")):
        return f"254{digits[1:]}"
    if len(digits) == 9 and digits.startswith(("7", "1")):
        return f"254{digits}"
    if len(digits) == 12 and digits.startswith("254"):
        return digits
    return digits


def phone_last4(raw: Optional[str]) -> Optional[str]:
    digits = re.sub(r"\D", "", (raw or ""))
    return digits[-4:] if len(digits) >= 4 else None


def normalize_code(raw: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9]", "", (raw or "").upper())


def collect_payment_narratives(payment: Payment) -> List[str]:
    """Extracts narrative / reference strings from a Payment's reference & metadata fields."""
    texts: List[str] = []
    if payment.account_reference:
        texts.append(payment.account_reference)
    if payment.metadata_json and isinstance(payment.metadata_json, dict):
        for key in ("narrative", "description", "details", "bill_ref", "account_reference", "notes"):
            val = payment.metadata_json.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val.strip())
    return texts


def extract_invoice_tokens(texts: List[str]) -> List[str]:
    tokens: List[str] = []
    for text in texts:
        for match in _INVOICE_CODE_RE.findall(text):
            norm = normalize_code(match)
            if norm and norm not in tokens:
                tokens.append(norm)
    return tokens


def evaluate_payment_candidates(
    payment: Payment,
    customer: Optional[Customer],
    open_invoices: List[Invoice],
    customers_by_id: Dict[str, Customer],
    customers_by_account: Dict[str, Customer],
    date_window_days: int = 3,
) -> MatchCandidateResult:
    """
    Applies the 5-tier deterministic matching pipeline in strict priority order.
    Caller compares returned `confidence_score` against tenant `auto_match_threshold`
    to classify MATCHED vs SUGGESTED.
    """
    if not open_invoices:
        return MatchCandidateResult(
            status="UNMATCHED",
            invoice=None,
            resolved_customer=customer,
            rule_applied="R5_MANUAL_REVIEW",
            confidence_label="LOW",
            confidence_score=Decimal("0.0000"),
            reasons=["No open invoices available"],
        )

    # --- Tier 1: Exact Transaction Reference ---
    payment_refs = {payment.provider_reference.upper().strip()}
    if payment.checkout_request_id:
        payment_refs.add(payment.checkout_request_id.upper().strip())
    payment_refs.discard("")

    t1_candidates = []
    for inv in open_invoices:
        notes_str = (inv.notes or "").upper()
        manual_ref_str = (inv.manual_recording_ref or "").upper()
        if any(pref in notes_str or pref in manual_ref_str for pref in payment_refs):
            t1_candidates.append(inv)

    if len(t1_candidates) == 1:
        matched_cust = customers_by_id.get(t1_candidates[0].customer_id) or customer
        return MatchCandidateResult(
            status="CANDIDATE",
            invoice=t1_candidates[0],
            resolved_customer=matched_cust,
            rule_applied="R1_EXACT_TX_REF",
            confidence_label="EXACT",
            confidence_score=Decimal("1.0000"),
            reasons=["Exact payment receipt/checkout reference matched invoice notes or manual ref"],
        )
    if len(t1_candidates) > 1:
        return MatchCandidateResult(
            status="AMBIGUOUS",
            invoice=None,
            resolved_customer=customer,
            rule_applied="R1_EXACT_TX_REF",
            confidence_label="AMBIGUOUS",
            confidence_score=Decimal("0.0000"),
            reasons=["Multiple open invoices reference the exact same payment transaction ID"],
        )

    # --- Tier 2: Invoice Number & Account Number Extraction ---
    narratives = collect_payment_narratives(payment)
    extracted_inv_tokens = extract_invoice_tokens(narratives)
    raw_ref_norms = [normalize_code(t) for t in narratives if len(normalize_code(t)) >= 4]

    t2_candidates: List[Invoice] = []
    for inv in open_invoices:
        clean_inv = normalize_code(inv.invoice_number)
        if not clean_inv:
            continue
        if clean_inv in extracted_inv_tokens or any(
            norm == clean_inv or clean_inv in norm or (len(norm) >= 6 and norm in clean_inv)
            for norm in raw_ref_norms
        ):
            t2_candidates.append(inv)

    if len(t2_candidates) == 1:
        matched_cust = customers_by_id.get(t2_candidates[0].customer_id) or customer
        return MatchCandidateResult(
            status="CANDIDATE",
            invoice=t2_candidates[0],
            resolved_customer=matched_cust,
            rule_applied="R2_EXACT_INVOICE_REF",
            confidence_label="HIGH",
            confidence_score=Decimal("0.9600"),
            reasons=[f"Extracted invoice reference matched {t2_candidates[0].invoice_number}"],
        )
    if len(t2_candidates) > 1:
        return MatchCandidateResult(
            status="AMBIGUOUS",
            invoice=None,
            resolved_customer=customer,
            rule_applied="R2_EXACT_INVOICE_REF",
            confidence_label="AMBIGUOUS",
            confidence_score=Decimal("0.0000"),
            reasons=["Multiple open invoices match extracted invoice reference"],
        )

    # Tier 2b: Customer account_number extraction from payment account_reference or narrative
    resolved_cust = customer
    acct_matched_customer: Optional[Customer] = None
    for norm_acct, cust_obj in customers_by_account.items():
        if any(norm_acct == norm or norm_acct in norm for norm in raw_ref_norms):
            acct_matched_customer = cust_obj
            resolved_cust = cust_obj
            break

    if acct_matched_customer:
        cust_open = [inv for inv in open_invoices if inv.customer_id == acct_matched_customer.id]
        exact_cust_open = [inv for inv in cust_open if inv.balance_due == payment.unallocated_amount]
        if len(exact_cust_open) == 1:
            return MatchCandidateResult(
                status="CANDIDATE",
                invoice=exact_cust_open[0],
                resolved_customer=acct_matched_customer,
                rule_applied="R2_ACCOUNT_NUMBER_MATCH",
                confidence_label="HIGH",
                confidence_score=Decimal("0.9500"),
                reasons=["Extracted customer account number and exact balance matched"],
            )
        if len(exact_cust_open) > 1:
            return MatchCandidateResult(
                status="AMBIGUOUS",
                invoice=None,
                resolved_customer=acct_matched_customer,
                rule_applied="R2_ACCOUNT_NUMBER_MATCH",
                confidence_label="AMBIGUOUS",
                confidence_score=Decimal("0.0000"),
                reasons=["Multiple exact-amount invoices open under matched customer account number"],
            )
        if len(cust_open) == 1:
            return MatchCandidateResult(
                status="CANDIDATE",
                invoice=cust_open[0],
                resolved_customer=acct_matched_customer,
                rule_applied="R2_ACCOUNT_NUMBER_MATCH",
                confidence_label="HIGH",
                confidence_score=Decimal("0.9200"),
                reasons=["Extracted customer account number matched sole open invoice"],
            )

    # --- Tier 3: Phone / Customer + Exact Amount (+ Time Window) ---
    pay_date = (
        payment.payment_date.date()
        if isinstance(payment.payment_date, datetime)
        else payment.payment_date
    )

    if resolved_cust:
        t3_candidates = [
            inv
            for inv in open_invoices
            if inv.customer_id == resolved_cust.id and inv.balance_due == payment.unallocated_amount
        ]
        if len(t3_candidates) == 1:
            return MatchCandidateResult(
                status="CANDIDATE",
                invoice=t3_candidates[0],
                resolved_customer=resolved_cust,
                rule_applied="R3_EXACT_AMOUNT_CUSTOMER",
                confidence_label="HIGH",
                confidence_score=Decimal("0.9300"),
                reasons=["Normalized customer/phone and exact open balance matched"],
            )
        if len(t3_candidates) > 1:
            window_filtered = [
                inv for inv in t3_candidates if abs((inv.issue_date - pay_date).days) <= date_window_days
            ]
            if len(window_filtered) == 1:
                return MatchCandidateResult(
                    status="CANDIDATE",
                    invoice=window_filtered[0],
                    resolved_customer=resolved_cust,
                    rule_applied="R3_EXACT_AMOUNT_CUSTOMER",
                    confidence_label="HIGH",
                    confidence_score=Decimal("0.9200"),
                    reasons=[
                        f"Customer + exact amount disambiguated within {date_window_days}-day window"
                    ],
                )
            return MatchCandidateResult(
                status="AMBIGUOUS",
                invoice=None,
                resolved_customer=resolved_cust,
                rule_applied="R3_EXACT_AMOUNT_CUSTOMER",
                confidence_label="AMBIGUOUS",
                confidence_score=Decimal("0.0000"),
                reasons=["Customer has multiple open invoices with the exact same balance"],
            )

    # --- Tier 4: Exact Amount and Date within Configurable Window ---
    t4_candidates = [
        inv
        for inv in open_invoices
        if inv.balance_due == payment.unallocated_amount
        and abs((inv.issue_date - pay_date).days) <= date_window_days
    ]
    if len(t4_candidates) == 1:
        matched_cust = customers_by_id.get(t4_candidates[0].customer_id) or resolved_cust
        return MatchCandidateResult(
            status="CANDIDATE",
            invoice=t4_candidates[0],
            resolved_customer=matched_cust,
            rule_applied="R4_EXACT_AMOUNT_DATE",
            confidence_label="MEDIUM",
            confidence_score=Decimal("0.9000"),
            reasons=[f"Exact amount matched open invoice within {date_window_days}-day date window"],
        )
    if len(t4_candidates) > 1:
        return MatchCandidateResult(
            status="AMBIGUOUS",
            invoice=None,
            resolved_customer=resolved_cust,
            rule_applied="R4_EXACT_AMOUNT_DATE",
            confidence_label="AMBIGUOUS",
            confidence_score=Decimal("0.0000"),
            reasons=["Multiple open invoices share exact amount inside date window"],
        )

    # --- Tier 5: Fuzzy Match with Deterministic Confidence Score ---
    scored: List[Tuple[Decimal, Invoice, Customer | None, List[str]]] = []
    pay_phone_norm = normalize_kenya_phone(payment.sender_phone)
    pay_last4 = phone_last4(payment.sender_phone)
    sender_name_norm = (payment.sender_name or "").strip().lower()
    joined_narrative = " ".join(narratives).lower().strip()
    joined_narrative_norm = normalize_code(joined_narrative)

    for inv in open_invoices:
        inv_cust = customers_by_id.get(inv.customer_id)
        score = 0.0
        reasons: List[str] = []

        # Signal A: Customer phone / account association
        if resolved_cust and inv.customer_id == resolved_cust.id:
            score += 0.38
            reasons.append("Customer/phone matched invoice owner")
        elif pay_phone_norm and inv_cust and normalize_kenya_phone(inv_cust.phone) == pay_phone_norm:
            score += 0.38
            reasons.append("Normalized sender phone matched customer")
        elif pay_last4 and inv_cust and phone_last4(inv_cust.phone) == pay_last4:
            score += 0.18
            reasons.append("Last 4 phone digits matched customer")

        # Signal B: Sender name vs Customer name fuzzy similarity
        if sender_name_norm and inv_cust and inv_cust.name:
            name_ratio = SequenceMatcher(None, sender_name_norm, inv_cust.name.lower()).ratio()
            if name_ratio >= 0.55:
                score += round(0.28 * name_ratio, 4)
                reasons.append(f"Payer name similarity {name_ratio:.2f}")

        # Signal C: Reference / narrative similarity against invoice number or customer name
        if joined_narrative_norm:
            inv_norm = normalize_code(inv.invoice_number)
            ref_ratio = SequenceMatcher(None, joined_narrative_norm, inv_norm).ratio()
            if ref_ratio >= 0.65:
                score += round(0.32 * ref_ratio, 4)
                reasons.append(f"Reference similarity to {inv.invoice_number} ({ref_ratio:.2f})")
            elif inv_cust and inv_cust.name:
                cust_words = [w for w in inv_cust.name.lower().split() if len(w) >= 3]
                if any(w in joined_narrative for w in cust_words):
                    score += 0.20
                    reasons.append("Payment narrative contains customer name")

        # Signal D: Amount proximity / valid partial ratio
        if inv.balance_due > Decimal("0.00"):
            amt_ratio = float(payment.unallocated_amount / inv.balance_due)
            if abs(amt_ratio - 1.0) <= 0.001:
                score += 0.28
                reasons.append("Exact balance match")
            elif 0.20 <= amt_ratio < 1.0:
                score += 0.20
                reasons.append(f"Valid partial payment ({amt_ratio * 100:.0f}% of balance)")
            elif 1.0 < amt_ratio <= 1.25:
                score += 0.15
                reasons.append("Minor overpayment within 25% tolerance")

        # Signal E: Date proximity
        diff_days = abs((inv.issue_date - pay_date).days)
        if diff_days <= date_window_days:
            score += 0.10
            reasons.append(f"Payment date within {date_window_days}-day window")
        elif diff_days <= 14:
            score += 0.05
            reasons.append("Payment date within 14-day proximity")

        capped = Decimal(str(round(min(score, 0.89), 4))).quantize(Decimal("0.0001"))
        if capped >= Decimal("0.5500") and reasons:
            scored.append((capped, inv, inv_cust, reasons))

    if scored:
        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_inv, best_cust, best_reasons = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else Decimal("0.0000")
        if (best_score - second_score) >= Decimal("0.0800"):
            label = "MEDIUM" if best_score >= Decimal("0.7500") else "LOW"
            return MatchCandidateResult(
                status="CANDIDATE",
                invoice=best_inv,
                resolved_customer=best_cust or resolved_cust,
                rule_applied="R5_FUZZY_MATCH",
                confidence_label=label,
                confidence_score=best_score,
                reasons=best_reasons,
            )

    return MatchCandidateResult(
        status="UNMATCHED",
        invoice=None,
        resolved_customer=resolved_cust,
        rule_applied="R5_MANUAL_REVIEW",
        confidence_label="LOW",
        confidence_score=Decimal("0.0000"),
        reasons=["No candidate met minimum confidence threshold"],
    )

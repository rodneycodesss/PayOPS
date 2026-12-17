"""
Phase 7 Financial Reporting & Scheduled Distribution Service (replaces n8n WF12):
- Live database-computed Daily Financial Summary, Weekly Summary, Monthly Statement,
  Reconciliation Report, Aged Receivables, VAT Summary, and Trial Balance.
- Publication-grade PDF (ReportLab) & UTF-8 CSV exporters.
- Recurring ReportSchedule execution (`reports.dispatch_scheduled`) delivering reports
  via native SMTP email with file attachments and immutable GeneratedReport logs.
"""

import csv
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import logging
from typing import Any, Dict, List, Optional, Tuple
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.reconciliation import ReconciliationException, ReconciliationMatch
from app.models.reports import GeneratedReport, ReportSchedule
from app.models.tax import TaxSubmission
from app.models.tenants import Tenant
from app.models.tuma import Collection
from app.services.audit_service import AuditService
from app.services.email_service import EmailService
from app.services.posting_service import PostingService


SUPPORTED_REPORT_TYPES = {
    "DAILY_COLLECTIONS",
    "WEEKLY_SUMMARY",
    "MONTHLY_STATEMENT",
    "RECONCILIATION_REPORT",
    "AGED_RECEIVABLES",
    "VAT_SUMMARY",
    "TRIAL_BALANCE",
}

SETTLED_COLLECTION_STATUSES = ("CLEARED", "MATCHED", "PARTIALLY_MATCHED")


class ReportingService:
    """Computes tenant financial reports, exports CSV/PDF, and dispatches scheduled reports."""

    @staticmethod
    def compute_period_bounds(
        report_type: str,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        as_of: Optional[date] = None,
    ) -> Tuple[date, date]:
        ref_date = as_of or datetime.now(timezone.utc).date()
        if start_date and end_date:
            return min(start_date, end_date), max(start_date, end_date)
        rt = (report_type or "DAILY_COLLECTIONS").strip().upper()
        if rt == "DAILY_COLLECTIONS":
            target = end_date or start_date or ref_date
            return target, target
        if rt == "WEEKLY_SUMMARY":
            end_d = end_date or ref_date
            start_d = start_date or (end_d - timedelta(days=6))
            return start_d, end_d
        if rt == "MONTHLY_STATEMENT":
            end_d = end_date or ref_date
            start_d = start_date or end_d.replace(day=1)
            return start_d, end_d
        # Defaults for VAT, Reconciliation, Aged Receivables, Trial Balance
        end_d = end_date or ref_date
        start_d = start_date or (end_d - timedelta(days=29))
        return start_d, end_d

    @classmethod
    async def _load_deduplicated_collections(
        cls,
        db: AsyncSession,
        tenant_id: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> Dict[str, Any]:
        """
        Loads settled receipts across Collections (Tuma STK) and non-duplicate Payment rows
        within [start_dt, end_dt).
        """
        colls = list(
            (
                await db.execute(
                    select(Collection).where(
                        Collection.tenant_id == tenant_id,
                        Collection.status.in_(SETTLED_COLLECTION_STATUSES),
                        Collection.created_at >= start_dt,
                        Collection.created_at < end_dt,
                    )
                )
            )
            .scalars()
            .all()
        )
        coll_refs = {c.source_transaction_id for c in colls if c.source_transaction_id}

        pays = list(
            (
                await db.execute(
                    select(Payment).where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                        Payment.payment_date >= start_dt,
                        Payment.payment_date < end_dt,
                    )
                )
            )
            .scalars()
            .all()
        )

        items: List[Dict[str, Any]] = []
        mpesa_total = Decimal("0.00")
        bank_total = Decimal("0.00")
        other_total = Decimal("0.00")

        for c in colls:
            amt = Decimal(str(c.amount or "0.00"))
            mpesa_total += amt
            items.append(
                {
                    "timestamp": (ensure_utc(c.created_at) or datetime.now(timezone.utc)).isoformat(),
                    "channel": c.channel,
                    "reference": c.source_transaction_id,
                    "account_reference": c.reference or "",
                    "payer": c.payer_masked or "M-Pesa Payer",
                    "amount": amt,
                    "status": c.status,
                    "allocated_amount": amt if c.matched_invoice_id else Decimal("0.00"),
                }
            )

        for p in pays:
            if p.provider in ("TUMA", "TUMA_MPESA") and p.provider_reference in coll_refs:
                continue
            amt = Decimal(str(p.amount or "0.00"))
            prov = (p.provider or "").upper()
            if prov in ("DARAJA", "TUMA", "TUMA_MPESA", "MPESA"):
                mpesa_total += amt
            elif prov in ("BANK", "BANK_MANUAL"):
                bank_total += amt
            else:
                other_total += amt

            items.append(
                {
                    "timestamp": (ensure_utc(p.payment_date or p.created_at) or datetime.now(timezone.utc)).isoformat(),
                    "channel": p.provider,
                    "reference": p.provider_reference,
                    "account_reference": p.account_reference or "",
                    "payer": p.sender_name or p.sender_phone or "Payer",
                    "amount": amt,
                    "status": p.status,
                    "allocated_amount": Decimal(str(p.allocated_amount or "0.00")),
                }
            )

        items.sort(key=lambda r: r["timestamp"], reverse=True)
        total_collected = (mpesa_total + bank_total + other_total).quantize(Decimal("0.01"))
        return {
            "total": total_collected,
            "mpesa_total": mpesa_total.quantize(Decimal("0.01")),
            "bank_total": bank_total.quantize(Decimal("0.01")),
            "other_total": other_total.quantize(Decimal("0.01")),
            "items": items,
            "succeeded_payments": pays,
        }

    @classmethod
    async def get_daily_summary(
        cls,
        db: AsyncSession,
        tenant_id: str,
        target_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Real DB-backed WF12 daily financial summary."""
        day = target_date or datetime.now(timezone.utc).date()
        start_dt = datetime.combine(day, time.min, tzinfo=timezone.utc)
        end_dt = start_dt + timedelta(days=1)

        data = await cls._load_deduplicated_collections(db, tenant_id, start_dt, end_dt)

        # Reconciled rate across all SUCCEEDED payments for this tenant
        all_pays = list(
            (
                await db.execute(
                    select(Payment).where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                    )
                )
            )
            .scalars()
            .all()
        )
        total_pay_amt = sum((Decimal(str(p.amount or "0.00")) for p in all_pays), Decimal("0.00"))
        alloc_pay_amt = sum((Decimal(str(p.allocated_amount or "0.00")) for p in all_pays), Decimal("0.00"))
        if total_pay_amt > Decimal("0.00"):
            reconciled_pct = round(float((alloc_pay_amt / total_pay_amt) * Decimal("100.0")), 1)
        else:
            reconciled_pct = 100.0 if not data["items"] else 0.0

        open_ex = len(
            (
                await db.execute(
                    select(ReconciliationException.id).where(
                        ReconciliationException.tenant_id == tenant_id,
                        ReconciliationException.status == "OPEN",
                    )
                )
            )
            .scalars()
            .all()
        )

        invs = list(
            (await db.execute(select(Invoice).where(Invoice.tenant_id == tenant_id)))
            .scalars()
            .all()
        )
        etims_manual = sum(1 for i in invs if i.etims_status == "MANUALLY_RECORDED")
        etims_accepted = sum(1 for i in invs if i.etims_status == "ACCEPTED")
        etims_pending = sum(
            1
            for i in invs
            if i.status in ("ISSUED_INTERNAL", "PARTIALLY_PAID", "PAID")
            and i.etims_status in ("NOT_SUBMITTED", "PENDING_SUBMISSION")
        )
        etims_failed = sum(1 for i in invs if i.etims_status in ("FAILED", "REJECTED"))

        subs_pending = len(
            (
                await db.execute(
                    select(TaxSubmission.id).where(
                        TaxSubmission.tenant_id == tenant_id,
                        TaxSubmission.status.in_(["PENDING", "RETRYING"]),
                    )
                )
            )
            .scalars()
            .all()
        )

        return {
            "workflow_id": "WF12",
            "tenant_id": tenant_id,
            "date": day.isoformat(),
            "collections_today": f"KES {data['total']:,.2f}",
            "collections_today_kes": str(data["total"]),
            "mpesa_total": f"KES {data['mpesa_total']:,.2f}",
            "mpesa_total_kes": str(data["mpesa_total"]),
            "bank_total": f"KES {data['bank_total']:,.2f}",
            "bank_total_kes": str(data["bank_total"]),
            "other_total_kes": str(data["other_total"]),
            "transaction_count": len(data["items"]),
            "reconciled_percentage": f"{reconciled_pct:.1f}%",
            "reconciled_pct_numeric": reconciled_pct,
            "unmatched_exceptions": open_ex,
            "etims_status": (
                f"Manual: {etims_manual}, KRA Accepted: {etims_accepted}, "
                f"Pending: {max(etims_pending, subs_pending)}, Failed: {etims_failed}"
            ),
            "etims_counts": {
                "manually_recorded": etims_manual,
                "accepted": etims_accepted,
                "pending": max(etims_pending, subs_pending),
                "failed": etims_failed,
            },
        }

    @classmethod
    async def build_report_dataset(
        cls,
        db: AsyncSession,
        tenant_id: str,
        report_type: str,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        rt = (report_type or "").strip().upper()
        if rt not in SUPPORTED_REPORT_TYPES:
            raise ValueError(f"Unsupported report_type '{report_type}'.")

        p_start, p_end = cls.compute_period_bounds(rt, start_date, end_date)
        start_dt = datetime.combine(p_start, time.min, tzinfo=timezone.utc)
        end_dt = datetime.combine(p_end + timedelta(days=1), time.min, tzinfo=timezone.utc)

        if rt in ("DAILY_COLLECTIONS", "WEEKLY_SUMMARY", "MONTHLY_STATEMENT"):
            title_map = {
                "DAILY_COLLECTIONS": "Daily Collections Report",
                "WEEKLY_SUMMARY": "Weekly Financial Collections Summary",
                "MONTHLY_STATEMENT": "Monthly Collections & Operations Statement",
            }
            data = await cls._load_deduplicated_collections(db, tenant_id, start_dt, end_dt)
            rows = [
                [
                    r["timestamp"][:19].replace("T", " "),
                    r["channel"],
                    r["reference"],
                    r["account_reference"] or "—",
                    r["payer"],
                    f"{r['amount']:,.2f}",
                    r["status"],
                ]
                for r in data["items"]
            ]
            return {
                "report_type": rt,
                "title": title_map[rt],
                "period_start": p_start,
                "period_end": p_end,
                "summary": {
                    "Total Collected (KES)": f"{data['total']:,.2f}",
                    "M-PESA Total (KES)": f"{data['mpesa_total']:,.2f}",
                    "Bank Total (KES)": f"{data['bank_total']:,.2f}",
                    "Transactions": str(len(data["items"])),
                },
                "headers": ["Timestamp (UTC)", "Channel", "Reference", "Invoice / Ref", "Payer", "Amount (KES)", "Status"],
                "rows": rows,
                "footer_note": "Deduplicated settled collections across Tuma M-PESA, Daraja, Bank CSV, and Manual intakes.",
            }

        if rt == "RECONCILIATION_REPORT":
            matches = list(
                (
                    await db.execute(
                        select(ReconciliationMatch)
                        .where(
                            ReconciliationMatch.tenant_id == tenant_id,
                            ReconciliationMatch.created_at >= start_dt,
                            ReconciliationMatch.created_at < end_dt,
                        )
                        .order_by(ReconciliationMatch.created_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            exceptions = list(
                (
                    await db.execute(
                        select(ReconciliationException).where(
                            ReconciliationException.tenant_id == tenant_id,
                            ReconciliationException.status == "OPEN",
                        )
                    )
                )
                .scalars()
                .all()
            )
            total_matched = sum((Decimal(str(m.matched_amount)) for m in matches), Decimal("0.00"))
            rows = [
                [
                    (ensure_utc(m.created_at) or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M"),
                    m.rule_applied,
                    m.confidence,
                    f"{Decimal(str(m.confidence_score)):.2f}",
                    m.outcome,
                    f"{Decimal(str(m.matched_amount)):,.2f}",
                    m.invoice_id or m.bank_transaction_id or "—",
                ]
                for m in matches
            ]
            return {
                "report_type": rt,
                "title": "Reconciliation Audit Report",
                "period_start": p_start,
                "period_end": p_end,
                "summary": {
                    "Matched Items": str(len(matches)),
                    "Matched Volume (KES)": f"{total_matched:,.2f}",
                    "Open Exceptions": str(len(exceptions)),
                },
                "headers": ["Timestamp", "Rule Tier", "Confidence", "Score", "Outcome", "Amount (KES)", "Target ID"],
                "rows": rows,
                "footer_note": "Deterministic 5-tier reconciliation outcomes and unresolved exception count.",
            }

        if rt == "AGED_RECEIVABLES":
            invs = list(
                (
                    await db.execute(
                        select(Invoice)
                        .where(
                            Invoice.tenant_id == tenant_id,
                            Invoice.status.in_(["ISSUED_INTERNAL", "PARTIALLY_PAID"]),
                            Invoice.balance_due > Decimal("0.00"),
                        )
                        .options(selectinload(Invoice.customer))
                        .order_by(Invoice.due_date.asc())
                    )
                )
                .scalars()
                .all()
            )
            buckets = {
                "Current": Decimal("0.00"),
                "1-30 Days": Decimal("0.00"),
                "31-60 Days": Decimal("0.00"),
                "61-90 Days": Decimal("0.00"),
                "90+ Days": Decimal("0.00"),
            }
            rows = []
            for inv in invs:
                days_past = (p_end - inv.due_date).days
                bal = Decimal(str(inv.balance_due))
                if days_past <= 0:
                    bucket = "Current"
                elif days_past <= 30:
                    bucket = "1-30 Days"
                elif days_past <= 60:
                    bucket = "31-60 Days"
                elif days_past <= 90:
                    bucket = "61-90 Days"
                else:
                    bucket = "90+ Days"
                buckets[bucket] += bal
                rows.append(
                    [
                        inv.invoice_number,
                        inv.customer.name if inv.customer else inv.customer_id,
                        inv.due_date.isoformat(),
                        str(max(days_past, 0)),
                        bucket,
                        f"{Decimal(str(inv.total_amount)):,.2f}",
                        f"{bal:,.2f}",
                    ]
                )
            total_ar = sum(buckets.values(), Decimal("0.00"))
            return {
                "report_type": rt,
                "title": "Aged Accounts Receivable Report",
                "period_start": p_start,
                "period_end": p_end,
                "summary": {
                    "Total Open AR (KES)": f"{total_ar:,.2f}",
                    "Current": f"{buckets['Current']:,.2f}",
                    "1-30 Days Overdue": f"{buckets['1-30 Days']:,.2f}",
                    "31-90+ Days Overdue": f"{(buckets['31-60 Days'] + buckets['61-90 Days'] + buckets['90+ Days']):,.2f}",
                },
                "headers": ["Invoice #", "Customer", "Due Date", "Days Overdue", "Aging Bucket", "Invoice Total (KES)", "Balance Due (KES)"],
                "rows": rows,
                "footer_note": f"Aging calculated as of {p_end.isoformat()} for unpaid issued invoices.",
            }

        if rt == "VAT_SUMMARY":
            invs = list(
                (
                    await db.execute(
                        select(Invoice)
                        .where(
                            Invoice.tenant_id == tenant_id,
                            Invoice.status != "DRAFT",
                            Invoice.status != "CANCELLED",
                            Invoice.issue_date >= p_start,
                            Invoice.issue_date <= p_end,
                        )
                        .options(selectinload(Invoice.customer))
                        .order_by(Invoice.issue_date.asc())
                    )
                )
                .scalars()
                .all()
            )
            net_sub = sum((Decimal(str(i.subtotal)) for i in invs), Decimal("0.00"))
            vat_tot = sum((Decimal(str(i.tax_amount)) for i in invs), Decimal("0.00"))
            gross_tot = sum((Decimal(str(i.total_amount)) for i in invs), Decimal("0.00"))
            rows = []
            for inv in invs:
                if inv.etims_status == "ACCEPTED":
                    etims_label = f"ACCEPTED ({inv.etims_control_number or 'KRA'})"
                elif inv.etims_status == "MANUALLY_RECORDED":
                    etims_label = f"manually recorded ({inv.manual_recording_ref or 'Ref'})"
                else:
                    etims_label = inv.etims_status
                rows.append(
                    [
                        inv.issue_date.isoformat(),
                        inv.invoice_number,
                        inv.customer.kra_pin if inv.customer and inv.customer.kra_pin else "Unregistered",
                        f"{Decimal(str(inv.subtotal)):,.2f}",
                        f"{Decimal(str(inv.tax_amount)):,.2f}",
                        f"{Decimal(str(inv.total_amount)):,.2f}",
                        etims_label,
                    ]
                )
            return {
                "report_type": rt,
                "title": "Kenya VAT Output Summary (16%)",
                "period_start": p_start,
                "period_end": p_end,
                "summary": {
                    "Taxable Subtotal (KES)": f"{net_sub:,.2f}",
                    "Output VAT (KES)": f"{vat_tot:,.2f}",
                    "Gross Billed (KES)": f"{gross_tot:,.2f}",
                    "Invoices Count": str(len(invs)),
                },
                "headers": ["Issue Date", "Invoice #", "Customer KRA PIN", "Taxable (KES)", "VAT (KES)", "Total (KES)", "eTIMS Compliance"],
                "rows": rows,
                "footer_note": "Invoices without cryptographic KRA confirmation are explicitly labeled 'manually recorded' or internal.",
            }

        # TRIAL_BALANCE
        tb = await PostingService.generate_trial_balance(db, tenant_id, as_of_date=p_end)
        rows = [
            [
                acc.account_code,
                acc.account_name,
                acc.account_type,
                f"{acc.total_debits:,.2f}",
                f"{acc.total_credits:,.2f}",
                f"{acc.net_balance:,.2f}",
            ]
            for acc in tb.accounts
        ]
        return {
            "report_type": rt,
            "title": "General Ledger Trial Balance",
            "period_start": p_start,
            "period_end": p_end,
            "summary": {
                "As Of Date": tb.as_of_date.isoformat(),
                "Total Debits (KES)": f"{tb.total_debits:,.2f}",
                "Total Credits (KES)": f"{tb.total_credits:,.2f}",
                "Balanced": "YES" if tb.is_balanced else "NO",
            },
            "headers": ["Code", "Account Name", "Type", "Total Debits (KES)", "Total Credits (KES)", "Net Balance (KES)"],
            "rows": rows,
            "footer_note": "Double-entry ledger check: Total Debits must strictly equal Total Credits.",
        }

    @staticmethod
    def render_csv(dataset: Dict[str, Any], tenant: Tenant) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([f"Rodstar PayOps - {dataset['title']}"])
        writer.writerow(["Tenant", tenant.name, "KRA PIN", tenant.kra_pin or "N/A"])
        writer.writerow(
            [
                "Period",
                f"{dataset['period_start'].isoformat()} to {dataset['period_end'].isoformat()}",
                "Generated At (UTC)",
                datetime.now(timezone.utc).isoformat(),
            ]
        )
        for k, v in dataset["summary"].items():
            writer.writerow([k, v])
        writer.writerow([])
        writer.writerow(dataset["headers"])
        for row in dataset["rows"]:
            writer.writerow(row)
        if dataset.get("footer_note"):
            writer.writerow([])
            writer.writerow([dataset["footer_note"]])
        return buf.getvalue().encode("utf-8")

    @staticmethod
    def render_pdf(dataset: Dict[str, Any], tenant: Tenant) -> bytes:
        buf = io.BytesIO()
        doc = SimpleDocTemplate(
            buf,
            pagesize=landscape(A4),
            rightMargin=28,
            leftMargin=28,
            topMargin=28,
            bottomMargin=28,
        )
        styles = getSampleStyleSheet()
        navy = colors.HexColor("#0B192C")
        slate = colors.HexColor("#475569")

        title_style = ParagraphStyle(
            "ReportTitle",
            parent=styles["Heading1"],
            fontSize=16,
            leading=20,
            textColor=navy,
            fontName="Helvetica-Bold",
        )
        body_style = ParagraphStyle(
            "ReportBody",
            parent=styles["Normal"],
            fontSize=8.5,
            leading=12,
            textColor=colors.HexColor("#0F172A"),
        )
        meta_style = ParagraphStyle(
            "ReportMeta",
            parent=styles["Normal"],
            fontSize=8,
            leading=11,
            textColor=slate,
        )

        elements = [
            Paragraph(f"<b>{tenant.name}</b> — {dataset['title']}", title_style),
            Paragraph(
                f"Period: {dataset['period_start'].isoformat()} to {dataset['period_end'].isoformat()} | "
                f"KRA PIN: {tenant.kra_pin or 'Unregistered'} | "
                f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
                meta_style,
            ),
            Spacer(1, 10),
        ]

        summary_pairs = list(dataset["summary"].items())
        if summary_pairs:
            kpi_data = [[k for k, _ in summary_pairs], [v for _, v in summary_pairs]]
            col_w = 780 / max(len(summary_pairs), 1)
            kpi_table = Table(kpi_data, colWidths=[col_w] * len(summary_pairs))
            kpi_table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), slate),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("FONTSIZE", (0, 0), (-1, 0), 8),
                        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
                        ("FONTSIZE", (0, 1), (-1, 1), 10),
                        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ]
                )
            )
            elements.append(kpi_table)
            elements.append(Spacer(1, 12))

        headers = dataset["headers"]
        rows = dataset["rows"]
        if rows:
            table_data = [headers] + [[Paragraph(str(cell), body_style) for cell in r] for r in rows]
        else:
            table_data = [headers, [Paragraph("No transactions found for the selected period.", body_style)] + [""] * (len(headers) - 1)]

        col_width = 780 / max(len(headers), 1)
        data_table = Table(table_data, colWidths=[col_width] * len(headers), repeatRows=1)
        data_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), navy),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, 0), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]
            )
        )
        elements.append(data_table)

        if dataset.get("footer_note"):
            elements.append(Spacer(1, 10))
            elements.append(Paragraph(f"<i>{dataset['footer_note']}</i>", meta_style))

        doc.build(elements)
        pdf_bytes = buf.getvalue()
        buf.close()
        return pdf_bytes

    @classmethod
    async def generate_and_record_report(
        cls,
        db: AsyncSession,
        tenant_id: str,
        report_type: str,
        export_format: str = "PDF",
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        schedule_id: Optional[str] = None,
        generated_by: Optional[str] = None,
        commit: bool = True,
    ) -> Tuple[GeneratedReport, bytes, str, str, Dict[str, Any]]:
        fmt = (export_format or "PDF").strip().upper()
        if fmt not in ("PDF", "CSV"):
            raise ValueError("export_format must be PDF or CSV.")

        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
        dataset = await cls.build_report_dataset(
            db=db,
            tenant_id=tenant_id,
            report_type=report_type,
            start_date=start_date,
            end_date=end_date,
        )

        if fmt == "CSV":
            content = cls.render_csv(dataset, tenant)
            mime_type = "text/csv; charset=utf-8"
            ext = "csv"
        else:
            content = cls.render_pdf(dataset, tenant)
            mime_type = "application/pdf"
            ext = "pdf"

        checksum = hashlib.sha256(content).hexdigest()
        filename = (
            f"{dataset['report_type'].lower()}_{dataset['period_start'].isoformat()}"
            f"_to_{dataset['period_end'].isoformat()}.{ext}"
        )

        rec = GeneratedReport(
            tenant_id=tenant_id,
            schedule_id=schedule_id,
            report_type=dataset["report_type"],
            export_format=fmt,
            period_start=dataset["period_start"],
            period_end=dataset["period_end"],
            row_count=len(dataset["rows"]),
            file_checksum=checksum,
            summary_json=dataset["summary"],
            status="GENERATED",
            generated_by=generated_by,
        )
        db.add(rec)
        await db.flush()

        if commit:
            await db.commit()
            await db.refresh(rec)
        return rec, content, filename, mime_type, dataset

    @staticmethod
    def compute_next_schedule_run(frequency: str, from_dt: datetime) -> datetime:
        freq = (frequency or "DAILY").strip().upper()
        if freq == "WEEKLY":
            return from_dt + timedelta(days=7)
        if freq == "MONTHLY":
            return from_dt + timedelta(days=30)
        return from_dt + timedelta(days=1)

    @classmethod
    async def execute_schedule(
        cls,
        db: AsyncSession,
        schedule: ReportSchedule,
        as_of: Optional[datetime] = None,
        actor_id: Optional[str] = None,
        commit: bool = True,
    ) -> GeneratedReport:
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == schedule.tenant_id))
        ).scalar_one()

        rec, content, filename, mime_type, dataset = await cls.generate_and_record_report(
            db=db,
            tenant_id=schedule.tenant_id,
            report_type=schedule.report_type,
            export_format=schedule.export_format,
            schedule_id=schedule.id,
            generated_by=actor_id,
            commit=False,
        )

        recipients = [r.strip() for r in (schedule.recipients_json or []) if r and r.strip()]
        if not recipients and tenant.email:
            recipients = [tenant.email]

        summary_rows = "".join(
            f"<li><strong>{k}:</strong> {v}</li>" for k, v in dataset["summary"].items()
        )
        body_html = f"""
        <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:16px;">
          <p style="margin:0 0 8px 0;font-weight:700;">{dataset['title']}</p>
          <p style="margin:0 0 8px 0;font-size:12px;color:#475569;">
            Period: {dataset['period_start'].isoformat()} to {dataset['period_end'].isoformat()} ({len(dataset['rows'])} rows)
          </p>
          <ul style="margin:0;padding-left:18px;font-size:13px;">{summary_rows}</ul>
        </div>
        """
        summary_text = "\n".join(f"- {k}: {v}" for k, v in dataset["summary"].items())
        text_body = (
            f"Rodstar PayOps Scheduled Report: {dataset['title']}\n"
            f"Tenant: {tenant.name}\n"
            f"Period: {dataset['period_start']} to {dataset['period_end']}\n\n"
            f"{summary_text}\n"
        )

        sent_to: List[str] = []
        failed_to: List[str] = []
        for email in recipients:
            ok = await EmailService.send_transactional_email(
                to_email=email,
                subject=f"[PayOps Report] {dataset['title']} ({dataset['period_end'].isoformat()})",
                badge="Scheduled Financial Report",
                title=dataset["title"],
                description=f"Automated {schedule.frequency.lower()} export for {tenant.name}.",
                body_html=body_html,
                text_body=text_body,
                attachments=[(filename, content, mime_type)],
            )
            db.add(
                Notification(
                    tenant_id=schedule.tenant_id,
                    channel="EMAIL",
                    recipient=email,
                    subject=f"[PayOps Report] {dataset['title']}",
                    message_body=text_body,
                    event_type="SCHEDULED_REPORT",
                    resource_type="generated_report",
                    resource_id=rec.id,
                    metadata_json={
                        "report_type": schedule.report_type,
                        "export_format": schedule.export_format,
                        "filename": filename,
                        "checksum": rec.file_checksum,
                    },
                    status="SENT" if ok else "FAILED",
                    error_details=None if ok else "SMTP delivery failed",
                    sent_at=now_utc if ok else None,
                )
            )
            if ok:
                sent_to.append(email)
            else:
                failed_to.append(email)

        rec.delivered_to_json = sent_to
        rec.status = "DELIVERED" if sent_to and not failed_to else ("FAILED" if not sent_to else "DELIVERED")
        if failed_to:
            rec.error_message = f"Failed recipients: {', '.join(failed_to)}"

        schedule.last_sent_at = now_utc
        schedule.next_run_at = cls.compute_next_schedule_run(schedule.frequency, now_utc)
        schedule.last_status = rec.status
        schedule.last_error = rec.error_message

        await AuditService.log_event(
            db=db,
            action="SCHEDULED_REPORT_DISPATCHED",
            resource_type="generated_report",
            resource_id=rec.id,
            tenant_id=schedule.tenant_id,
            actor_id=actor_id,
            details={
                "schedule_id": schedule.id,
                "report_type": schedule.report_type,
                "export_format": schedule.export_format,
                "recipients": sent_to,
                "status": rec.status,
            },
        )
        if commit:
            await db.commit()
            await db.refresh(rec)
        return rec

    @classmethod
    async def dispatch_scheduled_reports(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        logger = get_structured_logger()
        stmt = select(ReportSchedule).where(ReportSchedule.is_active == True)
        if tenant_id:
            stmt = stmt.where(ReportSchedule.tenant_id == tenant_id)
        schedules = list((await db.execute(stmt)).scalars().all())
        due = [
            s
            for s in schedules
            if s.next_run_at is None or ensure_utc(s.next_run_at) <= now_utc
        ]

        summary = {"checked": len(due), "delivered": 0, "failed": 0}
        for sched in due:
            rec = await cls.execute_schedule(db, sched, as_of=now_utc, commit=False)
            if rec.status == "DELIVERED":
                summary["delivered"] += 1
            else:
                summary["failed"] += 1

        log_structured(logger, logging.INFO, "scheduled_reports_dispatched", **summary)
        if commit:
            await db.commit()
        return summary

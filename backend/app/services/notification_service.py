"""
Native notification orchestrator replacing n8n WF10 (Invoice Delivery),
WF11 (Payment Reminders & Overdue Follow-ups), and Payment Confirmation alerts.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
import logging
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.registry import get_structured_logger, log_structured
from app.models.automation import AutomationRule
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment
from app.models.tenants import Tenant
from app.services.audit_service import AuditService
from app.services.email_service import EmailService
from app.services.reconciliation_matcher import normalize_kenya_phone
from app.services.sms_service import SmsService, SmsTransportFn


class NotificationService:
    """
    Executes tenant-scoped transactional notifications:
    - Payment confirmations (email always; SMS only on paid plans within monthly quota)
    - Tenant-configurable pre-due payment reminders and overdue follow-ups
    - Invoice delivery emails
    """

    DEFAULT_DAYS_BEFORE_DUE = [3, 1]
    DEFAULT_OVERDUE_CADENCE = [1, 7, 14, 30]

    @classmethod
    async def _send_email_idempotent(
        cls,
        db: AsyncSession,
        tenant_id: str,
        to_email: str,
        subject: str,
        badge: str,
        title: str,
        description: str,
        body_html: str,
        text_body: str,
        event_type: str,
        resource_type: str,
        resource_id: str,
        idempotency_key: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Notification, bool]:
        existing = (
            await db.execute(
                select(Notification).where(
                    Notification.tenant_id == tenant_id,
                    Notification.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing:
            return existing, False

        ok = await EmailService.send_transactional_email(
            to_email=to_email,
            subject=subject,
            badge=badge,
            title=title,
            description=description,
            body_html=body_html,
            text_body=text_body,
        )
        notif = Notification(
            tenant_id=tenant_id,
            channel="EMAIL",
            recipient=to_email,
            subject=subject,
            message_body=text_body,
            event_type=event_type,
            resource_type=resource_type,
            resource_id=resource_id,
            idempotency_key=idempotency_key,
            metadata_json=metadata,
            status="SENT" if ok else "FAILED",
            error_details=None if ok else "SMTP email dispatch error",
            sent_at=datetime.now(timezone.utc) if ok else None,
        )
        db.add(notif)
        await db.flush()
        return notif, True

    @classmethod
    async def _resolve_customer_for_payment(
        cls, db: AsyncSession, tenant_id: str, payment: Payment
    ) -> Optional[Customer]:
        if payment.customer_id:
            cust = (
                await db.execute(
                    select(Customer).where(Customer.tenant_id == tenant_id, Customer.id == payment.customer_id)
                )
            ).scalar_one_or_none()
            if cust:
                return cust

        norm_phone = normalize_kenya_phone(payment.sender_phone)
        if norm_phone:
            all_custs = (
                await db.execute(select(Customer).where(Customer.tenant_id == tenant_id))
            ).scalars().all()
            for cust in all_custs:
                if normalize_kenya_phone(cust.phone) == norm_phone:
                    return cust

        if payment.account_reference:
            inv = (
                await db.execute(
                    select(Invoice).where(
                        Invoice.tenant_id == tenant_id,
                        Invoice.invoice_number == payment.account_reference.strip(),
                    )
                )
            ).scalar_one_or_none()
            if inv and inv.customer_id:
                return (
                    await db.execute(select(Customer).where(Customer.id == inv.customer_id))
                ).scalar_one_or_none()
        return None

    @classmethod
    async def send_payment_confirmation(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment_id: str,
        sms_transport_fn: Optional[SmsTransportFn] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Dispatches payment receipt confirmation:
        - Email always (to customer email if on file, else tenant merchant email)
        - SMS only on paid plans respecting monthly SMS quota (trial gets email only)
        """
        payment = (
            await db.execute(
                select(Payment).where(Payment.tenant_id == tenant_id, Payment.id == payment_id)
            )
        ).scalar_one_or_none()
        if not payment or payment.status != "SUCCEEDED":
            return {"status": "skipped", "reason": "Payment missing or not SUCCEEDED"}

        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if not tenant:
            return {"status": "skipped", "reason": "Tenant not found"}

        customer = await cls._resolve_customer_for_payment(db, tenant_id, payment)
        email_recipient = customer.email if (customer and customer.email) else tenant.email
        org_name = tenant.trading_name or tenant.name
        ref_label = payment.account_reference or payment.provider_reference
        amount_str = f"{payment.currency} {payment.amount:,.2f}"

        email_subject = f"{org_name} - Payment Confirmation ({payment.provider_reference})"
        text_body = (
            f"Payment received: {amount_str} via {payment.provider} "
            f"(Ref: {payment.provider_reference}, Account: {ref_label}). Thank you for paying {org_name}."
        )
        body_html = (
            f"<div style='background:#f8fafc;border-radius:12px;padding:16px;font-size:14px;color:#0f172a;'>"
            f"<p style='margin:0 0 8px 0;'><strong>Amount:</strong> {amount_str}</p>"
            f"<p style='margin:0 0 8px 0;'><strong>Receipt Ref:</strong> {payment.provider_reference}</p>"
            f"<p style='margin:0;'><strong>Account Ref:</strong> {ref_label}</p>"
            f"</div>"
        )

        email_notif, _ = await cls._send_email_idempotent(
            db=db,
            tenant_id=tenant_id,
            to_email=email_recipient,
            subject=email_subject,
            badge="Payment Confirmed",
            title="Thank you — payment received",
            description=f"{org_name} has confirmed receipt of your payment.",
            body_html=body_html,
            text_body=text_body,
            event_type="PAYMENT_CONFIRMATION",
            resource_type="payment",
            resource_id=payment.id,
            idempotency_key=f"notify:pay_confirm:email:{payment.id}",
            metadata={"provider": payment.provider, "amount": str(payment.amount)},
        )

        sms_status = "NO_PHONE"
        sms_recipient = (
            (customer.phone if customer and customer.phone else None)
            or payment.sender_phone
            or tenant.phone
        )
        if sms_recipient and "*" not in sms_recipient:
            sms_body = (
                f"{org_name}: Confirmed receipt of {amount_str} "
                f"(Ref {payment.provider_reference}, {ref_label}). Thank you."
            )
            sms_notif = await SmsService.send_sms_notification(
                db=db,
                tenant_id=tenant_id,
                recipient_phone=sms_recipient,
                message_body=sms_body,
                event_type="PAYMENT_CONFIRMATION",
                resource_type="payment",
                resource_id=payment.id,
                idempotency_key=f"notify:pay_confirm:sms:{payment.id}",
                transport_fn=sms_transport_fn,
                commit=False,
            )
            sms_status = sms_notif.status

        if commit:
            await db.commit()
        return {
            "status": "processed",
            "payment_id": payment.id,
            "email_status": email_notif.status,
            "email_recipient": email_notif.recipient,
            "sms_status": sms_status,
        }

    @classmethod
    async def send_invoice_delivery(
        cls,
        db: AsyncSession,
        tenant_id: str,
        invoice_id: str,
        recipient_email: Optional[str] = None,
        commit: bool = True,
    ) -> Notification:
        """Native replacement for WF10: dispatches tax/internal invoice notice via SMTP."""
        invoice = (
            await db.execute(
                select(Invoice).where(Invoice.tenant_id == tenant_id, Invoice.id == invoice_id)
            )
        ).scalar_one_or_none()

        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        org_name = (tenant.trading_name or tenant.name) if tenant else "Rodstar PayOps"

        if invoice:
            customer = (
                await db.execute(select(Customer).where(Customer.id == invoice.customer_id))
            ).scalar_one_or_none()
            target_email = (
                recipient_email
                or (customer.email if customer else None)
                or (tenant.email if tenant else "")
            ).strip()
            inv_num = invoice.invoice_number
            subject = f"{org_name} - Invoice {inv_num} ({invoice.currency} {invoice.balance_due:,.2f})"
            text_body = (
                f"Invoice {inv_num} from {org_name} for {invoice.currency} {invoice.total_amount:,.2f} "
                f"(Balance due: {invoice.currency} {invoice.balance_due:,.2f}) is due on {invoice.due_date.isoformat()}."
            )
            body_html = (
                f"<div style='background:#f8fafc;border-radius:12px;padding:16px;font-size:14px;color:#0f172a;'>"
                f"<p style='margin:0 0 8px 0;'><strong>Invoice:</strong> {inv_num}</p>"
                f"<p style='margin:0 0 8px 0;'><strong>Balance Due:</strong> {invoice.currency} {invoice.balance_due:,.2f}</p>"
                f"<p style='margin:0;'><strong>Due Date:</strong> {invoice.due_date.isoformat()}</p>"
                f"</div>"
            )
            res_id = invoice.id
        else:
            if not recipient_email:
                raise ValueError(f"Invoice {invoice_id} not found")
            target_email = recipient_email.strip()
            inv_num = invoice_id
            subject = f"{org_name} - Invoice Delivery ({inv_num})"
            text_body = f"Tax invoice {inv_num} from {org_name} is ready for your review."
            body_html = f"<p style='font-size:14px;color:#0f172a;'>Invoice Reference: <strong>{inv_num}</strong></p>"
            res_id = invoice_id

        notif, _ = await cls._send_email_idempotent(
            db=db,
            tenant_id=tenant_id,
            to_email=target_email,
            subject=subject,
            badge="Invoice Notice",
            title=f"Invoice {inv_num}",
            description=f"{org_name} issued an invoice for your account.",
            body_html=body_html,
            text_body=text_body,
            event_type="INVOICE_DELIVERY",
            resource_type="invoice",
            resource_id=res_id,
            idempotency_key=f"notify:inv_delivery:{res_id}:{target_email.lower()}",
        )
        if commit:
            await db.commit()
        return notif

    @classmethod
    async def process_payment_reminders(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        as_of_date: Optional[date] = None,
        sms_transport_fn: Optional[SmsTransportFn] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Native replacement for WF11: evaluates tenant-configurable reminder schedules
        (days_before_due & overdue_cadence_days), marks newly overdue invoices OVERDUE,
        and dispatches idempotent email + plan-gated SMS reminders.
        """
        logger = get_structured_logger()
        today = as_of_date or datetime.now(timezone.utc).date()

        if tenant_id:
            tenant_ids = [tenant_id]
        else:
            tenant_ids = list(
                (await db.execute(select(Tenant.id).where(Tenant.is_active == True))).scalars().all()
            )

        totals = {
            "tenants_processed": len(tenant_ids),
            "invoices_marked_overdue": 0,
            "email_reminders_sent": 0,
            "sms_reminders_sent": 0,
            "sms_skipped": 0,
        }

        for tid in tenant_ids:
            rule = (
                await db.execute(
                    select(AutomationRule).where(
                        AutomationRule.tenant_id == tid,
                        AutomationRule.rule_key == "payment_reminders",
                    )
                )
            ).scalar_one_or_none()
            if rule and not rule.is_enabled:
                continue

            cfg = (rule.config_json or {}) if rule else {}
            days_before_due = [int(d) for d in cfg.get("days_before_due", cls.DEFAULT_DAYS_BEFORE_DUE)]
            overdue_cadence = [int(d) for d in cfg.get("overdue_cadence_days", cls.DEFAULT_OVERDUE_CADENCE)]
            send_sms = bool(cfg.get("send_sms_on_paid_plan", True))

            tenant = (await db.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
            if not tenant:
                continue
            org_name = tenant.trading_name or tenant.name

            open_invs = list(
                (
                    await db.execute(
                        select(Invoice).where(
                            Invoice.tenant_id == tid,
                            Invoice.status.in_(["ISSUED_INTERNAL", "PARTIALLY_PAID", "OVERDUE"]),
                            Invoice.balance_due > Decimal("0.00"),
                        )
                    )
                ).scalars().all()
            )
            if not open_invs:
                continue

            cust_ids = {inv.customer_id for inv in open_invs}
            customers = {
                c.id: c
                for c in (
                    await db.execute(select(Customer).where(Customer.id.in_(cust_ids)))
                ).scalars().all()
            }

            for inv in open_invs:
                if today > inv.due_date and inv.status == "ISSUED_INTERNAL":
                    inv.status = "OVERDUE"
                    totals["invoices_marked_overdue"] += 1

                days_until_due = (inv.due_date - today).days
                event_type: Optional[str] = None
                milestone_key: Optional[str] = None
                subject = ""
                badge = ""
                title = ""
                message_text = ""

                if days_until_due >= 0 and days_until_due in days_before_due:
                    event_type = "PAYMENT_REMINDER"
                    milestone_key = f"pre:{days_until_due}"
                    due_phrase = "today" if days_until_due == 0 else f"in {days_until_due} day(s)"
                    subject = f"{org_name} - Reminder: Invoice {inv.invoice_number} due {due_phrase}"
                    badge = "Upcoming Due Date"
                    title = f"Payment reminder for {inv.invoice_number}"
                    message_text = (
                        f"Friendly reminder from {org_name}: Invoice {inv.invoice_number} "
                        f"for {inv.currency} {inv.balance_due:,.2f} is due on {inv.due_date.isoformat()}."
                    )
                elif days_until_due < 0:
                    overdue_days = abs(days_until_due)
                    if overdue_days in overdue_cadence:
                        event_type = "OVERDUE_FOLLOWUP"
                        milestone_key = f"overdue:{overdue_days}"
                        subject = (
                            f"{org_name} - Overdue Notice ({overdue_days}d): "
                            f"Invoice {inv.invoice_number}"
                        )
                        badge = "Overdue Invoice Follow-Up"
                        title = f"Invoice {inv.invoice_number} is {overdue_days} day(s) overdue"
                        message_text = (
                            f"Overdue notice from {org_name}: Invoice {inv.invoice_number} "
                            f"(balance {inv.currency} {inv.balance_due:,.2f}) was due on {inv.due_date.isoformat()}. "
                            "Please settle via M-Pesa STK/Paybill using your invoice reference."
                        )

                if not event_type or not milestone_key:
                    continue

                cust = customers.get(inv.customer_id)
                if not cust:
                    continue

                if cust.email:
                    notif, created_new = await cls._send_email_idempotent(
                        db=db,
                        tenant_id=tid,
                        to_email=cust.email,
                        subject=subject,
                        badge=badge,
                        title=title,
                        description=message_text,
                        body_html=f"<p style='font-size:14px;color:#0f172a;'><strong>Balance Due:</strong> {inv.currency} {inv.balance_due:,.2f}</p>",
                        text_body=message_text,
                        event_type=event_type,
                        resource_type="invoice",
                        resource_id=inv.id,
                        idempotency_key=f"notify:reminder:email:{inv.id}:{milestone_key}",
                    )
                    if created_new and notif.status == "SENT":
                        totals["email_reminders_sent"] += 1

                if send_sms and cust.phone and "*" not in cust.phone:
                    sms_idem = f"notify:reminder:sms:{inv.id}:{milestone_key}"
                    existing_sms = (
                        await db.execute(
                            select(Notification.id).where(
                                Notification.tenant_id == tid,
                                Notification.idempotency_key == sms_idem,
                            )
                        )
                    ).scalar_one_or_none()
                    if not existing_sms:
                        sms_notif = await SmsService.send_sms_notification(
                            db=db,
                            tenant_id=tid,
                            recipient_phone=cust.phone,
                            message_body=message_text,
                            event_type=event_type,
                            resource_type="invoice",
                            resource_id=inv.id,
                            idempotency_key=sms_idem,
                            transport_fn=sms_transport_fn,
                            commit=False,
                        )
                        if sms_notif.status == "SENT":
                            totals["sms_reminders_sent"] += 1
                        else:
                            totals["sms_skipped"] += 1

        if commit:
            await db.commit()
        log_structured(logger, logging.INFO, "payment_reminders_processed", tenant_id=tenant_id, **totals)
        return totals

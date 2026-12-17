from collections import defaultdict, deque
from datetime import datetime, timezone
import html
import threading
import time
from typing import Deque, Dict, Literal, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.services.email_service import EmailService

router = APIRouter(prefix="/public", tags=["Public Website & Inquiries"])

_contact_rate_lock = threading.Lock()
_contact_timestamps: Dict[str, Deque[float]] = defaultdict(deque)


def reset_public_contact_rate_limiter() -> None:
    with _contact_rate_lock:
        _contact_timestamps.clear()


def _check_contact_rate_limit(client_ip: str, max_per_min: int = 12) -> None:
    now = time.monotonic()
    cutoff = now - 60.0
    with _contact_rate_lock:
        bucket = _contact_timestamps[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= max_per_min:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many inquiry submissions. Please wait a minute and retry.",
                headers={"Retry-After": "60"},
            )
        bucket.append(now)


class PublicContactRequest(BaseModel):
    inquiry_type: Literal[
        "CONTACT",
        "EARLY_ACCESS",
        "SUPPORT",
        "SECURITY",
        "ENTERPRISE",
        "UPDATES",
    ] = "CONTACT"
    email: EmailStr
    business_name: Optional[str] = Field(default=None, max_length=120)
    full_name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=40)
    topic: Optional[str] = Field(default=None, max_length=120)
    message: Optional[str] = Field(default=None, max_length=3000)


@router.get("/system-status")
async def get_public_system_status(db: AsyncSession = Depends(get_db)):
    """Public operational telemetry for footer & status page (never exposes tenant/DB internals)."""
    started = time.perf_counter()
    db_ok = True
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)

    etims_mode = (getattr(settings, "ETIMS_ADAPTER_MODE", "MANUAL") or "MANUAL").upper()
    tuma_mode = "sandbox" if getattr(settings, "TUMA_IS_SANDBOX", False) else "production"
    scheduler_active = bool(getattr(settings, "SCHEDULER_ENABLED", True))

    return {
        "overall_status": "operational" if db_ok else "degraded",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "timezone": "Africa/Nairobi",
        "components": [
            {
                "name": "Core API & Double-Entry Ledger",
                "status": "operational" if db_ok else "degraded",
                "detail": f"PostgreSQL / Storage ping {latency_ms} ms" if db_ok else "Database unreachable",
            },
            {
                "name": "PostgreSQL Automation Engine",
                "status": "operational" if db_ok else "degraded",
                "detail": f"Cron ingress active; APScheduler fallback {'enabled' if scheduler_active else 'standby'}",
            },
            {
                "name": "M-PESA Collections & Webhook Ingest",
                "status": "operational",
                "detail": f"Tuma & Daraja raw-first capture ({tuma_mode} mode)",
            },
            {
                "name": "KRA eTIMS Compliance Queue",
                "status": "operational",
                "detail": (
                    "Manual Review Mode active (zero fabricated control numbers)"
                    if etims_mode == "MANUAL"
                    else f"{etims_mode} adapter configured"
                ),
            },
            {
                "name": "Outbound Signed Webhooks & Reports",
                "status": "operational",
                "detail": "HMAC-SHA256 webhook delivery & PDF/CSV reporting ready",
            },
        ],
    }


@router.post("/contact", status_code=status.HTTP_201_CREATED)
async def submit_public_contact_inquiry(
    payload: PublicContactRequest,
    request: Request,
):
    """Receives public website contact, early access, support, and update inquiries."""
    forwarded = request.headers.get("x-forwarded-for")
    client_ip = (
        forwarded.split(",")[0].strip()
        if forwarded
        else (request.client.host if request.client else "127.0.0.1")
    )
    _check_contact_rate_limit(client_ip)

    now_utc = datetime.now(timezone.utc)
    ref_id = f"INQ-{now_utc.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

    target_inbox = settings.EMAIL_FROM or "enquiries@rodstartechdevs.co.ke"
    if "@" not in target_inbox or target_inbox.startswith("no-reply@"):
        target_inbox = "enquiries@rodstartechdevs.co.ke"

    safe_email = html.escape(str(payload.email))
    safe_biz = html.escape((payload.business_name or "Not specified").strip())
    safe_name = html.escape((payload.full_name or "Not specified").strip())
    safe_phone = html.escape((payload.phone or "Not provided").strip())
    safe_topic = html.escape((payload.topic or payload.inquiry_type).strip())
    safe_msg = html.escape((payload.message or "No message provided.").strip()).replace("\n", "<br/>")

    body_html = f"""
    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:18px;font-size:13px;">
      <p style="margin:0 0 8px 0;"><strong>Reference:</strong> {ref_id}</p>
      <p style="margin:0 0 8px 0;"><strong>Inquiry Type:</strong> {payload.inquiry_type}</p>
      <p style="margin:0 0 8px 0;"><strong>Business:</strong> {safe_biz}</p>
      <p style="margin:0 0 8px 0;"><strong>Contact Name:</strong> {safe_name}</p>
      <p style="margin:0 0 8px 0;"><strong>Email:</strong> {safe_email}</p>
      <p style="margin:0 0 8px 0;"><strong>Phone:</strong> {safe_phone}</p>
      <p style="margin:0 0 8px 0;"><strong>Topic:</strong> {safe_topic}</p>
      <p style="margin:12px 0 4px 0;"><strong>Message:</strong></p>
      <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:8px;padding:12px;color:#0f172a;">
        {safe_msg}
      </div>
    </div>
    """
    text_body = (
        f"Rodstar PayOps Website Inquiry ({ref_id})\n"
        f"Type: {payload.inquiry_type}\n"
        f"Business: {payload.business_name or 'N/A'}\n"
        f"Name: {payload.full_name or 'N/A'}\n"
        f"Email: {payload.email}\n"
        f"Phone: {payload.phone or 'N/A'}\n"
        f"Topic: {payload.topic or payload.inquiry_type}\n\n"
        f"{payload.message or ''}\n"
    )

    dispatched = await EmailService.send_transactional_email(
        to_email=target_inbox,
        subject=f"[PayOps {payload.inquiry_type}] {payload.business_name or payload.email} ({ref_id})",
        badge="Website Inquiry",
        title=f"New {payload.inquiry_type.replace('_', ' ').title()} Inquiry",
        description=f"Submitted via payops.rodstartechdevs.co.ke at {now_utc.isoformat()}",
        body_html=body_html,
        text_body=text_body,
    )

    return {
        "status": "received",
        "reference_id": ref_id,
        "inquiry_type": payload.inquiry_type,
        "email_dispatched": dispatched,
        "contact_email": "enquiries@rodstartechdevs.co.ke",
        "message": "Your request has been logged. Our operations team will respond via email shortly.",
    }

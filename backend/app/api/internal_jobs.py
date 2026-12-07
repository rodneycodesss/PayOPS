from collections import defaultdict, deque
import hashlib
import hmac
import ipaddress
import threading
import time
from typing import Deque, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.queue_service import JobQueueService
from app.core.config import settings
from app.core.database import get_db

router = APIRouter(prefix="/internal/jobs", tags=["Internal Automation Cron"])

_rate_lock = threading.Lock()
_request_timestamps: Dict[str, Deque[float]] = defaultdict(deque)


def reset_cron_rate_limiter() -> None:
    """Clears in-memory rate-limit counters (primarily for tests)."""
    with _rate_lock:
        _request_timestamps.clear()


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def _check_ip_allowlist(client_ip: str) -> None:
    raw_allowlist = (settings.INTERNAL_CRON_ALLOWED_IPS or "").strip()
    if not raw_allowlist:
        return

    try:
        parsed_ip = ipaddress.ip_address(client_ip)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unrecognized client IP format for internal cron endpoint.",
        ) from exc

    allowed_items = [item.strip() for item in raw_allowlist.split(",") if item.strip()]
    for entry in allowed_items:
        try:
            network = ipaddress.ip_network(entry, strict=False)
            if parsed_ip in network:
                return
        except ValueError:
            continue

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Source IP is not permitted to invoke internal job tick.",
    )


def _check_rate_limit(client_ip: str) -> None:
    limit = max(1, int(settings.INTERNAL_CRON_RATE_LIMIT_PER_MIN))
    now = time.monotonic()
    cutoff = now - 60.0

    with _rate_lock:
        bucket = _request_timestamps[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded on internal cron tick endpoint.",
                headers={"Retry-After": "60"},
            )
        bucket.append(now)


def _verify_cron_auth(request: Request, raw_body: bytes) -> None:
    secret = (settings.INTERNAL_CRON_SECRET or "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal cron tick secret is not configured.",
        )

    # Option 1: Direct shared secret header or Authorization Bearer token
    cron_secret = request.headers.get("x-cron-secret")
    if cron_secret and hmac.compare_digest(cron_secret.strip(), secret):
        return

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
        if bearer_token and hmac.compare_digest(bearer_token, secret):
            return

    # Option 2: HMAC-SHA256 signature (`X-Cron-Timestamp` + `X-Cron-Signature`)
    ts_header = request.headers.get("x-cron-timestamp")
    sig_header = request.headers.get("x-cron-signature")
    if ts_header and sig_header:
        try:
            ts_val = int(ts_header.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid X-Cron-Timestamp header.",
            ) from exc

        skew = abs(int(time.time()) - ts_val)
        if skew > int(settings.INTERNAL_CRON_MAX_SKEW_SECONDS):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Cron signature timestamp outside permitted clock skew.",
            )

        clean_sig = sig_header.strip()
        if clean_sig.lower().startswith("sha256="):
            clean_sig = clean_sig[7:]

        signed_payload = f"{ts_val}.".encode("utf-8") + raw_body
        expected_sig = hmac.new(
            secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        if hmac.compare_digest(clean_sig.lower(), expected_sig.lower()):
            return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing cron authentication credentials.",
    )


class TickRequest(BaseModel):
    batch_size: Optional[int] = Field(default=None, ge=1, le=100)
    tenant_id: Optional[str] = None


@router.post("/tick")
async def execute_jobs_tick(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Secured host-cron worker tick endpoint (HMAC-SHA256 or shared-secret protected).
    Invokes the exact same JobQueueService.tick() pipeline used by the APScheduler fallback.
    """
    raw_body = await request.body()
    client_ip = _extract_client_ip(request)
    _check_ip_allowlist(client_ip)
    _verify_cron_auth(request, raw_body)
    _check_rate_limit(client_ip)

    batch_size: Optional[int] = None
    tenant_id: Optional[str] = None
    if raw_body.strip():
        try:
            body_json = await request.json()
            parsed = TickRequest.model_validate(body_json)
            batch_size = parsed.batch_size
            tenant_id = parsed.tenant_id
        except Exception:
            # Allow empty or non-JSON cron curl bodies without failing
            pass

    return await JobQueueService.tick(
        db=db,
        trigger_source="CRON_TICK",
        batch_size=batch_size,
        tenant_id=tenant_id,
    )

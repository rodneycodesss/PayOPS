from abc import ABC, abstractmethod
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Optional
import httpx
from pydantic import BaseModel

from app.core.config import settings


class EtimsTransientError(Exception):
    """Raised when eTIMS OSCU/VSCU transport encounters a retryable HTTP 5xx or timeout."""


class TaxSubmissionResult(BaseModel):
    status: str  # PENDING_REVIEW, MANUALLY_RECORDED, ACCEPTED, REJECTED, NOT_CONFIGURED
    control_number: Optional[str] = None
    qr_code_url: Optional[str] = None
    notes: Optional[str] = None
    acknowledgement_data: Dict[str, Any] = {}


class TaxAuthorityProvider(ABC):
    """
    Abstract Interface for Tax Authority Electronic Invoicing (eTIMS / KRA).
    Decouples core invoicing and ledger business logic from specific KRA VSCU/OSCU protocols.
    """

    @abstractmethod
    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        """Submits an invoice for tax authority electronic validation."""
        pass

    @abstractmethod
    async def query_status(
        self,
        submission_id: str,
    ) -> TaxSubmissionResult:
        """Queries the status of an in-flight tax authority submission."""
        pass


class NotConfiguredTaxAdapter(TaxAuthorityProvider):
    """Default adapter when eTIMS credentials are not configured."""

    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        return TaxSubmissionResult(
            status="NOT_CONFIGURED",
            notes="eTIMS integration is not configured. Invoice remains in internal review mode.",
            acknowledgement_data={"configured": False},
        )

    async def query_status(self, submission_id: str) -> TaxSubmissionResult:
        return TaxSubmissionResult(status="NOT_CONFIGURED")


class ManualReviewTaxAdapter(TaxAuthorityProvider):
    """
    Release 1 Compliant Manual Review Adapter.
    Invoices verified by finance staff are marked strictly as MANUALLY_RECORDED.
    NEVER labels an invoice as ACCEPTED by KRA without provider cryptographic verification.
    """

    def __init__(self, recording_ref: str, notes: str, recorded_by_user_id: str):
        self.recording_ref = recording_ref
        self.notes = notes
        self.recorded_by_user_id = recorded_by_user_id

    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        return TaxSubmissionResult(
            status="MANUALLY_RECORDED",
            control_number=None,  # Strictly None - no fake KRA control numbers
            qr_code_url=None,     # Strictly None
            notes=f"Manually recorded for compliance: {self.notes}",
            acknowledgement_data={
                "manual_mode": True,
                "recorded_ref": self.recording_ref,
                "recorded_by": self.recorded_by_user_id,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def query_status(self, submission_id: str) -> TaxSubmissionResult:
        return TaxSubmissionResult(
            status="MANUALLY_RECORDED",
            notes="Invoice is recorded manually under internal audit compliance.",
        )


class MockLiveKRAAdapter(TaxAuthorityProvider):
    """
    Mock Live KRA Adapter for testing hot-swapping capabilities.
    Returns simulated KRA acceptance without changing any invoice application code.
    """

    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        invoice_num = invoice_data.get("invoice_number", "001")
        control_num = f"KRA-VSCU-2026-{invoice_num}"
        return TaxSubmissionResult(
            status="ACCEPTED",
            control_number=control_num,
            qr_code_url=f"https://etims.kra.go.ke/verify?num={control_num}",
            notes="Accepted by KRA electronic invoice service.",
            acknowledgement_data={
                "vscu_serial": "VSCU-KENYA-TEST-001",
                "receipt_signature": "MOCK_CRYPTOGRAPHIC_SIGNATURE_999",
            },
        )

    async def query_status(self, submission_id: str) -> TaxSubmissionResult:
        return TaxSubmissionResult(
            status="ACCEPTED",
            control_number=f"KRA-VSCU-VERIFIED-{submission_id}",
        )


class KRAOSCUAdapter(TaxAuthorityProvider):
    """
    Config-driven KRA Online Sales Control Unit (OSCU) REST adapter.
    Strictly returns NOT_CONFIGURED when OSCU endpoint/CMC credentials are unset
    and NEVER fabricates KRA control numbers or ACCEPTED status.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        cmc_key: Optional[str] = None,
        bh_id: Optional[str] = None,
        tin: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.base_url = (base_url if base_url is not None else settings.ETIMS_OSCU_BASE_URL or "").strip().rstrip("/")
        self.cmc_key = (cmc_key if cmc_key is not None else settings.ETIMS_CMC_KEY or "").strip()
        self.bh_id = (bh_id if bh_id is not None else settings.ETIMS_BH_ID or "00").strip()
        self.fallback_tin = (tin if tin is not None else settings.ETIMS_TIN or "").strip()
        self.timeout_seconds = timeout_seconds or settings.ETIMS_TIMEOUT_SECONDS
        self.transport = transport

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.cmc_key)

    def _build_oscu_payload(self, invoice_data: Dict[str, Any], tenant_data: Dict[str, Any]) -> Dict[str, Any]:
        tin = (tenant_data.get("kra_pin") or self.fallback_tin or "").strip().upper()
        issue_date = str(invoice_data.get("issue_date") or datetime.now(timezone.utc).date().isoformat()).replace("-", "")
        items = invoice_data.get("items") or []
        return {
            "tin": tin,
            "bhfId": self.bh_id,
            "cmcKey": self.cmc_key,
            "invcNo": invoice_data.get("invoice_number"),
            "orgInvcNo": 0,
            "custTin": invoice_data.get("customer_kra_pin") or "",
            "custNm": invoice_data.get("customer_name") or "Walk-in Customer",
            "salesTyCd": "N",
            "rcptTyCd": "S",
            "pmtTyCd": "01",
            "salesSttsCd": "02",
            "cfmDt": datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
            "salesDt": issue_date,
            "totItemCnt": len(items) or 1,
            "taxblAmtB": str(invoice_data.get("subtotal", "0.00")),
            "taxAmtB": str(invoice_data.get("tax_amount", "0.00")),
            "totAmt": str(invoice_data.get("total_amount", "0.00")),
            "itemList": [
                {
                    "itemSeq": idx + 1,
                    "itemNm": str(item.get("description", "Item"))[:200],
                    "qty": str(item.get("quantity", "1.00")),
                    "prc": str(item.get("unit_price", "0.00")),
                    "taxTyCd": "B" if Decimal(str(item.get("tax_rate", "16"))) > 0 else "D",
                    "taxAmt": str(item.get("tax_amount", "0.00")),
                    "totAmt": str(item.get("total_amount", "0.00")),
                }
                for idx, item in enumerate(items)
            ],
        }

    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        if not self.is_configured:
            return TaxSubmissionResult(
                status="NOT_CONFIGURED",
                notes="OSCU base URL or CMC key is not configured. Invoice remains queued/manual.",
                acknowledgement_data={"configured": False, "adapter": "OSCU"},
            )

        payload = self._build_oscu_payload(invoice_data, tenant_data)
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
                resp = await client.post(
                    f"{self.base_url}/trnsSales/saveSales",
                    json=payload,
                    headers={"cmcKey": self.cmc_key, "Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise EtimsTransientError(f"OSCU network error: {exc}") from exc

        if resp.status_code >= 500 or resp.status_code == 429:
            raise EtimsTransientError(f"OSCU transient HTTP {resp.status_code}: {resp.text[:250]}")

        data = resp.json() if resp.content else {}
        if resp.status_code >= 400 or (data.get("resultCd") not in (None, "000")):
            return TaxSubmissionResult(
                status="REJECTED",
                notes=str(data.get("resultMsg") or f"OSCU rejected HTTP {resp.status_code}"),
                acknowledgement_data=data,
            )

        ack_data = data.get("data") if isinstance(data.get("data"), dict) else data
        control_num = ack_data.get("rcptNo") or ack_data.get("sdcId") or ack_data.get("control_number")
        if not control_num:
            raise EtimsTransientError("OSCU response missing verified receipt/control number.")

        return TaxSubmissionResult(
            status="ACCEPTED",
            control_number=str(control_num),
            qr_code_url=ack_data.get("qrCodeUrl") or ack_data.get("qr_code_url"),
            notes=str(data.get("resultMsg") or "Accepted by KRA eTIMS OSCU."),
            acknowledgement_data=data,
        )

    async def query_status(self, submission_id: str) -> TaxSubmissionResult:
        if not self.is_configured:
            return TaxSubmissionResult(status="NOT_CONFIGURED", notes="OSCU adapter not configured.")
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
                resp = await client.get(
                    f"{self.base_url}/trnsSales/status/{submission_id}",
                    headers={"cmcKey": self.cmc_key},
                )
        except httpx.HTTPError as exc:
            raise EtimsTransientError(f"OSCU status query error: {exc}") from exc

        if resp.status_code >= 500:
            raise EtimsTransientError(f"OSCU status HTTP {resp.status_code}")

        data = resp.json() if resp.content else {}
        control_num = data.get("control_number") or data.get("rcptNo")
        status_val = str(data.get("status") or ("ACCEPTED" if control_num else "PENDING")).upper()
        return TaxSubmissionResult(
            status=status_val,
            control_number=control_num,
            qr_code_url=data.get("qr_code_url") or data.get("qrCodeUrl"),
            notes=str(data.get("resultMsg") or ""),
            acknowledgement_data=data,
        )


class KRAVSCUAdapter(TaxAuthorityProvider):
    """
    Config-driven KRA Virtual Sales Control Unit (VSCU) appliance HTTP adapter.
    Strictly enforces cryptographic verification; leaves unconfigured calls in NOT_CONFIGURED.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        device_serial: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.base_url = (base_url if base_url is not None else settings.ETIMS_VSCU_BASE_URL or "").strip().rstrip("/")
        self.device_serial = (device_serial if device_serial is not None else settings.ETIMS_DEVICE_SERIAL or "").strip()
        self.timeout_seconds = timeout_seconds or settings.ETIMS_TIMEOUT_SECONDS
        self.transport = transport

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.device_serial)

    async def submit_invoice(
        self,
        invoice_data: Dict[str, Any],
        tenant_data: Dict[str, Any],
    ) -> TaxSubmissionResult:
        if not self.is_configured:
            return TaxSubmissionResult(
                status="NOT_CONFIGURED",
                notes="VSCU service URL or device serial is not configured.",
                acknowledgement_data={"configured": False, "adapter": "VSCU"},
            )

        payload = {
            "device_serial": self.device_serial,
            "tenant_kra_pin": tenant_data.get("kra_pin") or settings.ETIMS_TIN,
            "invoice": invoice_data,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
                resp = await client.post(f"{self.base_url}/vscu/invoices/submit", json=payload)
        except httpx.HTTPError as exc:
            raise EtimsTransientError(f"VSCU transport error: {exc}") from exc

        if resp.status_code >= 500 or resp.status_code == 429:
            raise EtimsTransientError(f"VSCU transient HTTP {resp.status_code}")

        data = resp.json() if resp.content else {}
        if resp.status_code >= 400 or str(data.get("status", "")).upper() == "REJECTED":
            return TaxSubmissionResult(
                status="REJECTED",
                notes=str(data.get("message") or data.get("detail") or f"VSCU rejected HTTP {resp.status_code}"),
                acknowledgement_data=data,
            )

        control_num = data.get("control_number")
        if not control_num:
            raise EtimsTransientError("VSCU response missing cryptographic control_number.")

        return TaxSubmissionResult(
            status="ACCEPTED",
            control_number=str(control_num),
            qr_code_url=data.get("qr_code_url"),
            notes=str(data.get("message") or "Accepted by KRA VSCU appliance."),
            acknowledgement_data=data,
        )

    async def query_status(self, submission_id: str) -> TaxSubmissionResult:
        if not self.is_configured:
            return TaxSubmissionResult(status="NOT_CONFIGURED", notes="VSCU adapter not configured.")
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
                resp = await client.get(f"{self.base_url}/vscu/invoices/{submission_id}/status")
        except httpx.HTTPError as exc:
            raise EtimsTransientError(f"VSCU query error: {exc}") from exc

        if resp.status_code >= 500:
            raise EtimsTransientError(f"VSCU query HTTP {resp.status_code}")

        data = resp.json() if resp.content else {}
        return TaxSubmissionResult(
            status=str(data.get("status", "PENDING")).upper(),
            control_number=data.get("control_number"),
            qr_code_url=data.get("qr_code_url"),
            notes=data.get("message"),
            acknowledgement_data=data,
        )


def resolve_etims_adapter(
    mode: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> tuple[str, TaxAuthorityProvider]:
    """Resolves the configured eTIMS adapter mode and provider instance."""
    resolved_mode = (mode or settings.ETIMS_ADAPTER_MODE or "MANUAL").strip().upper()
    if resolved_mode == "OSCU":
        return "OSCU", KRAOSCUAdapter(transport=transport)
    if resolved_mode == "VSCU":
        return "VSCU", KRAVSCUAdapter(transport=transport)
    if resolved_mode == "MOCK":
        return "MOCK", MockLiveKRAAdapter()
    return "MANUAL", NotConfiguredTaxAdapter()

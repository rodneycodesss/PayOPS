"""
Authoritative subscription plan catalog, trial thresholds, and monthly SMS quotas.
Used by TrialService (Phase 5), SmsService (Phase 5), and billing metering (Phase 6).
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Optional


@dataclass(frozen=True)
class PlanDefinition:
    code: str
    display_name: str
    monthly_price_kes: Decimal
    monthly_sms_quota: int
    monthly_volume_limit_kes: Optional[Decimal]
    is_paid: bool
    trial_days: int = 0
    trial_cap_kes: Optional[Decimal] = None


PLAN_CATALOG: Dict[str, PlanDefinition] = {
    "FREE_TRIAL": PlanDefinition(
        code="FREE_TRIAL",
        display_name="Free Trial (14 Days / KSh 80K)",
        monthly_price_kes=Decimal("0.00"),
        monthly_sms_quota=0,
        monthly_volume_limit_kes=Decimal("80000.00"),
        is_paid=False,
        trial_days=14,
        trial_cap_kes=Decimal("80000.00"),
    ),
    "STARTER": PlanDefinition(
        code="STARTER",
        display_name="Starter",
        monthly_price_kes=Decimal("1499.00"),
        monthly_sms_quota=500,
        monthly_volume_limit_kes=Decimal("100000.00"),
        is_paid=True,
    ),
    "BUSINESS": PlanDefinition(
        code="BUSINESS",
        display_name="Business",
        monthly_price_kes=Decimal("3499.00"),
        monthly_sms_quota=1000,
        monthly_volume_limit_kes=Decimal("500000.00"),
        is_paid=True,
    ),
    "GROWTH": PlanDefinition(
        code="GROWTH",
        display_name="Growth",
        monthly_price_kes=Decimal("6999.00"),
        monthly_sms_quota=2500,
        monthly_volume_limit_kes=Decimal("2000000.00"),
        is_paid=True,
    ),
    "SCALE": PlanDefinition(
        code="SCALE",
        display_name="Scale",
        monthly_price_kes=Decimal("14999.00"),
        monthly_sms_quota=5000,
        monthly_volume_limit_kes=None,
        is_paid=True,
    ),
}


def get_plan_definition(plan_code: Optional[str]) -> PlanDefinition:
    key = (plan_code or "FREE_TRIAL").strip().upper()
    return PLAN_CATALOG.get(key, PLAN_CATALOG["FREE_TRIAL"])

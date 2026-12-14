"""
Authoritative subscription plan catalog, trial thresholds, and monthly SMS quotas.
Used by TrialService (Phase 5), SmsService (Phase 5), and billing metering (Phase 6).
"""

from dataclasses import dataclass, replace
from decimal import Decimal
import json
from typing import Dict, List, Optional

from app.core.config import settings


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


PLAN_ORDER: List[str] = ["FREE_TRIAL", "STARTER", "BUSINESS", "GROWTH", "SCALE"]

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


def get_resolved_plan_catalog() -> Dict[str, PlanDefinition]:
    catalog = dict(PLAN_CATALOG)
    raw = (getattr(settings, "PLAN_PRICING_OVERRIDES_JSON", None) or "").strip()
    if not raw:
        return catalog
    try:
        overrides = json.loads(raw)
        if not isinstance(overrides, dict):
            return catalog
        for code, cfg in overrides.items():
            key = str(code).strip().upper()
            if key not in catalog or not isinstance(cfg, dict):
                continue
            base = catalog[key]
            kwargs = {}
            if "monthly_price_kes" in cfg and cfg["monthly_price_kes"] is not None:
                kwargs["monthly_price_kes"] = Decimal(str(cfg["monthly_price_kes"]))
            if "monthly_sms_quota" in cfg and cfg["monthly_sms_quota"] is not None:
                kwargs["monthly_sms_quota"] = max(0, int(cfg["monthly_sms_quota"]))
            if "monthly_volume_limit_kes" in cfg:
                val = cfg["monthly_volume_limit_kes"]
                kwargs["monthly_volume_limit_kes"] = None if val is None else Decimal(str(val))
            if "display_name" in cfg and cfg["display_name"]:
                kwargs["display_name"] = str(cfg["display_name"])
            if kwargs:
                catalog[key] = replace(base, **kwargs)
    except Exception:
        pass
    return catalog


def get_plan_definition(plan_code: Optional[str]) -> PlanDefinition:
    catalog = get_resolved_plan_catalog()
    key = (plan_code or "FREE_TRIAL").strip().upper()
    return catalog.get(key, catalog["FREE_TRIAL"])


def get_next_upgrade_plan(current_plan_code: Optional[str]) -> Optional[PlanDefinition]:
    key = (current_plan_code or "FREE_TRIAL").strip().upper()
    if key not in PLAN_ORDER:
        return get_plan_definition("STARTER")
    idx = PLAN_ORDER.index(key)
    if idx + 1 >= len(PLAN_ORDER):
        return None
    return get_plan_definition(PLAN_ORDER[idx + 1])

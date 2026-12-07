from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from apscheduler.triggers.cron import CronTrigger


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalizes naive datetimes (e.g. from SQLite test driver) to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_cron_expression(cron_expression: str, tz_name: str = "Africa/Nairobi") -> CronTrigger:
    """
    Validates a 5-field crontab expression using APScheduler's CronTrigger.
    Raises ValueError if invalid.
    """
    tz = ZoneInfo(tz_name)
    return CronTrigger.from_crontab(cron_expression.strip(), timezone=tz)


def compute_next_run(
    cron_expression: str,
    tz_name: str = "Africa/Nairobi",
    after: datetime | None = None,
) -> datetime:
    """
    Computes the next UTC execution timestamp for a 5-field cron schedule strictly after `after`.
    """
    ref_utc = ensure_utc(after) or datetime.now(timezone.utc)
    trigger = validate_cron_expression(cron_expression, tz_name)
    tz = ZoneInfo(tz_name)
    ref_local = ref_utc.astimezone(tz)
    next_local = trigger.get_next_fire_time(None, ref_local)
    if next_local is None:
        raise ValueError(f"Cron expression '{cron_expression}' produces no future fire times.")
    return next_local.astimezone(timezone.utc)

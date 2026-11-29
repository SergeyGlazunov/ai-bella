from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from contour.config import Config


def _parse_hhmm(value: str) -> time:
    hour, minute = map(int, value.split(":", 1))
    return time(hour, minute)


def _local_time(now: datetime, timezone: str) -> time:
    tz = ZoneInfo(timezone)
    if now.tzinfo is None:
        local = now.replace(tzinfo=tz)
    else:
        local = now.astimezone(tz)
    return local.time()


def _in_window(now: datetime, cfg: Config) -> bool:
    start = _parse_hhmm(cfg.schedule.window_start)
    end = _parse_hhmm(cfg.schedule.window_end)
    current = _local_time(now, cfg.schedule.timezone)
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def elapsed_in_window(now: datetime, cfg: Config) -> float:
    """Seconds since today's (or overnight) window_start. 0 if before start."""
    tz = ZoneInfo(cfg.schedule.timezone)
    if now.tzinfo is None:
        local = now.replace(tzinfo=tz)
    else:
        local = now.astimezone(tz)
    start = _parse_hhmm(cfg.schedule.window_start)
    start_dt = datetime.combine(local.date(), start, tzinfo=tz)
    if local < start_dt:
        start_dt -= timedelta(days=1)
    return max(0.0, (local - start_dt).total_seconds())


def seconds_until_window_end(now: datetime, cfg: Config) -> float:
    tz = ZoneInfo(cfg.schedule.timezone)
    if now.tzinfo is None:
        local = now.replace(tzinfo=tz)
    else:
        local = now.astimezone(tz)
    end = _parse_hhmm(cfg.schedule.window_end)
    end_dt = datetime.combine(local.date(), end, tzinfo=tz)
    start = _parse_hhmm(cfg.schedule.window_start)
    if start > end and local.time() >= start:
        end_dt += timedelta(days=1)
    return max(0.0, (end_dt - local).total_seconds())


# A deadline that passed less than this long ago still counts as "this
# morning, already passed"; further back, the next occurrence is meant (the
# evening/night before the next morning's deadline).
_OBSERVE_DEADLINE_PASSED_HOURS = 12.0


def seconds_until_observe_deadline(now: datetime, cfg: Config) -> float | None:
    """Seconds until ``schedule.observe_deadline`` (None when not configured).

    Timezone-aware (``schedule.timezone``) and midnight-safe: at 23:30 with a
    07:00 deadline the answer is the next morning (27000 s). ``0.0`` when the
    deadline already passed this morning (07:05 → 0.0).
    """
    raw = getattr(cfg.schedule, "observe_deadline", None)
    if not raw:
        return None
    tz = ZoneInfo(cfg.schedule.timezone)
    local = now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)
    deadline = _parse_hhmm(raw)
    today = datetime.combine(local.date(), deadline, tzinfo=tz)
    if local < today:
        return (today - local).total_seconds()
    passed = (local - today).total_seconds()
    if passed < _OBSERVE_DEADLINE_PASSED_HOURS * 3600:
        return 0.0
    return ((today + timedelta(days=1)) - local).total_seconds()


def remaining_write_seconds(
    *,
    now: datetime,
    cfg: Config,
    measure: bool,
    elapsed_monotonic: float = 0.0,
) -> float:
    """Seconds left in the window to *start* a new stage. Does not kill running jobs."""
    del measure, elapsed_monotonic
    if not _in_window(now, cfg):
        return 0.0
    return seconds_until_window_end(now, cfg)


def may_write(*, now: datetime, cfg: Config, is_timer: bool, measure: bool) -> str:
    """Window gates starting work. Duration warn is not a write lock."""
    del is_timer, measure
    if not _in_window(now, cfg):
        return "deferred_window"
    return "ok"


def duration_warn_seconds(cfg: Config) -> int | None:
    warn = getattr(cfg.schedule, "duration_warn_seconds", None)
    if warn is not None:
        return warn
    return cfg.schedule.build_deadline_seconds

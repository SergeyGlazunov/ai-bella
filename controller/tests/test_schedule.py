from datetime import datetime
from pathlib import Path

import yaml
from zoneinfo import ZoneInfo

from contour.config import Config, load_config
from contour.schedule import may_write

EXAMPLE = Path(__file__).resolve().parents[2] / "contour.example.yaml"
VLAD = ZoneInfo("Asia/Vladivostok")


def _make_config(tmp_path: Path, **schedule_overrides: object) -> Config:
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["schedule"].update(schedule_overrides)
    cfg_path = tmp_path / "contour.yaml"
    cfg_path.write_text(yaml.dump(raw, sort_keys=False), encoding="utf-8")
    return load_config(str(cfg_path))


def _now(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 9, 20, hour, minute, tzinfo=VLAD)


def test_outside_window_at_noon_deferred(tmp_path: Path):
    cfg = _make_config(tmp_path)
    assert (
        may_write(now=_now(12, 0), cfg=cfg, is_timer=False, measure=False)
        == "deferred_window"
    )


def test_inside_window_null_warn_timer_and_cli_ok(tmp_path: Path):
    """Null duration_warn_seconds must not block automatic writes (assignment §3)."""
    cfg = _make_config(tmp_path, duration_warn_seconds=None, build_deadline_seconds=None)
    assert (
        may_write(now=_now(2, 0), cfg=cfg, is_timer=True, measure=False) == "ok"
    )
    assert (
        may_write(now=_now(2, 0), cfg=cfg, is_timer=False, measure=False) == "ok"
    )


def test_inside_window_warn_threshold_does_not_defer(tmp_path: Path):
    cfg = _make_config(tmp_path, duration_warn_seconds=60)
    assert (
        may_write(now=_now(2, 0), cfg=cfg, is_timer=True, measure=False) == "ok"
    )


def test_inside_window_with_deadline_ok(tmp_path: Path):
    cfg = _make_config(tmp_path, build_deadline_seconds=3600)
    assert (
        may_write(now=_now(2, 0), cfg=cfg, is_timer=False, measure=False) == "ok"
    )


def test_seconds_until_observe_deadline_overnight(tmp_path: Path):
    from contour.schedule import seconds_until_observe_deadline

    cfg = _make_config(tmp_path, observe_deadline="07:00")
    assert cfg.schedule.observe_deadline == "07:00"
    assert seconds_until_observe_deadline(_now(1, 50), cfg) == 18600.0
    assert seconds_until_observe_deadline(
        datetime(2026, 9, 20, 23, 30, tzinfo=VLAD), cfg
    ) == 27000.0
    assert seconds_until_observe_deadline(_now(7, 5), cfg) == 0.0
    assert seconds_until_observe_deadline(_now(12, 0), cfg) == 0.0


def test_seconds_until_observe_deadline_converts_timezone(tmp_path: Path):
    from datetime import timezone

    from contour.schedule import seconds_until_observe_deadline

    cfg = _make_config(tmp_path, observe_deadline="07:00")
    # 15:50Z on the 19th is 01:50 in Vladivostok (UTC+10) on the 20th.
    now = datetime(2026, 9, 19, 15, 50, tzinfo=timezone.utc)
    assert seconds_until_observe_deadline(now, cfg) == 18600.0


def test_observe_deadline_optional_and_validated(tmp_path: Path):
    import pytest

    from contour.schedule import seconds_until_observe_deadline

    cfg_none = _make_config(tmp_path, observe_deadline=None)
    assert cfg_none.schedule.observe_deadline is None
    assert seconds_until_observe_deadline(_now(2, 0), cfg_none) is None
    for bad in ("25:00", "7", "07:60", 420):
        with pytest.raises(ValueError, match="observe_deadline"):
            _make_config(tmp_path, observe_deadline=bad)

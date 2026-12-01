from __future__ import annotations

from pathlib import Path

from contour.config import load_config
from contour.scheduler import order_databases_for_night, select_databases

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_select_databases_orders_package_before_git():
    cfg = load_config(str(FIXTURES / "config-v2.yaml"))
    # Fixture YAML key order is ubd, kb, klon_opl — schedule must flip packages first.
    names = [db.name for db in select_databases(cfg)]
    assert names[0] in {"kb", "klon_opl"}
    assert names[-1] == "ubd"
    assert names.index("klon_opl") < names.index("ubd")
    assert names.index("kb") < names.index("ubd")


def test_order_stable_within_kind():
    cfg = load_config(str(FIXTURES / "config-v2.yaml"))
    ordered = order_databases_for_night(list(cfg.databases.values()))
    # Both kb and klon are package; klon has no graph so before kb+graph.
    names = [db.name for db in ordered]
    assert names.index("klon_opl") < names.index("kb")
    assert names.index("kb") < names.index("ubd")

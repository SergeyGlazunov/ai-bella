"""Nightly database ordering and outcome aggregation."""

from __future__ import annotations

from collections.abc import Sequence

from contour.config import (
    DatabaseConfig,
    PackageSourceConfig,
    enabled_databases,
)


def database_schedule_rank(database: DatabaseConfig) -> tuple[int, int]:
    """Lower runs earlier: package before git; within kind, no-graph before graph."""
    is_package = isinstance(database.source, PackageSourceConfig)
    has_graph = "graph" in set(database.required_layers)
    kind = 0 if is_package else 1
    weight = 1 if has_graph else 0
    return (kind, weight)


def order_databases_for_night(
    databases: Sequence[DatabaseConfig],
) -> list[DatabaseConfig]:
    """Stable schedule: light package DBs before heavy git/graph FULL work."""
    indexed = list(enumerate(databases))
    indexed.sort(key=lambda item: (*database_schedule_rank(item[1]), item[0]))
    return [db for _i, db in indexed]


def select_databases(
    cfg, database: str | None = None
) -> list[DatabaseConfig]:
    """Enabled databases, scheduled for night (or a single named profile)."""
    databases = cfg.databases or {}
    if database is not None:
        selected = databases.get(database)
        if selected is None:
            raise ValueError(f"unknown database: {database}")
        if not selected.enabled:
            raise ValueError(f"database disabled: {database}")
        return [selected]
    return order_databases_for_night(list(enabled_databases(cfg).values()))


def aggregate_database_results(results: Sequence[tuple[str, str]]) -> str:
    """Combine per-database outcomes: any failed → failed; else deferred; else success."""
    statuses = [status for _name, status in results]
    if any(status == "failed" for status in statuses):
        return "failed"
    if any(status == "deferred" for status in statuses):
        return "deferred"
    return "success"

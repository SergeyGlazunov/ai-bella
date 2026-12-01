from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from contour import alert as alert_mod
from contour import dockerutil, gitutil
from contour.adapters import MissingAdapters
from contour.config import (
    DatabaseConfig,
    GitSourceConfig,
    PackageSourceConfig,
    enabled_databases,
)
from contour.db import get_meta, init_db, set_meta
from contour.index_graph import (
    copy_job_logs,
    set_graph_full_needed,
)
from contour.lock import acquire
from contour.schedule import (
    duration_warn_seconds,
    may_write,
    seconds_until_observe_deadline,
)
from contour.runtime_policy import DEFAULT_RUNTIME_POLICY, WriterStillAlive
from contour.scheduler import (
    aggregate_database_results,
    order_databases_for_night,
    select_databases,
)
from contour.state import StateStore, _utc_now
from contour.verify import SubprocessGitDiffRunner

DEFAULT_DB = "/srv/ai-contour/state/state.db"
DEFAULT_LOCK = "/srv/ai-contour/locks/sync.lock"

DatabaseRunner = Callable[..., str]

# Re-export scheduler helpers for existing importers.
__all__ = (
    "aggregate_database_results",
    "order_databases_for_night",
    "select_databases",
)


@dataclass(frozen=True)
class RuntimePaths:
    db_path: str
    lock_path: str


def resolve_runtime_paths(
    cfg,
    *,
    paths: RuntimePaths | None = None,
    db_path: str | None = None,
    lock_path: str | None = None,
) -> RuntimePaths:
    """Resolve SQLite/lock paths without letting empty CLI defaults win.

    Priority: explicit ``paths`` → explicit ``db_path``/``lock_path`` kwargs →
    ``cfg.runtime`` → legacy defaults.
    """
    if paths is not None:
        return paths
    runtime = getattr(cfg, "runtime", None)
    resolved_db = db_path
    resolved_lock = lock_path
    if resolved_db is None:
        resolved_db = runtime.db_path if runtime is not None else DEFAULT_DB
    if resolved_lock is None:
        resolved_lock = runtime.lock_path if runtime is not None else DEFAULT_LOCK
    return RuntimePaths(db_path=resolved_db, lock_path=resolved_lock)


def _reads_still_closed_lines(
    conn: sqlite3.Connection, name: str, *, cfg=None, docker=None
) -> list[str]:
    """Explicit warning when read-window flags (or the graph MCP) were left behind."""
    db = None
    if cfg is not None:
        db = (getattr(cfg, "databases", None) or {}).get(name)
    layers = list(db.required_layers) if db is not None else ["code_index", "graph"]
    lines: list[str] = []
    for layer in ("code_index", "graph"):
        if layer not in layers:
            continue
        if get_meta(conn, f"reads_closed:{name}:{layer}") != "1":
            continue
        if db is not None:
            container = (
                db.services.graph_mcp if layer == "graph" else db.services.bsl_container
            )
        else:
            container = "?"
        lines.append(
            f"  ! {name}: reads_closed flag still set for layer {layer} "
            f"(service {container}); restore with: "
            f"contour open --database {name} --force"
        )
    if db is not None and docker is not None and "graph" in layers:
        container = db.services.graph_mcp
        try:
            status = (
                docker.run(
                    ["docker", "inspect", "-f", "{{.State.Status}}", container]
                ).stdout
                or ""
            ).strip()
        except Exception:
            status = ""
        if status and status != "running":
            lines.append(
                f"  ! {name}: graph MCP {container} is {status}; restore with: "
                f"docker start {container} (or contour open --database {name} --force)"
            )
    return lines


def format_nightly_alert(
    conn: sqlite3.Connection,
    outcomes: Sequence[tuple[str, str]],
    *,
    cfg=None,
    docker=None,
) -> str:
    """One actionable alert body: database, stage, revision, reason, log_path."""
    lines: list[str] = ["contour nightly aggregate:"]
    for name, status in outcomes:
        if status == "success":
            continue
        row = conn.execute(
            """
            SELECT lifecycle_status, published_revision, detail
            FROM database_state WHERE database = ?
            """,
            (name,),
        ).fetchone()
        run = conn.execute(
            """
            SELECT id, target_revision, result, message FROM runs
            WHERE database = ? ORDER BY id DESC LIMIT 1
            """,
            (name,),
        ).fetchone()
        job = None
        if run is not None:
            job = conn.execute(
                """
                SELECT stage, log_path FROM jobs
                WHERE database = ? AND run_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (name, int(run["id"])),
            ).fetchone()
        if job is None and status in {"deferred", "failed"}:
            # The latest run is often a bare deferral record; surface the real
            # log of the most recent failed/stopped writer job (e.g. graph_full
            # stopped at the observe deadline) instead of "(log unavailable)".
            job = conn.execute(
                """
                SELECT stage, log_path FROM jobs
                WHERE database = ? AND status = 'failed'
                  AND log_path IS NOT NULL AND log_path != ''
                ORDER BY id DESC LIMIT 1
                """,
                (name,),
            ).fetchone()
        reason = (run["message"] if run is not None else None) or (
            row["detail"] if row is not None else None
        ) or status
        if job is not None:
            stage = str(job["stage"] or "?")
            log_path = str(job["log_path"] or "(log unavailable)")
        else:
            # Prefer explicit stage= from the run message over a stale job.
            stage = "?"
            if isinstance(reason, str) and "stage=" in reason:
                part = reason.split("stage=", 1)[1]
                stage = part.split()[0].strip(",") or "?"
            elif row is not None and row["lifecycle_status"]:
                stage = str(row["lifecycle_status"])
            log_path = "(log unavailable)"
        revision = (run["target_revision"] if run is not None else None) or (
            row["published_revision"] if row is not None else None
        ) or "?"
        lines.append(
            f"- {name}: stage={stage} revision={revision} "
            f"result={status} reason={reason} log={log_path}"
        )
        lines.extend(
            _reads_still_closed_lines(conn, name, cfg=cfg, docker=docker)
        )
    if len(lines) == 1:
        lines.append("- (no failed/deferred databases)")
    return "\n".join(lines)


def _safe_send(send, cfg, message: str) -> None:
    try:
        send(cfg, message)
    except Exception as exc:
        print(f"[contour] alert send failed: {exc}", file=sys.stderr)


def _normalize_db_result(status: str) -> str:
    if status == "published":
        return "success"
    return status


def _source_kind(database: DatabaseConfig) -> str:
    return "git" if isinstance(database.source, GitSourceConfig) else "package"


def _accepted_root_for(cfg, database: DatabaseConfig) -> Path:
    return Path(cfg.runtime.root) / "accepted" / database.name


def _package_finished_at(package) -> datetime:
    from contour.packages import _parse_timestamp

    return _parse_timestamp(package.manifest.finished_at, "finished_at")


def _published_package_finished_at(
    accepted_root: Path, database: str, published_revision: str | None
) -> datetime | None:
    """Finished_at of the accepted package that matches published_revision."""
    if not published_revision:
        return None
    from contour.packages import PackageError, iter_ready_package_dirs, validate_package

    for path in iter_ready_package_dirs(accepted_root):
        try:
            package = validate_package(
                path, frozenset({database}), verify_checksum=False
            )
        except PackageError:
            continue
        if package.revision == published_revision:
            return _package_finished_at(package)
    return None


def _package_is_stale(
    package,
    *,
    published_revision: str | None,
    published_finished_at: datetime | None,
) -> bool:
    """True when package must not become the next update (already applied or older)."""
    if published_revision and package.revision == published_revision:
        return True
    if published_finished_at is not None:
        return _package_finished_at(package) <= published_finished_at
    return False


def _live_layer_identities(
    database: DatabaseConfig, layer: str, docker
) -> tuple[str, str]:
    """Return (storage_id, indexer_version) for a required layer from live Docker.

    Raises on inspect failure — callers must not treat unknown identity as matching.
    """
    if layer == "code_index":
        storage = dockerutil.volume_identity(
            database.storage.code_index_volume, runner=docker
        )
        version = dockerutil.image_id(
            database.services.bsl_container, runner=docker
        )
        return storage, version
    if layer == "graph":
        storage = dockerutil.volume_identity(
            database.storage.graph_volume, runner=docker
        )
        version = dockerutil.image_id(
            database.services.graph_mcp, runner=docker
        )
        return storage, version
    raise ValueError(f"unsupported layer for live identity: {layer}")


def _layers_sqlite_ready(
    database: DatabaseConfig,
    revision: str,
    conn: sqlite3.Connection,
) -> bool:
    for layer in database.required_layers:
        row = conn.execute(
            """
            SELECT status, applied_revision FROM layer_state
            WHERE database = ? AND layer = ?
            """,
            (database.name, layer),
        ).fetchone()
        if (
            row is None
            or str(row["status"]) != "ready"
            or str(row["applied_revision"] or "") != revision
        ):
            return False
    return True


def _live_storage_status(
    database: DatabaseConfig,
    revision: str,
    conn: sqlite3.Connection,
    docker,
) -> str:
    """Return match|changed|unknown|not_ready for required layers at revision."""
    if not _layers_sqlite_ready(database, revision, conn):
        return "not_ready"
    for layer in database.required_layers:
        try:
            live_storage, live_version = _live_layer_identities(
                database, layer, docker
            )
        except Exception:
            return "unknown"
        if storage_identity_changed(
            conn,
            database.name,
            layer,
            current_storage_id=live_storage,
            current_indexer_version=live_version,
        ):
            return "changed"
    return "match"


def _layers_ready_with_live_storage(
    database: DatabaseConfig,
    revision: str,
    conn: sqlite3.Connection,
    docker,
) -> bool:
    """True only when SQLite ready and live identity is confirmed to match."""
    return _live_storage_status(database, revision, conn, docker) == "match"


def _published_needs_recovery(
    database: DatabaseConfig,
    conn: sqlite3.Connection,
    state: StateStore,
    docker,
) -> bool:
    from contour.index_graph import is_graph_full_needed
    from contour.sources import published_path_for, read_revision

    if state.required_recovery(database.name):
        return True
    if is_graph_full_needed(conn, database.name):
        return True
    published = published_path_for(database)
    if not published.is_dir():
        return False
    revision = read_revision(published)
    if not revision:
        return False
    status = _live_storage_status(database, revision, conn, docker)
    # Unknown inspect → defer, do not force rebuild from published tree.
    return status in {"not_ready", "changed"}


def _recovery_source_note(
    database: DatabaseConfig,
    published_revision: str,
    git=None,
) -> str:
    """Alert text for a git-source database that updates from recovery.

    Recovery republishes the local tree and never fetches upstream. Without
    this note an upstream that moved ahead stays invisible behind green
    "published" runs (2026-10-26 incident: UBD frozen on a 10-day-old
    revision for eight green nights). Best-effort: the upstream check must
    never break the recovery run itself — a failed fetch degrades to a
    shorter note.
    """
    git = git if git is not None else _GitutilOps()
    source = database.source
    prefix = f"{database.name}: recovery from published {published_revision[:12]}; "
    if not isinstance(source, GitSourceConfig):
        return prefix + "source check skipped (not a git source)"
    try:
        git.fetch(Path(source.path))
        origin_rev = git.rev_parse(
            Path(source.path), f"origin/{source.branch}"
        )
    except Exception as exc:  # noqa: BLE001 — visibility only, never fatal
        return prefix + f"source check skipped (fetch failed: {type(exc).__name__})"
    if origin_rev == published_revision:
        return prefix + f"upstream {source.branch} unchanged"
    return (
        prefix
        + f"upstream {source.branch} is ahead: {origin_rev[:12]} != published"
    )


def _docker_for_database(database: DatabaseConfig, base_docker):
    """Wrap ``base_docker`` with this database's idle_probe when configured."""
    adapters = getattr(database, "adapters", None)
    idle = getattr(adapters, "idle_probe", None) if adapters is not None else None
    if not idle:
        return base_docker
    from contour.adapters import CommandEngine, profile_adapter_env

    underlying = getattr(base_docker, "_runner", base_docker)
    return CommandEngine(
        list(idle),
        runner=underlying,
        env=profile_adapter_env(database),
    )


def _watch_reload_for_database(database: DatabaseConfig, fallback=None):
    """Profile-scoped BSL reload. Never hide failure behind another database."""
    del fallback

    def _reload() -> None:
        from contour.bsl_ctl import reload_bsl_daemon

        reload_bsl_daemon(database)

    return _reload


def _sole_enabled_database_name(cfg) -> str | None:
    enabled = enabled_databases(cfg)
    if len(enabled) != 1:
        return None
    return next(iter(enabled))


def _runtime_observe_cap(cfg) -> float | None:
    """runtime.writer_max_observe_seconds when set (None → policy default)."""
    runtime = getattr(cfg, "runtime", None)
    if runtime is None:
        return None
    return getattr(runtime, "writer_max_observe_seconds", None)


def effective_observe_cap(
    cfg, now: datetime, *, force_window: bool = False
) -> float | None:
    """Observation cap for one writer stage.

    ``force_window``: only ``runtime.writer_max_observe_seconds`` applies (a
    manual daytime run is not killed by a morning ``observe_deadline``).
    Otherwise ``min(writer_max, max(60, seconds_until_observe_deadline))``;
    ``0.0`` once the deadline has passed (defer before starting).
    """
    writer_max = _runtime_observe_cap(cfg)
    if force_window:
        return writer_max
    remaining = seconds_until_observe_deadline(now, cfg)
    if remaining is None:
        return writer_max
    if remaining <= 0:
        return 0.0
    base = (
        float(writer_max)
        if writer_max is not None
        else float(DEFAULT_RUNTIME_POLICY.writer_max_observe_seconds)
    )
    return min(base, max(60.0, remaining))


def _preflight_free_space(cfg) -> None:
    """Refuse heavy update work when free space under runtime.root is low."""
    from contour import maintenance

    runtime = getattr(cfg, "runtime", None)
    root = (
        Path(runtime.root)
        if runtime is not None and runtime.root
        else Path("/srv/ai-contour")
    )
    min_free_gb = getattr(runtime, "min_free_gb", 5.0) if runtime is not None else 5.0
    maintenance.check_free_space(root, min_free_gb=float(min_free_gb))


def _prune_after_publish(
    cfg, database, conn: sqlite3.Connection, state, send, docker=None
) -> None:
    """Post-publish retention (review 1.2). Never fails the published result."""
    from contour import maintenance
    from contour.config import PackageSourceConfig
    from contour.remount_bsl import list_bsl_mount_roots
    from contour.sources import published_path_for

    runtime = getattr(cfg, "runtime", None)

    def _int_knob(name: str, default: int) -> int:
        value = getattr(runtime, name, default) if runtime is not None else default
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default

    try:
        if isinstance(database.source, PackageSourceConfig):
            published_revision = None
            try:
                published_revision = state.get_database(database.name)[
                    "published_revision"
                ]
            except Exception:
                published_revision = None
            maintenance.prune_accepted_packages(
                _accepted_root_for(cfg, database),
                published_revision=published_revision,
                keep=_int_knob("retain_packages", 3),
            )
        mounted_roots: list[str] = []
        if docker is not None and "code_index" in database.required_layers:
            mounted_roots = list_bsl_mount_roots(
                docker, [database.services.bsl_container]
            )
        maintenance.prune_previous_sources(
            published_path_for(database), keep=1, mounted_roots=mounted_roots
        )
        maintenance.prune_run_history(conn, days=_int_knob("retain_runs_days", 90))
    except Exception as exc:
        _safe_send(send, cfg, f"{database.name}: retention prune failed: {exc}")


def _default_v2_database_runner(
    database: DatabaseConfig,
    *,
    cfg,
    conn: sqlite3.Connection,
    state: StateStore,
    docker=None,
    send=None,
    may_write=None,
    watch_reload=None,
    observe_cap: float | None = None,
    observe_cap_fn: Callable[[], float | None] | None = None,
    **kwargs,
) -> str:
    """Production path: package/git source → ReadController → pipeline."""
    del kwargs
    from contour.adapters import build_probes
    from contour.index_graph import is_graph_full_needed
    from contour.packages import (
        PackageError,
        choose_newest_valid_package,
        claim_package,
        validate_package,
    )
    from contour.pipeline import ProfilesLayerRunner, run_database_pipeline
    from contour.reads import DatabaseReadController
    from contour.sources import (
        build_source_provider,
        published_path_for,
        read_revision,
    )

    provider = None
    if isinstance(database.source, PackageSourceConfig):
        inbox = Path(database.source.inbox)
        accepted_root = _accepted_root_for(cfg, database)
        inbox_pkg, warnings = choose_newest_valid_package(inbox, database.name)
        for item in warnings:
            if send is not None:
                _safe_send(send, cfg, f"{database.name}: package candidate: {item}")
        accepted_pkg, accepted_warnings = choose_newest_valid_package(
            accepted_root, database.name
        )
        for item in accepted_warnings:
            if send is not None:
                _safe_send(send, cfg, f"{database.name}: accepted candidate: {item}")

        db_row = state.get_database(database.name)
        published_revision = db_row["published_revision"]
        published_finished_at = _published_package_finished_at(
            accepted_root, database.name, published_revision
        )

        candidates: list[tuple[str, object]] = []
        if inbox_pkg is not None and not _package_is_stale(
            inbox_pkg,
            published_revision=published_revision,
            published_finished_at=published_finished_at,
        ):
            candidates.append(("inbox", inbox_pkg))
        if accepted_pkg is not None and not _package_is_stale(
            accepted_pkg,
            published_revision=published_revision,
            published_finished_at=published_finished_at,
        ):
            candidates.append(("accepted", accepted_pkg))
        candidates.sort(
            key=lambda item: (
                _package_finished_at(item[1]),
                item[1].manifest.export_id,
            ),
            reverse=True,
        )

        package = None
        if candidates:
            origin, chosen = candidates[0]
            if origin == "inbox":
                try:
                    claimed = claim_package(chosen, accepted_root)
                    package = validate_package(
                        claimed,
                        frozenset({database.name}),
                        verify_checksum=False,
                    )
                except (PackageError, OSError) as exc:
                    raise RuntimeError(f"package claim failed: {exc}") from exc
            else:
                package = chosen

        if package is not None:
            published = published_path_for(database)
            current = read_revision(published) if published.is_dir() else None
            db_state = state.get_database(database.name)
            fully_published = (
                str(db_state["published_revision"] or "") == package.revision
                and not state.required_recovery(database.name)
            )
            if (
                fully_published
                and current == package.revision
                and not is_graph_full_needed(conn, database.name)
            ):
                storage = _live_storage_status(
                    database, package.revision, conn, docker
                )
                if storage == "match":
                    run_id = state.start_run(database.name, package.revision)
                    state.finish_run(run_id, "deferred", "already published")
                    return "deferred"
                if storage == "unknown":
                    run_id = state.start_run(database.name, package.revision)
                    state.finish_run(
                        run_id, "deferred", "storage identity unknown"
                    )
                    return "deferred"
                # changed / not_ready → rebuild from this package
            provider = build_source_provider(database, cfg, package=package)
        elif _published_needs_recovery(database, conn, state, docker):
            published = published_path_for(database)
            if published.is_dir() and read_revision(published):
                provider = build_source_provider(database, cfg, recovery=True)
            else:
                run_id = state.start_run(database.name, "(pending)")
                state.finish_run(run_id, "deferred", "no new package")
                state.set_lifecycle(
                    database.name, "deferred", detail="no new package"
                )
                return "deferred"
        else:
            published = published_path_for(database)
            current = read_revision(published) if published.is_dir() else None
            if current and _live_storage_status(
                database, current, conn, docker
            ) == "unknown":
                run_id = state.start_run(database.name, current)
                state.finish_run(run_id, "deferred", "storage identity unknown")
                state.set_lifecycle(
                    database.name, "deferred", detail="storage identity unknown"
                )
                return "deferred"
            run_id = state.start_run(database.name, "(pending)")
            state.finish_run(run_id, "deferred", "no new package")
            state.set_lifecycle(database.name, "deferred", detail="no new package")
            return "deferred"
    else:
        # Git: identity-gate recovery republishes the local tree and skips
        # fetch. If upstream already moved ahead, prefer a normal update so a
        # stale image/volume identity cannot freeze source for many nights
        # (2026-10-26 class of failure). Upstream probe is best-effort: a
        # failed fetch must not block offline recovery of the published tree.
        prefer_upstream = False
        published = published_path_for(database)
        published_revision = (
            read_revision(published) if published.is_dir() else None
        )
        if isinstance(database.source, GitSourceConfig) and published_revision:
            from contour import gitutil

            repo = Path(database.source.path)
            try:
                gitutil.fetch(repo)
                origin_tip = gitutil.rev_parse(
                    repo, f"origin/{database.source.branch}"
                )
                if origin_tip and origin_tip != published_revision:
                    prefer_upstream = True
            except Exception:
                prefer_upstream = False

        needs_recovery = _published_needs_recovery(
            database, conn, state, docker
        )
        if needs_recovery and not prefer_upstream:
            if published_revision:
                if (
                    send is not None
                    and isinstance(database.source, GitSourceConfig)
                ):
                    # Fix 3 (2026-10-26): recovery never fetches upstream;
                    # make that visible instead of hiding behind green runs.
                    _safe_send(
                        send,
                        cfg,
                        _recovery_source_note(
                            database, published_revision
                        ),
                    )
                provider = build_source_provider(database, cfg, recovery=True)
            else:
                provider = build_source_provider(database, cfg)
        else:
            provider = build_source_provider(database, cfg)
            # Skip close/index when origin tip is already published and live.
            if isinstance(database.source, GitSourceConfig):
                from contour import gitutil

                repo = Path(database.source.path)
                try:
                    gitutil.fetch(repo)
                    origin_tip = gitutil.rev_parse(
                        repo, f"origin/{database.source.branch}"
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"git fetch/rev-parse failed: {exc}"
                    ) from exc
                state_published = str(
                    state.get_database(database.name)["published_revision"] or ""
                )
                if (
                    state_published == origin_tip
                    and not is_graph_full_needed(conn, database.name)
                ):
                    storage = _live_storage_status(
                        database, origin_tip, conn, docker
                    )
                    if storage == "match":
                        run_id = state.start_run(database.name, origin_tip)
                        state.finish_run(
                            run_id, "deferred", "already published"
                        )
                        return "deferred"
                    if storage == "unknown":
                        run_id = state.start_run(database.name, origin_tip)
                        state.finish_run(
                            run_id, "deferred", "storage identity unknown"
                        )
                        return "deferred"
                    # storage == "changed" and tip unchanged: fall through to
                    # reindex via the normal provider (refreshes identity).

    reload_fn = (
        watch_reload
        if watch_reload is not None
        else _watch_reload_for_database(database, None)
    )
    # Review 1.2: refuse heavy update work when free space is low — before
    # any clone/copy closes reads or touches sources.
    _preflight_free_space(cfg)
    reads = DatabaseReadController(
        database, conn, docker, watch_reload=reload_fn
    )
    probes = build_probes(
        database, docker, required_layers=frozenset(database.required_layers)
    )
    runtime = getattr(cfg, "runtime", None)
    logs_path = runtime.logs_path if runtime is not None else None
    # Review 1.5: duration warn fires from inside the observation loops while
    # the writer still runs (not only after the pipeline finishes).
    warn_key = f"duration_warned:{database.name}"
    set_meta(conn, warn_key, "")
    started = time.monotonic()

    def _on_observe() -> None:
        _maybe_duration_warn(
            cfg, conn, started, send, warn_key=warn_key, database=database.name
        )

    layers = ProfilesLayerRunner(
        conn=conn,
        docker_runner=docker,
        may_write=may_write,
        logs_path=logs_path,
        observe_cap=(
            observe_cap if observe_cap is not None else _runtime_observe_cap(cfg)
        ),
        observe_cap_fn=observe_cap_fn,
        on_observe=_on_observe,
    )
    result = run_database_pipeline(
        database,
        provider,
        state,
        reads,
        layers,
        probes,
        conn=conn,
        may_write=may_write,
        docker_runner=docker,
    )
    # Belt-and-suspenders: covers fast pipelines whose stages finished before
    # any observation chunk expired. Idempotent via the warn_key flag.
    _maybe_duration_warn(
        cfg, conn, started, send, warn_key=warn_key, database=database.name
    )
    status = _normalize_db_result(result.result)
    if status == "success":
        # Review 1.2: retention runs only after a verified publish and never
        # fails the published result.
        _prune_after_publish(cfg, database, conn, state, send, docker=docker)
    return status


class _GitutilOps:
    def fetch(self, repo) -> None:
        gitutil.fetch(repo)

    def is_dirty(self, repo) -> bool:
        return gitutil.is_dirty(repo)

    def ff_only(self, repo, branch: str) -> str:
        return gitutil.ff_only(repo, branch)

    def rev_parse(self, repo, ref: str) -> str:
        result = subprocess.run(
            ["git", "rev-parse", ref],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def diff_name_only(self, repo, old_sha: str, new_sha: str) -> list[str]:
        return SubprocessGitDiffRunner().diff_name_only(repo, old_sha, new_sha)

    def diff_deletions(self, repo, old_sha: str, new_sha: str) -> list[str]:
        return SubprocessGitDiffRunner().diff_deletions(repo, old_sha, new_sha)


class _Engine:
    """Default docker adapter. idle_probe is not configured (B08: no boolean stubs)."""

    def __init__(self, runner: dockerutil.DockerRunner | None = None) -> None:
        self._runner = runner if runner is not None else dockerutil.SubprocessRunner()

    def run(
        self, cmd: list[str], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self._runner.run(cmd, timeout=timeout)

    def idle_configured(self) -> bool:
        return False

    def idle_probe(self) -> bool:
        raise MissingAdapters("idle_probe adapter is not configured")


def _parse_wait_exit(stdout: str) -> int | None:
    text = (stdout or "").strip().splitlines()
    if not text:
        return None
    try:
        return int(text[-1].strip())
    except ValueError:
        return None


class WriterStateUnknown(RuntimeError):
    """Previous writer exists but its result cannot be determined."""


def _container_status(docker, container_id: str) -> str:
    try:
        result = docker.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", container_id],
            timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
        )
    except Exception as exc:
        raise WriterStateUnknown(
            f"cannot inspect writer {container_id}: {exc}"
        ) from exc
    status = (getattr(result, "stdout", "") or "").strip()
    if not status:
        raise WriterStateUnknown(f"empty inspect for writer {container_id}")
    return status


# Job stage → index layer (single mapping for reap / recovery).
JOB_STAGE_LAYER: dict[str, str] = {
    "bsl_index": "code_index",
    "bsl_clean": "code_index",
    "graph": "graph",
    "graph_full": "graph",
}


def job_stage_layer(stage: str) -> str | None:
    return JOB_STAGE_LAYER.get(stage)


def storage_volumes_for(database: DatabaseConfig) -> frozenset[str]:
    """Physical index volumes owned by a database profile."""
    volumes: set[str] = set()
    layers = database.required_layers
    if "code_index" in layers and database.storage.code_index_volume:
        volumes.add(database.storage.code_index_volume)
    if "graph" in layers and database.storage.graph_volume:
        volumes.add(database.storage.graph_volume)
    return frozenset(volumes)


def writer_resource_keys(database: DatabaseConfig) -> frozenset[str]:
    """Volumes and writer containers that must not host a second contour writer."""
    keys: set[str] = set(storage_volumes_for(database))
    layers = database.required_layers
    if "code_index" in layers and database.services.bsl_container:
        keys.add(f"bsl:{database.services.bsl_container}")
    if "graph" in layers and database.services.graph_mcp:
        keys.add(f"graph:{database.services.graph_mcp}")
    return frozenset(keys)


def databases_share_storage(left: DatabaseConfig, right: DatabaseConfig) -> bool:
    return bool(writer_resource_keys(left) & writer_resource_keys(right))


def storage_identity_changed(
    conn: sqlite3.Connection,
    database: str,
    layer: str,
    *,
    current_storage_id: str | None,
    current_indexer_version: str | None,
) -> bool:
    """True when recorded layer identity no longer matches live storage/image."""
    row = conn.execute(
        """
        SELECT storage_id, indexer_version, status, applied_revision
        FROM layer_state
        WHERE database = ? AND layer = ?
        """,
        (database, layer),
    ).fetchone()
    if row is None:
        return True
    if str(row["status"] or "") != "ready":
        return True
    if current_storage_id is not None and str(row["storage_id"] or "") != current_storage_id:
        return True
    if (
        current_indexer_version is not None
        and str(row["indexer_version"] or "") != current_indexer_version
    ):
        return True
    return False


def writer_blocks_database(
    conn: sqlite3.Connection,
    database: DatabaseConfig,
    peers: Sequence[DatabaseConfig],
    docker,
    *,
    cfg=None,
) -> str | None:
    """Reason to skip a new writer, or None when the index is free to write."""
    own = reap_database_jobs(conn, database.name, docker, cfg=cfg)
    if own == "busy":
        return f"{database.name}: previous indexer still running"
    if own == "unknown":
        return f"{database.name}: previous writer state unknown"
    for peer in peers:
        if peer.name == database.name:
            continue
        if not databases_share_storage(database, peer):
            continue
        peer_state = reap_database_jobs(conn, peer.name, docker, cfg=cfg)
        if peer_state == "busy":
            return (
                f"{database.name}: shared storage busy "
                f"(writer in {peer.name})"
            )
        if peer_state == "unknown":
            return (
                f"{database.name}: shared storage writer unknown "
                f"({peer.name})"
            )
    return None


def _reap_unfinished_rows(
    conn: sqlite3.Connection,
    docker,
    *,
    database: str | None,
    raise_unknown: bool,
    cfg=None,
) -> str:
    """Reap unfinished jobs. Return idle|busy. Unknown → raise or return via caller."""
    if database is None:
        rows = conn.execute(
            """
            SELECT id, database, stage, container_id, exec_id, status FROM jobs
            WHERE status NOT IN ('ok', 'failed', 'removed')
            """
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, database, stage, container_id, exec_id, status FROM jobs
            WHERE database = ?
              AND status NOT IN ('ok', 'failed', 'removed')
            """,
            (database,),
        ).fetchall()
    busy = False
    for row in rows:
        job_db = str(row["database"] or "ubd")
        cid = row["container_id"] or ""
        exec_id = row["exec_id"] or ""
        if not exec_id and str(row["stage"] or "") == "bsl_index":
            # Daemon-only writer: the wait is a Contour-side poll, not a process
            # in the permanent BSL container. A row still open here means the
            # orchestrator died mid-wait (we hold the global lock, so nobody
            # else is waiting). Never treat the always-running daemon container
            # as a busy writer.
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                UPDATE jobs SET status = 'failed', finished_at = ?, exit_code = NULL
                WHERE id = ?
                """,
                (now, row["id"]),
            )
            conn.commit()
            continue
        if exec_id:
            if not cid:
                exc = WriterStateUnknown(
                    f"job {row['id']} has exec_id but no container"
                )
                if raise_unknown:
                    raise exc
                raise exc
            try:
                running = dockerutil.list_exec_ids(cid, runner=docker)
            except Exception as exc:
                err = WriterStateUnknown(
                    f"cannot list exec ids for {cid}: {exc}"
                )
                if raise_unknown:
                    raise err from exc
                raise err from exc
            if exec_id in running:
                busy = True
                continue
            # Never started (crash between INSERT and start_exec) — cancel.
            if (row["status"] or "") == "created":
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, finished_at = ?, exit_code = ?
                    WHERE id = ?
                    """,
                    ("failed", now, -1, row["id"]),
                )
                conn.commit()
                continue
            try:
                exit_code = int(dockerutil.wait_exec(cid, exec_id, runner=docker))
            except WriterStillAlive:
                busy = True
                continue
            except dockerutil.ExecRecordGone:
                # Daemon collected the finished exec record; the exit code is
                # unrecoverable. Resolve as failed (never success) and let the
                # next run resume/rebuild — do not stay "unknown" forever.
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', finished_at = ?, exit_code = NULL
                    WHERE id = ?
                    """,
                    (now, row["id"]),
                )
                set_meta(
                    conn,
                    "last_exec_record_gone",
                    f"{now} job={row['id']} database={job_db} exec={exec_id}",
                )
                conn.commit()
                continue
            except Exception as exc:
                err = WriterStateUnknown(
                    f"wait_exec failed for {exec_id}: {exc}"
                )
                if raise_unknown:
                    raise err from exc
                raise err from exc
            now = datetime.now(timezone.utc).isoformat()
            job_status = "ok" if exit_code == 0 else "failed"
            conn.execute(
                """
                UPDATE jobs
                SET exit_code = ?, status = ?, finished_at = ?
                WHERE id = ?
                """,
                (exit_code, job_status, now, row["id"]),
            )
            if exit_code == 0 and str(row["stage"] or "") == "graph_full":
                set_graph_full_needed(conn, job_db, False)
            elif exit_code == 3 and job_stage_layer(str(row["stage"] or "")) == "graph":
                set_graph_full_needed(conn, job_db, True)
            conn.commit()
            continue
        if not cid:
            err = WriterStateUnknown(f"job {row['id']} has no container_id")
            if raise_unknown:
                raise err
            raise err
        try:
            status = _container_status(docker, cid)
        except WriterStateUnknown:
            if raise_unknown:
                raise
            raise
        # created = never started → cancel; do not treat as busy forever.
        if status == "created":
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, finished_at = ?, exit_code = ?
                WHERE id = ?
                """,
                ("failed", now, -1, row["id"]),
            )
            conn.commit()
            continue
        if status in {"running", "paused"}:
            busy = True
            continue
        try:
            result = docker.run(
                ["docker", "wait", cid],
                timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
            )
            exit_code = _parse_wait_exit(getattr(result, "stdout", "") or "")
        except Exception as exc:
            err = WriterStateUnknown(f"wait failed for writer {cid}: {exc}")
            if raise_unknown:
                raise err from exc
            raise err from exc
        if exit_code is None:
            err = WriterStateUnknown(f"empty wait output for writer {cid}")
            if raise_unknown:
                raise err
            raise err
        log_path = None
        try:
            log_path = copy_job_logs(docker, cid, cfg=cfg)
        except Exception:
            log_path = None
        now = datetime.now(timezone.utc).isoformat()
        job_status = "ok" if exit_code == 0 else "failed"
        conn.execute(
            """
            UPDATE jobs
            SET exit_code = ?, status = ?, finished_at = ?, log_path = ?
            WHERE id = ?
            """,
            (exit_code, job_status, now, log_path, row["id"]),
        )
        if exit_code == 0 and str(row["stage"] or "") == "graph_full":
            set_graph_full_needed(conn, job_db, False)
        elif exit_code == 3 and job_stage_layer(str(row["stage"] or "")) == "graph":
            set_graph_full_needed(conn, job_db, True)
        conn.commit()
    return "busy" if busy else "idle"


def reap_database_jobs(
    conn: sqlite3.Connection, database: str, docker, *, cfg=None
) -> str:
    """Reap unfinished jobs for one database. Return idle|busy|unknown."""
    try:
        return _reap_unfinished_rows(
            conn, docker, database=database, raise_unknown=False, cfg=cfg
        )
    except WriterStateUnknown:
        return "unknown"


ORPHANED_RUN_MESSAGE = "aborted: orphaned run reconciled after crash/reboot"
ORPHANED_STATE_DETAIL = (
    "indexing aborted (orphaned run reconciled after crash/reboot); rebuild needed"
)


def reconcile_orphaned_runs(
    conn: sqlite3.Connection, database: str, *, now: str | None = None
) -> list[int]:
    """Close runs left open by a crash/reboot and unstick ``building`` state.

    Call only after ``reap_database_jobs`` returned ``"idle"`` (no busy or
    unknown writer) while holding the global lock. ``published_revision`` and
    each layer's ``applied_revision`` are preserved. Returns closed run ids.
    """
    stamp = now or _utc_now()
    rows = conn.execute(
        "SELECT id FROM runs WHERE database = ? AND finished_at IS NULL",
        (database,),
    ).fetchall()
    closed = [int(row["id"]) for row in rows]
    try:
        for run_id in closed:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, result = 'failed', message = ?
                WHERE id = ? AND finished_at IS NULL
                """,
                (stamp, ORPHANED_RUN_MESSAGE, run_id),
            )
        conn.execute(
            """
            UPDATE layer_state
            SET status = 'failed', updated_at = ?
            WHERE database = ? AND status = 'building'
            """,
            (stamp, database),
        )
        conn.execute(
            """
            UPDATE database_state
            SET lifecycle_status = 'failed', detail = ?, updated_at = ?
            WHERE database = ? AND lifecycle_status = 'indexing'
            """,
            (ORPHANED_STATE_DETAIL, stamp, database),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return closed


def reap_jobs(conn: sqlite3.Connection, docker, *, cfg=None) -> str:
    """Legacy UBD-only reap. Return idle|busy; raise WriterStateUnknown if unknown.

    Filters to ``database='ubd'`` so KB/OPL jobs in a shared SQLite do not block
    or mutate the legacy UBD path after a v2 pass.
    """
    return _reap_unfinished_rows(
        conn, docker, database="ubd", raise_unknown=True, cfg=cfg
    )


_PERMANENT_NAMES = frozenset(
    {"bsl-indexer", "mcp-metadata-graph", "open-webui", "omniroute"}
)


def protected_container_names(cfg) -> frozenset[str]:
    """Containers `cleanup` must never remove: stand services from config + chat.

    v2 exec jobs record the profile's permanent BSL container as
    container_id, so every configured bsl_container / graph_mcp /
    neo4j_container must be protected regardless of its name.
    """
    names = set(_PERMANENT_NAMES)
    databases = getattr(cfg, "databases", None) or {}
    for database in databases.values():
        services = getattr(database, "services", None)
        if services is None:
            continue
        for attr in ("bsl_container", "graph_mcp", "neo4j_container"):
            value = getattr(services, attr, None)
            if value:
                names.add(str(value))
    return frozenset(names)


def cleanup_jobs(
    conn: sqlite3.Connection,
    docker,
    *,
    dry_run: bool,
    protected: frozenset[str] | None = None,
) -> list[str]:
    protected_names = protected if protected is not None else _PERMANENT_NAMES
    rows = conn.execute(
        """
        SELECT id, container_id, status FROM jobs
        WHERE container_id IS NOT NULL AND container_id != ''
          AND status IN ('ok', 'failed')
        """
    ).fetchall()
    candidates: list[tuple[int, str]] = []
    for row in rows:
        cid = str(row["container_id"])
        name = cid
        try:
            named = docker.run(
                ["docker", "inspect", "-f", "{{.Name}} {{.State.Status}}", cid],
                timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
            )
            text = (named.stdout or "").strip()
        except Exception:
            continue
        parts = text.split()
        status = parts[-1] if parts else ""
        name = parts[0].lstrip("/") if parts else cid
        if name in protected_names:
            continue
        if status == "running":
            continue
        if status not in {"exited", "dead", "created"}:
            continue
        candidates.append((int(row["id"]), cid))
    ids = [cid for _, cid in candidates]
    if dry_run:
        return ids
    removed: list[str] = []
    for job_id, cid in candidates:
        status = _container_status(docker, cid)
        if status == "running":
            continue
        docker.run(["docker", "rm", cid])
        conn.execute(
            "UPDATE jobs SET status = 'removed' WHERE id = ?",
            (job_id,),
        )
        removed.append(cid)
    conn.commit()
    return removed


def _persist_alert_delivery_note(cfg, conn: sqlite3.Connection) -> None:
    """Persist alert delivery failures so `contour status` can show them."""
    notes = getattr(cfg, "_alert_delivery_errors", None)
    if not notes:
        return
    try:
        now = datetime.now(timezone.utc).isoformat()
        set_meta(conn, "alert_delivery_last_error", f"{now} " + "; ".join(notes[-3:]))
    except Exception as exc:
        print(f"[contour] could not persist alert delivery note: {exc}", file=sys.stderr)


def reopen_reads(
    cfg,
    *,
    paths: RuntimePaths | None = None,
    db_path: str | None = None,
    lock_path: str | None = None,
    lock_backend=None,
    docker=None,
    watch_reload=None,
    alert_send=None,
    git=None,
    probes=None,
    database: str | None = None,
    force: bool = False,
) -> str:
    """Operator reopen for schema_version 2 database profiles."""
    del git, probes  # legacy injection points; v2 uses DatabaseReadController
    if int(getattr(cfg, "schema_version", 1) or 1) < 2:
        raise ValueError("only schema_version 2 is supported")
    runtime = resolve_runtime_paths(
        cfg, paths=paths, db_path=db_path, lock_path=lock_path
    )
    docker = docker if docker is not None else _Engine()
    reload_fn = watch_reload if watch_reload is not None else (lambda: None)
    send = alert_send if alert_send is not None else alert_mod.send
    if database is None:
        database = _sole_enabled_database_name(cfg)
    if database is None:
        raise ValueError(
            "database is required when multiple databases are enabled"
        )
    return _reopen_reads_v2_database(
        cfg,
        database=database,
        runtime=runtime,
        lock_backend=lock_backend,
        docker=docker,
        watch_reload=reload_fn,
        send=send,
        force=force,
    )


def _reopen_reads_v2_database(
    cfg,
    *,
    database: str,
    runtime: RuntimePaths,
    lock_backend,
    docker,
    watch_reload,
    send,
    force: bool = False,
) -> str:
    """Reopen one v2 database using its own services/layers (not primary UBD)."""
    from contour.index_graph import is_graph_full_needed
    from contour.reads import DatabaseReadController

    try:
        selected = select_databases(cfg, database)
    except ValueError as exc:
        _safe_send(send, cfg, str(exc))
        return "failed"
    db = selected[0]
    held = acquire(runtime.lock_path, backend=lock_backend)
    if held is None:
        return "deferred"
    conn = init_db(runtime.db_path)
    try:
        with held:
            writer = reap_database_jobs(conn, db.name, docker, cfg=cfg)
            if writer == "busy":
                _safe_send(send, cfg, f"reopen refused: {db.name} indexer still running")
                return "failed"
            if not force:
                if writer == "unknown":
                    _safe_send(
                        send, cfg, f"reopen refused: {db.name} writer state unknown"
                    )
                    return "failed"
                all_profiles = list((cfg.databases or {}).values())
                block = writer_blocks_database(
                    conn, db, all_profiles, docker, cfg=cfg
                )
                if block is not None:
                    _safe_send(send, cfg, f"reopen refused: {block}")
                    return "failed"
            ctrl = DatabaseReadController(
                db, conn, docker, watch_reload=watch_reload
            )
            published = ""
            try:
                published = str(
                    StateStore(conn).get_database(db.name)["published_revision"] or ""
                )
            except Exception:
                published = ""
            opened = 0
            for layer in db.required_layers:
                if not force:
                    if layer == "graph" and is_graph_full_needed(conn, db.name):
                        _safe_send(
                            send,
                            cfg,
                            f"reopen skip: {db.name} graph FULL still needed",
                        )
                        continue
                    row = conn.execute(
                        """
                        SELECT status, applied_revision FROM layer_state
                        WHERE database = ? AND layer = ?
                        """,
                        (db.name, layer),
                    ).fetchone()
                    if row is None or str(row["status"] or "") != "ready":
                        _safe_send(
                            send,
                            cfg,
                            f"reopen skip: {db.name} layer {layer} not ready",
                        )
                        continue
                    applied = str(row["applied_revision"] or "")
                    if published and applied and applied != published:
                        _safe_send(
                            send,
                            cfg,
                            f"reopen skip: {db.name} layer {layer} "
                            f"applied {applied[:12]} != published {published[:12]}",
                        )
                        continue
                try:
                    ctrl.open_layer(layer)
                    opened += 1
                except Exception as exc:
                    _safe_send(
                        send, cfg, f"reopen failed for {db.name}/{layer}: {exc}"
                    )
                    return "failed"
            if opened == 0:
                _safe_send(send, cfg, f"reopen refused: {db.name} no layer opened")
                return "failed"
            return "success"
    finally:
        conn.close()


def reconcile(
    cfg,
    *,
    timer: bool,
    measure: bool,
    now: datetime | None = None,
    paths: RuntimePaths | None = None,
    db_path: str | None = None,
    lock_path: str | None = None,
    lock_backend=None,
    docker=None,
    git=None,
    alert_send=None,
    watch_reload=None,
    probes=None,
    database: str | None = None,
    database_runner: DatabaseRunner | None = None,
    force_window: bool = False,
) -> str:
    if timer:
        measure = False
    runtime = resolve_runtime_paths(
        cfg, paths=paths, db_path=db_path, lock_path=lock_path
    )
    git = git if git is not None else _GitutilOps()
    docker = docker if docker is not None else _Engine()
    send = alert_send if alert_send is not None else alert_mod.send
    reload_fn = watch_reload if watch_reload is not None else (lambda: None)
    frozen = now
    clock = (lambda: frozen) if frozen is not None else (lambda: datetime.now(timezone.utc))

    held = acquire(runtime.lock_path, backend=lock_backend)
    if held is None:
        return "deferred"

    # Always enter the lock context so init_db failures still release it.
    with held:
        try:
            conn = init_db(runtime.db_path)
        except Exception:
            raise
        try:
            if int(getattr(cfg, "schema_version", 1) or 1) < 2:
                raise ValueError("only schema_version 2 is supported")
            return _reconcile_v2_locked(
                cfg,
                conn,
                timer=timer,
                measure=measure,
                clock=clock,
                docker=docker,
                git=git,
                send=send,
                reload_fn=reload_fn,
                probes=probes,
                database=database,
                database_runner=database_runner,
                force_window=force_window,
            )
        finally:
            conn.close()


def _reconcile_v2_locked(
    cfg,
    conn: sqlite3.Connection,
    *,
    timer: bool,
    measure: bool,
    clock,
    docker,
    git,
    send,
    reload_fn,
    probes,
    database: str | None,
    database_runner: DatabaseRunner | None,
    force_window: bool = False,
) -> str:
    del git, probes  # optional hooks for specialized runners
    state = StateStore(conn)
    try:
        selected = select_databases(cfg, database)
    except ValueError as exc:
        _safe_send(send, cfg, str(exc))
        return "failed"

    try:
        dockerutil.ping(
            runner=docker,
            timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
        )
    except Exception as exc:
        _safe_send(send, cfg, f"docker ping hung or failed: {exc}")
        return "failed"

    runner = database_runner or _default_v2_database_runner
    outcomes: list[tuple[str, str]] = []
    all_profiles = list((cfg.databases or {}).values())

    def _fresh_may_write() -> str:
        if force_window:
            return "ok"
        return may_write(
            now=clock(), cfg=cfg, is_timer=timer, measure=measure
        )

    # Reap unfinished jobs for every selected database before the write gate so
    # completed Docker work is recorded even outside the window.
    for db in selected:
        state.register_database(db.name, _source_kind(db))
        try:
            reaped = reap_database_jobs(conn, db.name, docker, cfg=cfg)
        except Exception as exc:
            _safe_send(send, cfg, f"{db.name}: reap failed: {exc}")
            continue
        # Only a fully idle database (no busy/unknown writer) can have orphans;
        # we hold the global flock, so no live run of ours is in flight.
        if reaped == "idle":
            try:
                reconcile_orphaned_runs(conn, db.name)
            except Exception as exc:
                _safe_send(send, cfg, f"{db.name}: orphan reconcile failed: {exc}")

    for db in selected:
        window = _fresh_may_write()
        if window != "ok":
            message = f"{db.name}: write window closed ({window})"
            try:
                run_id = state.start_run(db.name, "(pending)")
                state.finish_run(run_id, "deferred", message)
            except Exception:
                pass
            _safe_send(send, cfg, message)
            outcomes.append((db.name, "deferred"))
            continue
        block = writer_blocks_database(conn, db, all_profiles, docker, cfg=cfg)
        if block is not None:
            try:
                run_id = state.start_run(db.name, "(pending)")
                state.finish_run(run_id, "deferred", block)
            except Exception:
                pass
            _safe_send(send, cfg, block)
            outcomes.append((db.name, "deferred"))
            continue
        def _cap_now() -> float | None:
            return effective_observe_cap(cfg, clock(), force_window=force_window)

        observe_cap = _cap_now()
        if observe_cap is not None and observe_cap <= 0:
            message = (
                f"{db.name}: observe deadline "
                f"({cfg.schedule.observe_deadline}) passed; not starting writer"
            )
            try:
                run_id = state.start_run(db.name, "(pending)")
                state.finish_run(run_id, "deferred", message)
            except Exception:
                pass
            _safe_send(send, cfg, message)
            outcomes.append((db.name, "deferred"))
            continue
        try:
            db_docker = _docker_for_database(db, docker)
            # Always profile-scoped; never fall back to another database's reload.
            db_reload = _watch_reload_for_database(db, reload_fn)
            status = runner(
                db,
                cfg=cfg,
                conn=conn,
                state=state,
                docker=db_docker,
                send=send,
                observe_cap=observe_cap,
                observe_cap_fn=_cap_now,
                may_write=_fresh_may_write,
                timer=timer,
                measure=measure,
                clock=clock,
                watch_reload=db_reload,
            )
            status = _normalize_db_result(str(status))
        except WriterStillAlive as exc:
            message = str(exc) or "writer still alive"
            try:
                run_id = state.start_run(db.name, "(pending)")
                state.finish_run(run_id, "deferred", message)
            except Exception:
                pass
            _safe_send(send, cfg, f"{db.name}: {message}")
            status = "deferred"
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            try:
                run_id = state.start_run(db.name, "(pending)")
                state.finish_run(run_id, "failed", message)
            except Exception:
                pass
            _safe_send(send, cfg, f"{db.name}: {message}")
            status = "failed"
        outcomes.append((db.name, status))

    aggregate = aggregate_database_results(outcomes)
    if aggregate != "success":
        _safe_send(
            send,
            cfg,
            format_nightly_alert(conn, outcomes, cfg=cfg, docker=docker),
        )
    _persist_alert_delivery_note(cfg, conn)
    return aggregate


def _maybe_duration_warn(
    cfg,
    conn: sqlite3.Connection,
    started: float,
    send,
    *,
    warn_key: str = "duration_warned",
    database: str | None = None,
) -> None:
    warn = duration_warn_seconds(cfg)
    if warn is None:
        return
    if (time.monotonic() - started) < warn:
        return
    if get_meta(conn, warn_key) == "1":
        return
    name = f"{database}: " if database else ""
    send(
        cfg,
        f"{name}duration_warn_seconds exceeded ({warn}s); "
        "indexer continues, not killed",
    )
    set_meta(conn, warn_key, "1")

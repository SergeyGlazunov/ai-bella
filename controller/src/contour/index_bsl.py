"""BSL code-index layer: the ``bsl-indexer`` daemon is the sole ``index.db`` writer.

Contour no longer runs ``docker exec bsl-indexer index|clean``: a second writer
raced the daemon watcher (TOCTOU between the ``ready`` poll and the watcher
waking after ``debounce_ms``) and produced ``database is locked``. The daemon
indexes changes and removes vanished files natively; Contour only *waits* for it
(``daemon status --json`` + ``stats``) and records the wait as a ``bsl_index``
job so failures keep a diagnostic log.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from contour import dockerutil
from contour.bsl_ctl import CODE_INDEX_HOME, bsl_path_state, bsl_stats, bsl_status
from contour.db import get_meta, set_meta
from contour.dockerutil import DockerRunner, SubprocessRunner
from contour.index_graph import _log_directory, _logs_dir_from_cfg
from contour.runtime_policy import DEFAULT_RUNTIME_POLICY, WriterStillAlive

SRC_PATH = "/repos/SRC"
DAEMON_LOG_PATH = f"{CODE_INDEX_HOME}/daemon.log"
DAEMON_LOG_TAIL_LINES = 200

# Must exceed debounce_ms (1500) + batch_ms (2000) of the daemon watcher so a
# freshly activated tree is picked up before the first "ready" can be trusted.
DEFAULT_SETTLE_SECONDS = 5.0
DEFAULT_IDLE_POLL_SECONDS = 5.0
DEFAULT_STABLE_READY_POLLS = 2


def _runner(runner: DockerRunner | None) -> DockerRunner:
    return runner if runner is not None else SubprocessRunner()


def _database_for_run(cfg, conn: sqlite3.Connection, run_id: int) -> str:
    name = getattr(cfg, "name", None)
    if name:
        return str(name)
    row = conn.execute(
        "SELECT database FROM runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is not None:
        return str(row["database"] if hasattr(row, "keys") else row[0])
    return "ubd"


def _attempt_meta_key(database: str) -> str:
    return f"bsl_attempt:{database}"


def _max_job_id(conn: sqlite3.Connection, database: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM jobs WHERE database = ?",
        (database,),
    ).fetchone()
    if row is None:
        return 0
    value = row["m"] if hasattr(row, "keys") else row[0]
    return int(value or 0)


def _record_bsl_attempt(
    conn: sqlite3.Connection,
    database: str,
    revision: str,
    storage_id: str,
    indexer_version: str,
) -> None:
    """Persist the in-flight BSL attempt (not applied_revision) as one meta blob.

    A new revision/storage/image starts a new attempt and sets job_floor to the
    current max job id so earlier successes cannot satisfy stage checks.
    Retrying the same attempt keeps the same floor so a completed background
    index from this attempt remains usable.
    """
    prev = _read_bsl_attempt(conn, database)
    if (
        prev is not None
        and prev[0] == revision
        and prev[1] == storage_id
        and prev[2] == indexer_version
    ):
        job_floor = prev[3]
    else:
        job_floor = _max_job_id(conn, database)
    payload = {
        "revision": revision,
        "storage": storage_id,
        "image": indexer_version,
        "job_floor": job_floor,
    }
    set_meta(conn, _attempt_meta_key(database), json.dumps(payload, sort_keys=True))


def _read_bsl_attempt(
    conn: sqlite3.Connection, database: str
) -> tuple[str, str, str, int] | None:
    raw = get_meta(conn, _attempt_meta_key(database))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    revision = str(data.get("revision") or "")
    storage = str(data.get("storage") or "")
    image = str(data.get("image") or "")
    try:
        job_floor = int(data.get("job_floor", -1))
    except (TypeError, ValueError):
        return None
    if not revision or not storage or not image or job_floor < 0:
        return None
    return revision, storage, image, job_floor


def _capture_live_identity(
    cfg, docker: DockerRunner
) -> tuple[str, str]:
    storage = dockerutil.volume_identity(
        cfg.storage.code_index_volume, runner=docker
    )
    image = dockerutil.image_id(cfg.services.bsl_container, runner=docker)
    if not storage or not image:
        raise RuntimeError("cannot record BSL attempt identity from live storage")
    return storage, image


def _insert_bsl_job(
    conn: sqlite3.Connection,
    run_id: int,
    container_id: str,
    *,
    database: str,
) -> int:
    """``bsl_index`` job row: the daemon is the writer, there is no exec to track."""
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """
        INSERT INTO jobs (
          database, run_id, stage, status, container_id, exec_id, started_at
        ) VALUES (?, ?, 'bsl_index', 'running', ?, NULL, ?)
        """,
        (database, run_id, container_id, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def _finish_bsl_job(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    ok: bool,
    log_path: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        UPDATE jobs
        SET exit_code = ?, status = ?, finished_at = ?, log_path = ?
        WHERE id = ?
        """,
        (0 if ok else 1, "ok" if ok else "failed", now, log_path, job_id),
    )
    conn.commit()


def _daemon_log_tail(container: str, docker: DockerRunner) -> str:
    try:
        result = docker.run(
            [
                "docker",
                "exec",
                container,
                "tail",
                "-n",
                str(DAEMON_LOG_TAIL_LINES),
                DAEMON_LOG_PATH,
            ],
            timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
        )
    except Exception as exc:
        return f"(daemon.log unavailable: {exc})"
    return (result.stdout or "") + (result.stderr or "")


def _write_diagnostics(
    cfg,
    docker: DockerRunner,
    container: str,
    *,
    job_id: int,
    reason: str,
    last_state: tuple[str, str | None],
    stats: dict | None,
    ok: bool = False,
    include_daemon_log: bool | None = None,
) -> str | None:
    """Daemon status JSON + stats (+ daemon.log tail on failure) on host logs path."""
    if include_daemon_log is None:
        include_daemon_log = not ok
    headline = f"bsl_index ok: {reason}" if ok else f"bsl_index failed: {reason}"
    parts = [
        headline,
        f"last path state: {last_state[0]} ({last_state[1]})",
    ]
    if not ok:
        try:
            status: object = bsl_status(container, runner=docker)
        except Exception as exc:
            status = f"(daemon status unavailable: {exc})"
        parts.extend(
            [
                "--- daemon status --json ---",
                json.dumps(status, ensure_ascii=False, indent=2, sort_keys=True)
                if isinstance(status, dict)
                else str(status),
            ]
        )
    parts.extend(
        [
            "--- stats --json ---",
            json.dumps(stats, ensure_ascii=False, sort_keys=True)
            if stats is not None
            else "(not collected)",
        ]
    )
    if include_daemon_log:
        parts.extend(
            [
                f"--- tail -n {DAEMON_LOG_TAIL_LINES} {DAEMON_LOG_PATH} ---",
                _daemon_log_tail(container, docker),
            ]
        )
    parts.append("")
    body = "\n".join(parts)
    try:
        directory = _log_directory(_logs_dir_from_cfg(cfg))
        path = directory / f"contour-bsl-index-{job_id}.log"
        path.write_text(body, encoding="utf-8")
        return str(path)
    except OSError:
        return None


def _run_revision(conn: sqlite3.Connection, run_id: int) -> str | None:
    row = conn.execute(
        "SELECT target_revision FROM runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    value = row["target_revision"] if hasattr(row, "keys") else row[0]
    if value in (None, ""):
        return None
    return str(value)


def _stage_succeeded_for_attempt(
    conn: sqlite3.Connection,
    database: str,
    stage: str,
    revision: str,
    job_floor: int,
) -> bool:
    """True when the latest job for this stage within the attempt finished ok.

    Jobs at or below ``job_floor`` belong to earlier attempts (other volumes /
    revisions) and must not satisfy resume.
    """
    row = conn.execute(
        """
        SELECT j.status, j.exit_code
        FROM jobs j
        JOIN runs r ON r.id = j.run_id
        WHERE j.database = ?
          AND j.stage = ?
          AND r.target_revision = ?
          AND j.id > ?
        ORDER BY j.id DESC
        LIMIT 1
        """,
        (database, stage, revision, job_floor),
    ).fetchone()
    if row is None:
        return False
    status = str(row["status"] if hasattr(row, "keys") else row[0] or "")
    exit_code = row["exit_code"] if hasattr(row, "keys") else row[1]
    try:
        code = int(exit_code) if exit_code is not None else 1
    except (TypeError, ValueError):
        return False
    return status == "ok" and code == 0


def should_resume_bsl_stages(
    cfg,
    conn: sqlite3.Connection,
    *,
    revision: str,
    runner: DockerRunner | None = None,
) -> bool:
    """Resume unfinished stages using the recorded current attempt, not applied_revision.

    An attempt records target revision + live storage/image *before* the writer
    starts. Resume requires that record to match this revision and live identity.
    Empty identity never counts as a match. applied_revision is unused here.
    """
    database = str(getattr(cfg, "name", None) or "ubd")
    row = conn.execute(
        """
        SELECT status FROM layer_state
        WHERE database = ? AND layer = 'code_index'
        """,
        (database,),
    ).fetchone()
    if row is None:
        return False
    status = str(row["status"] or "")
    if status not in {"building", "failed"}:
        return False
    attempt = _read_bsl_attempt(conn, database)
    if attempt is None:
        return False
    attempt_rev, attempt_storage, attempt_image, _job_floor = attempt
    if attempt_rev != revision:
        return False
    docker = _runner(runner)
    try:
        live_storage, live_image = _capture_live_identity(cfg, docker)
    except Exception:
        return False
    if live_storage != attempt_storage or live_image != attempt_image:
        return False
    return True


def _files_in_stats(stats: dict) -> int:
    """File count from ``stats --json`` (``total_files``; ``files`` also accepted)."""
    for key in ("total_files", "files"):
        value = stats.get(key)
        if isinstance(value, bool):
            continue
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _call_observe(on_observe) -> None:
    if on_observe is None:
        return
    try:
        on_observe()
    except Exception:
        pass


def index_bsl(
    cfg,
    conn: sqlite3.Connection,
    run_id: int,
    *,
    runner: DockerRunner | None = None,
    may_write=None,
    resume: bool | None = None,
    observe_cap: float | None = None,
    on_observe=None,
    idle_poll_seconds: float = DEFAULT_IDLE_POLL_SECONDS,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    stable_ready_polls: int = DEFAULT_STABLE_READY_POLLS,
    mount_check: Callable[[], object] | None = None,
) -> None:
    """Wait for the BSL daemon (sole writer) to finish indexing ``/repos/SRC``.

    Records a ``bsl_index`` job (running → ok/failed) and always writes
    ``log_path`` under ``runtime.logs_path``. Failures include daemon status
    JSON and a ``daemon.log`` tail; successes keep last path state + stats.
    Fails fast on daemon ``error`` / unwatched path / empty stats. On
    ``observe_cap`` exhaustion raises ``WriterStillAlive`` with diagnostics.
    """
    del may_write  # window gates *starting* work; the daemon is already running
    docker = _runner(runner)
    database = _database_for_run(cfg, conn, run_id)
    revision = _run_revision(conn, run_id)
    container = cfg.services.bsl_container
    if resume is None:
        resume = bool(
            revision
            and should_resume_bsl_stages(
                cfg, conn, revision=revision, runner=docker
            )
        )
    attempt = _read_bsl_attempt(conn, database) if resume else None
    job_floor = attempt[3] if attempt is not None else -1
    if (
        resume
        and revision is not None
        and attempt is not None
        and _stage_succeeded_for_attempt(
            conn, database, "bsl_index", revision, job_floor
        )
    ):
        return

    if mount_check is not None:
        # Watcher must see the current tree, otherwise "ready" is meaningless.
        mount_check()
    # Record attempt identity before waiting when the revision is known (v2).
    if revision is not None:
        live_storage, live_image = _capture_live_identity(cfg, docker)
        _record_bsl_attempt(conn, database, revision, live_storage, live_image)

    job_id = _insert_bsl_job(conn, run_id, container, database=database)
    budget = (
        float(observe_cap)
        if observe_cap is not None
        else float(DEFAULT_RUNTIME_POLICY.writer_max_observe_seconds)
    )
    last_state: tuple[str, str | None] = ("unknown", None)
    stats: dict | None = None

    def fail(exc: BaseException, reason: str) -> None:
        log_path = _write_diagnostics(
            cfg,
            docker,
            container,
            job_id=job_id,
            reason=reason,
            last_state=last_state,
            stats=stats,
        )
        _finish_bsl_job(conn, job_id, ok=False, log_path=log_path)
        exc._bsl_job_closed = True  # type: ignore[attr-defined]
        raise exc

    try:
        started = time.monotonic()
        if settle_seconds > 0:
            time.sleep(float(settle_seconds))
        required = max(1, int(stable_ready_polls))
        stable = 0
        while True:
            _call_observe(on_observe)
            last_state = bsl_path_state(container, SRC_PATH, runner=docker)
            state, detail = last_state
            if state == "unwatched":
                fail(
                    RuntimeError("bsl daemon is not watching /repos/SRC"),
                    f"unwatched: {detail}",
                )
            if state == "error":
                fail(
                    RuntimeError(
                        f"bsl daemon reported error for /repos/SRC: {detail}"
                    ),
                    f"daemon error: {detail}",
                )
            if state == "ready":
                stable += 1
                if stable >= required:
                    break
            else:
                # busy / unreachable: the daemon is still (re)indexing a batch.
                stable = 0
            if time.monotonic() - started >= budget:
                fail(
                    WriterStillAlive(
                        f"bsl daemon on {container} not ready after "
                        f"{budget:.0f}s (last state: {state})"
                    ),
                    f"observation budget exceeded ({budget:.0f}s), "
                    f"last state {state}",
                )
            time.sleep(max(0.0, float(idle_poll_seconds)))

        stats = bsl_stats(container, SRC_PATH, runner=docker)
        if _files_in_stats(stats) <= 0:
            fail(
                RuntimeError("bsl index empty after daemon sync"),
                "stats reported no files",
            )
    except Exception as exc:
        if getattr(exc, "_bsl_job_closed", False):
            raise
        # Unexpected docker/JSON failures still close the job with diagnostics.
        log_path = _write_diagnostics(
            cfg,
            docker,
            container,
            job_id=job_id,
            reason=f"{type(exc).__name__}: {exc}",
            last_state=last_state,
            stats=stats,
        )
        _finish_bsl_job(conn, job_id, ok=False, log_path=log_path)
        raise

    log_path = _write_diagnostics(
        cfg,
        docker,
        container,
        job_id=job_id,
        reason="daemon ready with non-empty stats",
        last_state=last_state,
        stats=stats,
        ok=True,
    )
    _finish_bsl_job(conn, job_id, ok=True, log_path=log_path)

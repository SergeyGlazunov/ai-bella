"""BSL layer: the daemon is the sole index.db writer (Release 1, stage 4)."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
import yaml

from contour.config import Config, load_config
from contour.db import init_db
from contour.index_bsl import index_bsl
from contour.runtime_policy import WriterStillAlive

EXAMPLE = Path(__file__).resolve().parents[2] / "contour.example.yaml"


def _status(*states: str, path: str = "/repos/SRC") -> list[str]:
    return [
        json.dumps(
            {"status": "running", "paths": [{"path": path, "status": state}]}
        )
        for state in states
    ]


@dataclass
class DaemonDocker:
    """Scripted daemon: ``daemon status --json`` replays ``statuses`` (last repeats)."""

    statuses: list[str]
    stats: str = '{"total_files": 7920}'
    daemon_log: str = "daemon log line\n"
    calls: list[list[str]] = field(default_factory=list)
    _i: int = 0

    def run(self, cmd: list[str], *, timeout: float | None = None, env=None):
        del timeout, env
        self.calls.append(list(cmd))
        joined = " ".join(cmd)
        if cmd[:2] == ["docker", "exec"]:
            if "bsl-indexer index" in joined or "bsl-indexer clean" in joined:
                raise AssertionError(f"daemon must be the sole writer: {cmd}")
            if "daemon status" in joined:
                payload = self.statuses[min(self._i, len(self.statuses) - 1)]
                self._i += 1
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            if "stats --path" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=self.stats, stderr="")
            if "tail" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=self.daemon_log, stderr=""
                )
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"{cmd[-1]}|created-test\n", stderr=""
            )
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="sha256:test-image\n", stderr=""
            )
        raise AssertionError(f"unexpected docker command: {cmd}")

    def exec_calls(self, needle: str) -> list[list[str]]:
        return [c for c in self.calls if needle in " ".join(c)]


def _make_config(tmp_path: Path) -> Config:
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["runtime"]["logs_path"] = str(tmp_path / "logs")
    cfg_path = tmp_path / "contour.yaml"
    cfg_path.write_text(yaml.dump(raw, sort_keys=False), encoding="utf-8")
    return load_config(str(cfg_path))


def _init_run(tmp_path: Path) -> tuple[sqlite3.Connection, int]:
    conn = init_db(str(tmp_path / "contour.db"))
    cur = conn.execute(
        "INSERT INTO runs (target_commit, started_at) VALUES (?, ?)",
        ("deadbeef", "2026-09-20T00:00:00Z"),
    )
    conn.commit()
    return conn, int(cur.lastrowid)


def _fast(**extra):
    return dict(settle_seconds=0.0, idle_poll_seconds=0.0, **extra)


def _job(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()


def test_index_bsl_waits_for_daemon_without_exec_index(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(
        statuses=_status("reindexing_batch", "ready", "ready"),
        stats='{"files": 7920}',
    )
    try:
        index_bsl(cfg, conn, run_id, runner=docker, **_fast())
        assert not docker.exec_calls("bsl-indexer index")
        assert not docker.exec_calls("bsl-indexer clean")
        assert not any(c and c[0] == "create_exec" for c in docker.calls)
        assert len(docker.exec_calls("daemon status --json")) == 3
        stats_calls = docker.exec_calls("stats --path /repos/SRC --json")
        assert len(stats_calls) == 1
        jobs = conn.execute("SELECT * FROM jobs").fetchall()
        assert len(jobs) == 1
        job = jobs[0]
        assert job["stage"] == "bsl_index"
        assert job["status"] == "ok"
        assert job["exit_code"] == 0
        assert job["exec_id"] is None
        assert job["container_id"] == cfg.services.bsl_container
        assert job["finished_at"]
        assert job["log_path"]
        log = Path(job["log_path"])
        assert log.is_file()
        text = log.read_text(encoding="utf-8")
        assert "bsl_index ok" in text
        assert "total_files" in text or "7920" in text or "files" in text
    finally:
        conn.close()


def test_index_bsl_accepts_real_stats_total_files_key(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(statuses=_status("ready"), stats='{"total_files": 12}')
    try:
        index_bsl(cfg, conn, run_id, runner=docker, **_fast())
        assert _job(conn)["status"] == "ok"
    finally:
        conn.close()


def test_index_bsl_resets_ready_counter_on_intermediate_busy(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(
        statuses=_status("ready", "reindexing_batch", "ready", "ready")
    )
    try:
        index_bsl(cfg, conn, run_id, runner=docker, **_fast())
        # Not finished after the first ready; only after two consecutive at the end.
        assert len(docker.exec_calls("daemon status --json")) == 4
        assert _job(conn)["status"] == "ok"
    finally:
        conn.close()


def test_index_bsl_fails_immediately_on_daemon_error(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    error_status = json.dumps(
        {
            "status": "running",
            "paths": [
                {"path": "/repos/SRC", "status": "error", "error": "database is locked"}
            ],
        }
    )
    docker = DaemonDocker(statuses=[error_status], daemon_log="boom in daemon\n")
    try:
        with pytest.raises(RuntimeError, match="reported error.*database is locked"):
            index_bsl(
                cfg, conn, run_id, runner=docker,
                observe_cap=3600.0, **_fast(),
            )
        # Fail fast: exactly one status poll, no stats call.
        assert len(docker.exec_calls("daemon status --json")) == 2  # poll + diagnostics
        assert not docker.exec_calls("stats --path")
        job = _job(conn)
        assert job["status"] == "failed"
        assert job["finished_at"]
        log = Path(job["log_path"])
        assert log.is_file()
        text = log.read_text(encoding="utf-8")
        assert "daemon status --json" in text
        assert "database is locked" in text
        assert "boom in daemon" in text
    finally:
        conn.close()


@pytest.mark.parametrize(
    "case",
    ["paths_empty", "other_path", "stats_zero", "stats_missing"],
)
def test_index_bsl_fails_when_path_unwatched_or_stats_empty(
    tmp_path: Path, case: str
):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    if case == "paths_empty":
        docker = DaemonDocker(statuses=['{"status":"running","paths":[]}'])
        match = "not watching"
    elif case == "other_path":
        docker = DaemonDocker(statuses=_status("ready", path="/repos/OTHER"))
        match = "not watching"
    elif case == "stats_zero":
        docker = DaemonDocker(statuses=_status("ready"), stats='{"files": 0}')
        match = "empty"
    else:
        docker = DaemonDocker(statuses=_status("ready"), stats='{"total_functions": 5}')
        match = "empty"
    try:
        with pytest.raises(RuntimeError, match=match):
            index_bsl(cfg, conn, run_id, runner=docker, **_fast())
        job = _job(conn)
        assert job["status"] == "failed"
        assert job["log_path"] and Path(job["log_path"]).is_file()
        # code_index must not be marked ready by the layer call on failure.
        assert (
            conn.execute(
                "SELECT status FROM layer_state WHERE layer = 'code_index'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()


def test_index_bsl_writer_still_alive_saves_diagnostics(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(
        statuses=_status("reindexing_batch"), daemon_log="still working\n"
    )
    try:
        with pytest.raises(WriterStillAlive):
            index_bsl(
                cfg, conn, run_id, runner=docker, observe_cap=0.05, **_fast()
            )
        job = _job(conn)
        assert job["status"] == "failed"
        assert job["finished_at"]
        text = Path(job["log_path"]).read_text(encoding="utf-8")
        assert "reindexing_batch" in text
        assert "still working" in text
        assert not docker.exec_calls("bsl-indexer index")
    finally:
        conn.close()


def test_index_bsl_unreachable_daemon_keeps_waiting_then_recovers(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(
        statuses=["not json at all", *_status("ready", "ready")],
    )
    try:
        index_bsl(cfg, conn, run_id, runner=docker, **_fast())
        assert _job(conn)["status"] == "ok"
    finally:
        conn.close()


def test_index_bsl_waits_settle_before_first_poll(tmp_path: Path, monkeypatch):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(statuses=_status("ready"))
    events: list[str] = []
    real_run = docker.run

    def run(cmd, **kwargs):
        if "daemon status" in " ".join(cmd):
            events.append("poll")
        return real_run(cmd, **kwargs)

    docker.run = run  # type: ignore[method-assign]
    monkeypatch.setattr(
        "contour.index_bsl.time.sleep", lambda s: events.append(f"sleep:{s}")
    )
    try:
        index_bsl(
            cfg, conn, run_id, runner=docker,
            settle_seconds=5.0, idle_poll_seconds=5.0,
        )
        assert events[0] == "sleep:5.0"
        assert events.index("poll") > 0
    finally:
        conn.close()


def test_index_bsl_mount_check_runs_before_wait(tmp_path: Path):
    cfg = _make_config(tmp_path)
    conn, run_id = _init_run(tmp_path)
    docker = DaemonDocker(statuses=_status("ready"))
    order: list[str] = []

    def mount_check() -> None:
        order.append("mount")
        assert not docker.exec_calls("daemon status")

    try:
        index_bsl(
            cfg, conn, run_id, runner=docker, mount_check=mount_check, **_fast()
        )
        assert order == ["mount"]
    finally:
        conn.close()


def test_open_bsl_job_after_crash_does_not_block_reap(tmp_path: Path):
    """An orphaned ``bsl_index`` row must not make the running daemon 'busy'."""
    from contour.reconcile import reap_database_jobs

    cfg = _make_config(tmp_path)
    ubd = cfg.databases["ubd"]
    conn, run_id = _init_run(tmp_path)
    try:
        conn.execute(
            """
            INSERT INTO jobs (database, run_id, stage, status, container_id, started_at)
            VALUES (?, ?, 'bsl_index', 'running', ?, '2026-11-26T01:00:00Z')
            """,
            (ubd.name, run_id, ubd.services.bsl_container),
        )
        conn.commit()

        class Running:
            def run(self, cmd, *, timeout=None):
                raise AssertionError(f"daemon container must not be inspected: {cmd}")

        assert reap_database_jobs(conn, ubd.name, Running()) == "idle"
        row = conn.execute("SELECT status, finished_at FROM jobs").fetchone()
        assert row["status"] == "failed"
        assert row["finished_at"]
    finally:
        conn.close()


def test_bsl_path_state_classification():
    from contour.bsl_ctl import bsl_path_state

    def state(payload: str):
        docker = DaemonDocker(statuses=[payload])
        return bsl_path_state("bsl", "/repos/SRC", runner=docker)

    assert state(_status("ready")[0]) == ("ready", None)
    for busy in ("reindexing_batch", "initial_indexing", "not_started", "indexing"):
        assert state(_status(busy)[0]) == ("busy", busy)
    kind, detail = state(_status("error")[0])
    assert kind == "error" and detail
    assert state('{"status":"stopped","paths":[]}')[0] == "unreachable"
    assert state("garbage")[0] == "unreachable"
    assert state('{"status":"running","paths":[]}')[0] == "unwatched"


def test_idle_bsl_treats_batch_and_not_started_as_busy():
    from contour.bsl_ctl import idle_bsl

    for busy in ("reindexing_batch", "not_started"):
        assert idle_bsl("bsl", runner=DaemonDocker(statuses=_status(busy))) is False
    assert idle_bsl("bsl", runner=DaemonDocker(statuses=_status("ready"))) is True

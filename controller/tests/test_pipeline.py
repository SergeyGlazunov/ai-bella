"""Per-database lifecycle pipeline (Task 7)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable  # noqa: F401 — used by FakeLayers annotations

import pytest  # noqa: F401 — used by pytest discovery

from contour.config import (
    AdapterCommands,
    AdaptersConfig,
    DatabaseConfig,
    GitSourceConfig,
    ServicesConfig,
    StorageConfig,
)
from contour.db import init_db
from contour.index_graph import graph_full_needed_key, set_graph_full_needed
from contour.pipeline import PipelineResult
from contour.pipeline import run_database_pipeline as _run_database_pipeline
from contour.profiles import LayerResult
from contour.runtime_policy import WriteWindowClosed, WriterStillAlive
from contour.sources import PreparedSource, write_revision
from contour.state import StateStore
from contour.verify import Samples


def run_database_pipeline(*args, **kwargs):
    """Unit tests skip live docker remount; production uses the real hook."""
    kwargs.setdefault("after_activate", lambda *_: None)
    return _run_database_pipeline(*args, **kwargs)


def _services() -> ServicesConfig:
    return ServicesConfig(
        graph_compose_dir="/tmp/graph",
        graph_project="graph",
        graph_service="metadata-indexer",
        graph_mcp="mcp",
        bsl_compose_dir="/tmp/bsl",
        bsl_project="bsl",
        bsl_container="bsl",
        bsl_publish_port=8011,
        bsl_daemon_toml="/tmp/bsl/daemon.toml",
        webui_network="net",
    )


def _db(name: str, layers: frozenset[str]) -> DatabaseConfig:
    return DatabaseConfig(
        name=name,
        source=GitSourceConfig("git", "/repo", "origin", "main", "src"),
        required_layers=layers,
        services=_services(),
        storage=StorageConfig(graph_volume="g", code_index_volume="c"),
        adapters=AdaptersConfig(
            code_index=AdapterCommands(),
            graph=AdapterCommands(),
            idle_probe=[],
        ),
    )


def _tree(path: Path, revision: str, payload: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    write_revision(path, revision)
    (path / "data.txt").write_text(payload, encoding="utf-8")


@dataclass
class RecordingReads:
    closed: bool = False
    events: list[str] = field(default_factory=list)

    def close(self) -> None:
        self.closed = True
        self.events.append("close")

    def open(self) -> None:
        self.closed = False
        self.events.append("open")

    def is_closed(self) -> bool:
        return self.closed


@dataclass
class FakeSource:
    prepared: PreparedSource
    fail_prepare: bool = False

    def prepare(self) -> PreparedSource:
        if self.fail_prepare:
            raise RuntimeError("prepare failed")
        return self.prepared


@dataclass
class FakeLayers:
    results: list[LayerResult] | None = None
    fail_after: int | None = None
    seen_full_needed: bool | None = None
    events: list[str] = field(default_factory=list)

    def run(
        self,
        database: DatabaseConfig,
        revision: str,
        run_id: int,
        *,
        full_needed: bool = False,
        may_write: Callable[[], str] | None = None,
        on_layer_start: Callable[[str], None] | None = None,
        on_layer_result: Callable[[LayerResult], None] | None = None,
        on_layer_error: Callable[[str, BaseException], None] | None = None,
    ) -> list[LayerResult]:
        del may_write
        self.seen_full_needed = full_needed
        self.events.append("index")
        if self.fail_after == 0:
            raise RuntimeError("indexing failed")
        planned = (
            list(self.results)
            if self.results is not None
            else [
                LayerResult(
                    layer=layer,
                    revision=revision,
                    storage_id=f"{layer}-storage",
                    indexer_version=f"{layer}-image",
                )
                for layer in ("code_index", "graph")
                if layer in database.required_layers
            ]
        )
        out: list[LayerResult] = []
        for item in planned:
            if on_layer_start is not None:
                on_layer_start(item.layer)
            try:
                if self.fail_after is not None and len(out) + 1 == self.fail_after:
                    raise RuntimeError(f"{item.layer} failed")
                out.append(item)
                if on_layer_result is not None:
                    on_layer_result(item)
            except Exception as exc:
                if on_layer_error is not None:
                    on_layer_error(item.layer, exc)
                raise
        return out


@dataclass
class FakeProbe:
    status: str = "ready"
    events: list[str] = field(default_factory=list)

    def check_bsl(self, path: str) -> None:
        self.events.append(("bsl", path))

    def check_xml(self, path: str) -> None:
        self.events.append(("xml", path))

    def check_deletion(self, path: str) -> None:
        self.events.append(("del", path))


@dataclass
class FakeProbes:
    code_index: FakeProbe = field(default_factory=FakeProbe)
    graph: FakeProbe | None = field(default_factory=FakeProbe)
    fail: bool = False
    ran: bool = False

    def run_before_open(
        self, samples: Samples, required_layers=None
    ) -> list[str]:
        self.ran = True
        if self.fail:
            raise RuntimeError("probe failed")
        from contour.verify import verify_indexes

        return list(
            verify_indexes(samples, self, required_layers=required_layers) or []
        )


def _prepared(tmp_path: Path, database: str, revision: str) -> PreparedSource:
    root = tmp_path / "sources"
    staging = root / ".staging" / database / "tok"
    published = root / database
    root.mkdir(parents=True, exist_ok=True)
    _tree(staging, revision, "next")
    return PreparedSource(
        database=database,
        revision=revision,
        staged_path=staging,
        previous_path=None,
        sources_root=root,
        published_path=published,
        kind="package",
        content_digest=None,
    )


def _setup(tmp_path: Path, name: str, layers: frozenset[str], revision: str = "r1"):
    conn = init_db(str(tmp_path / "state.db"))
    state = StateStore(conn)
    state.register_database(name, "git")
    database = _db(name, layers)
    prepared = _prepared(tmp_path, name, revision)
    # Digests optional for package kind only when set; force package digest skip
    # by using git kind for activate content check... activate requires digest for package.
    # Use kind=git with fake .git? Simpler: compute digest for package tree.
    from contour.sources import compute_staged_tree_digest

    prepared = PreparedSource(
        prepared.database,
        prepared.revision,
        prepared.staged_path,
        prepared.previous_path,
        sources_root=prepared.sources_root,
        published_path=prepared.published_path,
        kind="package",
        content_digest=compute_staged_tree_digest(prepared.staged_path),
    )
    return conn, state, database, prepared


def test_pipeline_transition_order_to_published(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    reads = RecordingReads()
    layers = FakeLayers()
    probes = FakeProbes()
    transitions: list[str] = []

    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        layers,
        probes,
        conn=conn,
        transitions=transitions,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "published"
    assert result.database == "ubd"
    assert result.revision == "r1"
    assert result.run_id is not None
    assert transitions == [
        "received",
        "validated",
        "staged",
        "reads_closed",
        "bsl_remounted",
        "indexing",
        "verified",
        "published",
    ]
    assert reads.events == ["close", "open"]
    assert probes.ran is True
    row = state.get_database("ubd")
    assert row["published_revision"] == "r1"
    assert row["lifecycle_status"] == "ready"


def test_failure_before_activation_leaves_reads_open(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    reads = RecordingReads()
    result = run_database_pipeline(
        database,
        FakeSource(prepared, fail_prepare=True),
        state,
        reads,
        FakeLayers(),
        FakeProbes(),
        conn=conn,
    )
    assert result.result == "failed"
    assert reads.is_closed() is False
    assert state.get_database("ubd")["published_revision"] is None


def test_failure_after_activation_reopens_reads(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    reads = RecordingReads()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        FakeLayers(fail_after=1),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert reads.is_closed() is False
    assert "open" in reads.events
    assert prepared.published_path.is_dir()
    assert (prepared.published_path / "data.txt").read_text(encoding="utf-8") == "next"
    assert state.get_database("ubd")["published_revision"] is None


def test_ubd_cannot_publish_without_both_layers(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    layers = FakeLayers(
        results=[
            LayerResult("code_index", "r1", "s", "i"),
        ]
    )
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        layers,
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert "graph" in result.message
    assert state.get_database("ubd")["published_revision"] is None


def test_klon_opl_cannot_publish_without_bsl(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "klon_opl", frozenset({"code_index"})
    )
    layers = FakeLayers(results=[])
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        layers,
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert "code_index" in result.message


def test_skipped_mandatory_layer_fails(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "kb", frozenset({"code_index", "graph"})
    )

    class SkippingLayers(FakeLayers):
        def run(self, database, revision, run_id, **kwargs):
            raise ValueError("required layer skipped for kb: graph")

    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        SkippingLayers(),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert "skipped" in result.message.lower() or "graph" in result.message


def test_probes_run_before_reads_reopen(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    order: list[str] = []

    class OrderedReads(RecordingReads):
        def open(self) -> None:
            order.append("open")
            super().open()

    ordered_reads = OrderedReads()

    class OrderedProbes(FakeProbes):
        def run_before_open(self, samples: Samples) -> None:
            order.append("probes")
            assert ordered_reads.is_closed() is True
            super().run_before_open(samples)

    run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        ordered_reads,
        FakeLayers(),
        OrderedProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["x.bsl"], xml_paths=[], deletions=[]),
    )
    assert order == ["probes", "open"]


def test_publish_updates_sqlite_only_after_verification(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        FakeLayers(fail_after=2),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["x.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert state.get_database("ubd")["published_revision"] is None
    by_layer = {
        row["layer"]: row["status"]
        for row in conn.execute(
            "SELECT layer, status FROM layer_state WHERE database='ubd'"
        )
    }
    assert by_layer.get("code_index") == "ready"
    assert by_layer.get("graph") == "failed"
    assert result.run_id is not None
    run = conn.execute(
        "SELECT result, message, finished_at FROM runs WHERE id=?",
        (result.run_id,),
    ).fetchone()
    assert run["result"] == "failed"
    assert run["finished_at"]


def test_pipeline_uses_saved_graph_full_flag(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "kb", frozenset({"code_index", "graph"})
    )
    set_graph_full_needed(conn, "kb", True)
    layers = FakeLayers()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        layers,
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "published"
    assert layers.seen_full_needed is True
    # Successful publish path should clear via layer runner in real stack;
    # fake layers do not clear — pipeline must at least pass the flag in.
    assert dict(conn.execute("SELECT key, value FROM meta")).get(
        graph_full_needed_key("kb")
    ) == "1"


def test_pipeline_remounts_after_activate_before_index(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    events: list[str] = []

    def after_activate(db, published: Path) -> None:
        del db
        events.append(f"remount:{published.name}")

    class OrderedLayers(FakeLayers):
        def run(self, database, revision, run_id, **kwargs):
            events.append("index")
            return super().run(database, revision, run_id, **kwargs)

    result = _run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        RecordingReads(),
        OrderedLayers(),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
        after_activate=after_activate,
    )
    assert result.result == "published"
    assert events == ["remount:ubd", "index"]


def test_pipeline_remount_failure_reopens_reads(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    reads = RecordingReads()

    def boom(_db, _path: Path) -> None:
        raise RuntimeError("stale bind after activate")

    result = _run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        FakeLayers(),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
        after_activate=boom,
    )
    assert result.result == "failed"
    assert "stale bind" in result.message
    assert reads.is_closed() is False
    assert "open" in reads.events


class _DeferringLayers(FakeLayers):
    """Raises ``exc`` after marking the first layer building (real-runner shape)."""

    def __init__(self, exc: BaseException, *, ok_first: bool = False) -> None:
        super().__init__()
        self._exc = exc
        self._ok_first = ok_first

    def run(
        self,
        database,
        revision,
        run_id,
        *,
        full_needed=False,
        may_write=None,
        on_layer_start=None,
        on_layer_result=None,
        on_layer_error=None,
    ):
        del may_write, full_needed
        order = [
            layer for layer in ("code_index", "graph")
            if layer in database.required_layers
        ]
        for idx, layer in enumerate(order):
            if self._ok_first and idx == 0:
                on_layer_start(layer)
                on_layer_result(
                    LayerResult(layer, revision, f"{layer}-storage", "img")
                )
                continue
            if isinstance(self._exc, WriteWindowClosed):
                # Gate refused before starting this layer.
                on_layer_error(layer, self._exc)
                raise self._exc
            on_layer_start(layer)
            on_layer_error(layer, self._exc)
            raise self._exc
        return []


def _seed_published(state: StateStore, revision: str = "r0") -> None:
    state.mark_published("ubd", revision)


def test_writer_still_alive_after_activate_reopens_reads_and_defers(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    _seed_published(state)
    reads = RecordingReads()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        _DeferringLayers(WriterStillAlive("graph still running"), ok_first=True),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "deferred"
    assert "open" in reads.events
    assert reads.is_closed() is False
    row = state.get_database("ubd")
    assert row["published_revision"] == "r0"
    by_layer = {
        r["layer"]: r["status"]
        for r in conn.execute(
            "SELECT layer, status FROM layer_state WHERE database='ubd'"
        )
    }
    assert by_layer.get("graph") == "failed"
    run = conn.execute(
        "SELECT result, finished_at FROM runs WHERE id=?", (result.run_id,)
    ).fetchone()
    assert run["result"] == "deferred"
    assert run["finished_at"]


def test_write_window_closed_after_activate_reopens_reads(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )
    _seed_published(state)
    reads = RecordingReads()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        _DeferringLayers(WriteWindowClosed("deferred_window"), ok_first=True),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "deferred"
    assert "open" in reads.events
    assert reads.is_closed() is False
    assert state.get_database("ubd")["published_revision"] == "r0"


def test_deferred_after_activate_records_reopen_failure(tmp_path: Path):
    conn, state, database, prepared = _setup(
        tmp_path, "ubd", frozenset({"code_index", "graph"})
    )

    class BrokenOpen(RecordingReads):
        def open(self) -> None:
            self.events.append("open")
            raise RuntimeError("docker start failed")

    reads = BrokenOpen()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        _DeferringLayers(WriterStillAlive("late")),
        FakeProbes(),
        conn=conn,
        samples=Samples(bsl_paths=["a.bsl"], xml_paths=[], deletions=[]),
    )
    assert result.result == "deferred"
    assert "docker start failed" in result.message
    assert state.get_database("ubd")["published_revision"] is None


def test_bad_graph_ownership_blocks_mark_published(tmp_path: Path):
    from dataclasses import replace

    from test_verify import _CountsDocker

    conn, state, database, prepared = _setup(tmp_path, "kb", frozenset({"graph"}))
    database = replace(
        database, services=replace(database.services, neo4j_container="neo4j-test")
    )
    # No run_before_open on probes and no env flag -> cheap health gate path.
    bad = _CountsDocker(objects=9, modules=3, callables=1000, has_method=10)
    reads = RecordingReads()
    result = run_database_pipeline(
        database,
        FakeSource(prepared),
        state,
        reads,
        FakeLayers(),
        object(),
        conn=conn,
        docker_runner=bad,
        samples=Samples(bsl_paths=[], xml_paths=[], deletions=[]),
    )
    assert result.result == "failed"
    assert "ownership" in result.message
    assert state.get_database("kb")["published_revision"] is None
    assert reads.is_closed() is False

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from contour.config import DatabaseConfig, GitSourceConfig, PackageSourceConfig
from contour.dockerutil import DockerRunner
from contour.index_graph import is_graph_full_needed
from contour.profiles import (
    LayerResult,
    profile_from_config,
    run_required_layers,
)
from contour.remount_bsl import published_workspace, remount_after_activate
from contour.sources import PreparedSource, SourceProvider, activate_source
from contour.state import StateStore
from contour.runtime_policy import WriteWindowClosed, WriterStillAlive
from contour.verify import (
    Samples,
    sample_current_tree,
    verify_index_health,
    verify_indexes,
    verify_run_layer_results,
)

_EMPTY_SAMPLE_MARK = "нет подходящих файлов"


@dataclass(frozen=True)
class PipelineResult:
    database: str
    revision: str
    result: Literal["published", "deferred", "failed"]
    message: str
    run_id: int | None = None


@runtime_checkable
class ReadController(Protocol):
    def close(self) -> None: ...

    def open(self) -> None: ...

    def is_closed(self) -> bool: ...


@runtime_checkable
class LayerRunnerRegistry(Protocol):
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
    ) -> list[LayerResult]: ...


@dataclass
class ProfilesLayerRunner:
    """Default registry: profiles + SQLite FULL flag for Graph recovery."""

    conn: sqlite3.Connection
    docker_runner: object | None = None
    may_write: Callable[[], str] | None = None
    logs_path: str | None = None
    observe_cap: float | None = None
    observe_cap_fn: Callable[[], float | None] | None = None
    on_observe: Callable[[], None] | None = None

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
        return run_required_layers(
            database,
            revision=revision,
            run_id=run_id,
            conn=self.conn,
            runner=self.docker_runner,  # type: ignore[arg-type]
            may_write=may_write or self.may_write,
            full_needed=full_needed,
            logs_path=self.logs_path,
            observe_cap=self.observe_cap,
            observe_cap_fn=self.observe_cap_fn,
            on_observe=self.on_observe,
            on_layer_start=on_layer_start,
            on_layer_result=on_layer_result,
            on_layer_error=on_layer_error,
        )


def run_database_pipeline(
    database: DatabaseConfig,
    source: SourceProvider,
    state: StateStore,
    reads: ReadController,
    layers: LayerRunnerRegistry,
    probes: object,
    *,
    conn: sqlite3.Connection,
    may_write: Callable[[], str] | None = None,
    samples: Samples | None = None,
    transitions: list[str] | None = None,
    docker_runner: DockerRunner | None = None,
    after_activate: Callable[[DatabaseConfig, Path], None] | None = None,
    min_bsl_files: int = 1,
) -> PipelineResult:
    """Run one database through prepare → activate → remount → index → verify → publish.

    Scheduling and the global writer lock stay outside. Graph FULL recovery
    reads the saved per-database meta flag and passes it as ``full_needed``.

    After rename-activate, BSL containers must remount ``/repos/SRC`` before
    index/open (Docker bind keeps the old inode otherwise). Pass
    ``after_activate`` only in tests; production uses ``remount_after_activate``.
    """
    name = database.name
    revision = ""
    activated = False
    close_attempted = False
    run_id: int | None = None
    log = transitions if transitions is not None else []
    reads_closed_on_entry = True
    entry_read_error: str | None = None
    try:
        reads_closed_on_entry = bool(reads.is_closed())
    except Exception as read_exc:
        entry_read_error = str(read_exc) or read_exc.__class__.__name__
        reads_closed_on_entry = True

    def note(stage: str) -> None:
        log.append(stage)
        state.set_lifecycle(name, stage)

    try:
        run_id = state.start_run(name, "(pending)")
        prepared = source.prepare()
        revision = prepared.revision
        state.update_run_revision(run_id, revision)
        state.record_received(name, revision, None)
        note("received")
        note("validated")
        state.record_staged(name, revision)
        note("staged")

        # Mark attempt before close(): partial apply_close may leave reads
        # unavailable even when the call raises.
        close_attempted = True
        reads.close()
        note("reads_closed")

        activate_source(prepared, prepared.published_path)
        activated = True

        if "code_index" in database.required_layers:
            if after_activate is not None:
                after_activate(database, Path(prepared.published_path))
            else:
                remount_after_activate(
                    database,
                    Path(prepared.published_path),
                    runner=docker_runner,
                    min_bsl_files=min_bsl_files,
                )
            note("bsl_remounted")

        note("indexing")
        full_needed = is_graph_full_needed(conn, name)
        profile = profile_from_config(database)

        def on_start(layer: str) -> None:
            state.mark_layer(name, layer, revision, "building", None, None)

        def on_result(item: LayerResult) -> None:
            state.mark_layer(
                name,
                item.layer,
                item.revision,
                "ready",
                item.storage_id,
                item.indexer_version,
            )

        def on_error(layer: str, exc: BaseException) -> None:
            del exc
            state.mark_layer(name, layer, revision, "failed", None, None)

        results = layers.run(
            database,
            revision,
            run_id,
            full_needed=full_needed,
            may_write=may_write,
            on_layer_start=on_start,
            on_layer_result=on_result,
            on_layer_error=on_error,
        )
        # Publish gate uses this run's results only — not stale ready rows.
        verify_run_layer_results(results, profile.required_layers, revision)

        probe_warnings = _verify_after_index(
            probes,
            samples,
            prepared,
            database,
            profile.required_layers,
            docker_runner=docker_runner,
        )
        note("verified")

        reads.open()
        log.append("published")
        state.mark_published(name, revision)
        message = "ok"
        if probe_warnings:
            message = "; ".join(probe_warnings)
            # Content was not actually probed — do not label the run as ok.
            if any(_EMPTY_SAMPLE_MARK in item for item in probe_warnings):
                state.finish_run(run_id, "published", message)
                return PipelineResult(
                    name, revision, "published", message, run_id=run_id
                )
        state.finish_run(run_id, "published", message)
        return PipelineResult(name, revision, "published", message, run_id=run_id)
    except (WriteWindowClosed, WriterStillAlive) as exc:
        message = str(exc) or exc.__class__.__name__
        if entry_read_error:
            message = f"{message}; also could not read prior reads state: {entry_read_error}"
        if activated:
            # Never leave the read gate closed after a deferred stage. The
            # layer already recorded as failed; mark_published is not reached.
            try:
                reads.open()
            except Exception as open_exc:
                message = f"{message}; also failed to reopen reads: {open_exc}"
        else:
            message = _reopen_reads_after_pre_activation(
                reads, close_attempted, reads_closed_on_entry, message
            )
        if run_id is not None:
            try:
                state.finish_run(run_id, "deferred", message)
            except Exception:
                pass
        try:
            state.set_lifecycle(name, "deferred", detail=message)
        except Exception:
            pass
        return PipelineResult(
            name, revision or "unknown", "deferred", message, run_id=run_id
        )
    except Exception as exc:
        message = str(exc) or exc.__class__.__name__
        if entry_read_error:
            message = f"{message}; also could not read prior reads state: {entry_read_error}"
        if activated:
            # Keep run/lifecycle failed, but restore MCP reads for operators/users.
            try:
                reads.open()
            except Exception as open_exc:
                message = f"{message}; also failed to reopen reads: {open_exc}"
            _finish_failed(state, name, run_id, message)
            return PipelineResult(
                name, revision or "unknown", "failed", message, run_id=run_id
            )
        # Pre-activation: restore only layers this attempt closed; keep prior
        # recovery closes intact (per-layer reopen when available).
        message = _reopen_reads_after_pre_activation(
            reads, close_attempted, reads_closed_on_entry, message
        )
        _finish_failed(state, name, run_id, message)
        return PipelineResult(
            name, revision or "unknown", "failed", message, run_id=run_id
        )


def _reopen_reads_after_pre_activation(
    reads: ReadController,
    close_attempted: bool,
    reads_closed_on_entry: bool,
    message: str,
) -> str:
    safe = getattr(reads, "reopen_if_safe_after_pre_activation_failure", None)
    if callable(safe):
        try:
            safe()
        except Exception as open_exc:
            message = f"{message}; also failed to reopen reads: {open_exc}"
        return message
    if close_attempted and reads_closed_on_entry is False:
        try:
            reads.open()
        except Exception as open_exc:
            message = f"{message}; also failed to reopen reads: {open_exc}"
    return message


def _finish_failed(
    state: StateStore, database: str, run_id: int | None, message: str
) -> None:
    try:
        state.set_lifecycle(database, "failed", detail=message)
    except Exception:
        pass
    if run_id is not None:
        try:
            state.finish_run(run_id, "failed", message)
        except Exception:
            pass


def _want_content_probes() -> bool:
    return os.environ.get("CONTOUR_CONTENT_PROBES", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _resolve_samples(
    samples: Samples | None,
    prepared: PreparedSource,
    database: DatabaseConfig,
    required_layers: Sequence[str],
) -> Samples:
    if samples is not None:
        return samples
    root = prepared.staged_path if prepared.staged_path.exists() else prepared.published_path
    workspace = ""
    src = database.source
    if isinstance(src, GitSourceConfig):
        workspace = src.workspace_subdir or ""
    elif isinstance(src, PackageSourceConfig):
        # Staged package snapshot is already the src/ tree.
        workspace = ""
    return sample_current_tree(
        root,
        workspace_subdir=workspace,
        required_layers=required_layers,
    )


def _verify_after_index(
    probes: object,
    samples: Samples | None,
    prepared: PreparedSource,
    database: DatabaseConfig,
    required_layers: Sequence[str],
    *,
    docker_runner: DockerRunner | None,
) -> list[str]:
    """Default: cheap index health. Opt-in content probes via env or test fakes."""
    runner = getattr(probes, "run_before_open", None)
    if callable(runner) or _want_content_probes():
        probe_samples = _resolve_samples(
            samples, prepared, database, required_layers
        )
        return _run_probes(probes, probe_samples, required_layers)
    neo = ""
    services = getattr(database, "services", None)
    if services is not None:
        neo = str(getattr(services, "neo4j_container", "") or "")
    src = published_workspace(database, Path(prepared.published_path))
    return verify_index_health(
        published_src=src,
        required_layers=required_layers,
        neo4j_container=neo,
        docker=docker_runner,
    )


def _run_probes(
    probes: object, samples: Samples, required_layers: Sequence[str]
) -> list[str]:
    runner = getattr(probes, "run_before_open", None)
    if callable(runner):
        try:
            result = runner(samples, required_layers=required_layers)
        except TypeError:
            result = runner(samples)
        if isinstance(result, list):
            return [str(item) for item in result]
        return []
    warnings = verify_indexes(samples, probes, required_layers=required_layers)  # type: ignore[arg-type]
    return list(warnings or [])

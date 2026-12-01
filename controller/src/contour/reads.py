from __future__ import annotations

import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from contour.config import DatabaseConfig
from contour.db import get_meta, set_meta
from contour.remount_bsl import (
    DEFAULT_MIN_BSL_FILES,
    DEFAULT_MIN_INDEX_FILES,
    assert_bsl_mount_healthy,
    assert_code_index_nonempty,
    published_workspace,
)
from contour.sources import published_path_for

_LAYER_ORDER = ("code_index", "graph")


@runtime_checkable
class ReadsDocker(Protocol):
    def run(
        self, cmd: list[str], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def idle_probe(self) -> bool: ...


def scoped_read_key(flag: str, database: str, layer: str) -> str:
    """Per-database / per-layer read-state meta key (v2)."""
    return f"{flag}:{database}:{layer}"


def request_close(db) -> None:
    set_meta(db, "reads_close_requested", "1")


def apply_close(cfg, docker) -> None:
    """Legacy close: graph MCP stays running (no ``docker stop``).

    The close window is tracked by meta flags (see ``request_close`` and
    ``DatabaseReadController``). Torn reads during the short Neo4j write window
    are surfaced as ``degraded`` by the MCP ownership report, not by stopping it.
    """
    del cfg, docker


def open_reads(cfg, docker) -> None:
    if _inspect_status(cfg, docker) != "running":
        docker.run(["docker", "start", cfg.services.graph_mcp])
    if cfg.services.webui_network not in _network_names(cfg, docker):
        docker.run(
            [
                "docker",
                "network",
                "connect",
                cfg.services.webui_network,
                cfg.services.bsl_container,
            ]
        )


def _inspect_status(cfg, docker) -> str:
    result = docker.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{.State.Status}}",
            cfg.services.graph_mcp,
        ]
    )
    return result.stdout.strip()


def _network_names(cfg, docker) -> str:
    result = docker.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}\n{{end}}",
            cfg.services.bsl_container,
        ]
    )
    return result.stdout


def verify_closed(cfg, docker) -> bool:
    """Graph close is a meta flag only; never requires the MCP to be stopped."""
    del cfg, docker
    return True


def wait_server_idle(
    cfg,
    docker,
    *,
    attempts: int = 30,
    interval: float = 1.0,
    required_layers: Sequence[str] | None = None,
) -> None:
    """Poll IdleProbe until idle, or raise. Not sleep-N-as-drain.

    The graph MCP stays running during writes, so it is never required to be down.
    """
    if attempts < 1:
        attempts = 1
    layers = (
        frozenset(required_layers)
        if required_layers is not None
        else frozenset({"code_index", "graph"})
    )
    need_code = "code_index" in layers
    last_idle = False
    for i in range(attempts):
        last_idle = bool(docker.idle_probe()) if need_code else True
        if (not need_code) or last_idle:
            return
        if i + 1 < attempts and interval > 0:
            time.sleep(interval)
    if need_code and not last_idle:
        raise RuntimeError("bsl idle probe busy")
    raise RuntimeError("wait_server_idle exceeded attempts")


class DatabaseReadController:
    """Per-database ReadController for ``run_database_pipeline``.

    Layer-scoped meta keys: ``reads_close_requested:<db>:<layer>`` and
    ``reads_closed:<db>:<layer>``. Legacy global flags are not written for
    non-UBD profiles. OPL (no graph in required_layers) never stops Graph MCP.
    """

    def __init__(
        self,
        database: DatabaseConfig,
        conn: sqlite3.Connection,
        docker: ReadsDocker,
        *,
        watch_reload: Callable[[], None] | None = None,
        active_writer: bool = False,
        index_mutated: bool = False,
        open_gate_src: Path | None = None,
        min_bsl_files: int = DEFAULT_MIN_BSL_FILES,
        min_index_files: int = DEFAULT_MIN_INDEX_FILES,
    ) -> None:
        self.database = database
        self.conn = conn
        self.docker = docker
        self.watch_reload = watch_reload or (lambda: None)
        self.active_writer = active_writer
        self.index_mutated = index_mutated
        self.open_gate_src = open_gate_src
        self.min_bsl_files = min_bsl_files
        self.min_index_files = min_index_files
        self.required_layers = tuple(
            layer for layer in _LAYER_ORDER if layer in database.required_layers
        )
        self.close_attempted = False
        # Migrate legacy UBD global flag into per-layer keys once.
        self._migrate_legacy_ubd_flags()

    def _code_open_src(self) -> Path:
        if self.open_gate_src is not None:
            return Path(self.open_gate_src)
        return published_workspace(
            self.database, published_path_for(self.database)
        )

    def _assert_code_open_gates(self) -> None:
        """Refuse to restore watcher / expose BSL MCP on a wiped or stale index."""
        src = self._code_open_src()
        assert_bsl_mount_healthy(
            self.docker,
            self.database.services.bsl_container,
            published_src=src,
            min_bsl_files=self.min_bsl_files,
        )
        assert_code_index_nonempty(src, min_files=self.min_index_files)

    def _migrate_legacy_ubd_flags(self) -> None:
        """Copy legacy UBD global closed flag into per-layer keys once."""
        if self.database.name != "ubd":
            return
        if get_meta(self.conn, "reads_closed") != "1":
            return
        for layer in self.required_layers:
            key = scoped_read_key("reads_closed", "ubd", layer)
            if get_meta(self.conn, key) != "1":
                set_meta(self.conn, key, "1")

    def _layer_flag_closed(self, layer: str) -> bool:
        key = scoped_read_key("reads_closed", self.database.name, layer)
        return get_meta(self.conn, key) == "1"

    def _clear_legacy_ubd_if_open(self) -> None:
        if self.database.name != "ubd":
            return
        if any(self._layer_flag_closed(layer) for layer in self.required_layers):
            return
        set_meta(self.conn, "reads_closed", "")
        set_meta(self.conn, "reads_close_requested", "")

    def is_closed(self, layer: str | None = None) -> bool:
        layers = (layer,) if layer is not None else self.required_layers
        if not layers:
            return True
        return all(self._layer_flag_closed(item) for item in layers)

    def close(self, layer: str | None = None) -> None:
        layers = (layer,) if layer is not None else self.required_layers
        self.close_attempted = True
        errors: list[str] = []
        for item in layers:
            try:
                self.close_layer(item)
            except Exception as exc:
                errors.append(f"{item}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def open(self, layer: str | None = None) -> None:
        layers = (layer,) if layer is not None else self.required_layers
        errors: list[str] = []
        for item in layers:
            try:
                self.open_layer(item)
            except Exception as exc:
                errors.append(f"{item}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def close_layer(self, layer: str) -> None:
        if layer not in self.required_layers:
            raise ValueError(
                f"layer {layer!r} is not required for {self.database.name}"
            )
        name = self.database.name
        services = self.database.services
        set_meta(self.conn, scoped_read_key("reads_close_requested", name, layer), "1")
        if layer == "graph":
            # Graph MCP stays up: reads_closed is orchestrator meta (active
            # write window), not a docker stop. The ~5 min torn-read window is
            # reported as degraded by the MCP ownership check.
            pass
        elif layer == "code_index":
            # BSL is SQLite WAL — readers stay on webui_network. Isolation is the
            # write-window meta flag + idle probe, not network/toml surgery.
            if not bool(self.docker.idle_probe()):
                raise RuntimeError(
                    f"bsl idle probe busy for {name}; refusing close/write"
                )
        else:
            raise ValueError(f"unknown layer: {layer}")
        set_meta(self.conn, scoped_read_key("reads_closed", name, layer), "1")

    def open_layer(self, layer: str) -> None:
        if layer not in self.required_layers:
            raise ValueError(
                f"layer {layer!r} is not required for {self.database.name}"
            )
        name = self.database.name
        services = self.database.services
        if layer == "graph":
            if self._graph_status() != "running":
                self.docker.run(["docker", "start", services.graph_mcp])
        elif layer == "code_index":
            if self.active_writer:
                raise RuntimeError(
                    f"refusing to open code_index for {name}: active writer"
                )
            self._assert_code_open_gates()
            # Heal accidental disconnects; close never removes the network.
            if services.webui_network not in self._network_names():
                self.docker.run(
                    [
                        "docker",
                        "network",
                        "connect",
                        services.webui_network,
                        services.bsl_container,
                    ]
                )
        else:
            raise ValueError(f"unknown layer: {layer}")
        set_meta(self.conn, scoped_read_key("reads_closed", name, layer), "")
        set_meta(self.conn, scoped_read_key("reads_close_requested", name, layer), "")
        self._clear_legacy_ubd_if_open()

    def reopen_if_safe_after_pre_activation_failure(self) -> None:
        """Clear write-window flags this attempt set (pre-activation failure).

        Always reopen layers after a close attempt on this controller — do not
        preserve a prior night's stuck ``reads_closed`` when this run also closed.
        If ``close_attempted`` is false (failure before close), leave flags alone.
        """
        if self.index_mutated:
            return
        if not self.close_attempted:
            return
        for layer in self.required_layers:
            self.open_layer(layer)

    def _graph_status(self) -> str:
        result = self.docker.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Status}}",
                self.database.services.graph_mcp,
            ]
        )
        return (result.stdout or "").strip()

    def _network_names(self) -> str:
        result = self.docker.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}\n{{end}}",
                self.database.services.bsl_container,
            ]
        )
        return result.stdout or ""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from contour.dockerutil import DockerRunner, SubprocessRunner
from contour.remount_bsl import assert_code_index_nonempty
from contour.runtime_policy import DEFAULT_RUNTIME_POLICY


@dataclass(frozen=True)
class Samples:
    bsl_paths: list[str]
    xml_paths: list[str]
    deletions: list[str]
    integrity_unknown: bool = False

    def is_empty(self) -> bool:
        return not self.bsl_paths and not self.xml_paths and not self.deletions


@runtime_checkable
class GitDiffRunner(Protocol):
    def diff_name_only(self, repo: str | Path, old_sha: str, new_sha: str) -> list[str]: ...

    def diff_deletions(self, repo: str | Path, old_sha: str, new_sha: str) -> list[str]: ...


class SubprocessGitDiffRunner:
    def diff_name_only(self, repo: str | Path, old_sha: str, new_sha: str) -> list[str]:
        result = subprocess.run(
            ["git", "diff", "--name-only", old_sha, new_sha],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return [line for line in result.stdout.splitlines() if line]

    def diff_deletions(self, repo: str | Path, old_sha: str, new_sha: str) -> list[str]:
        result = subprocess.run(
            ["git", "diff", "--diff-filter=D", "--name-only", old_sha, new_sha],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return [line for line in result.stdout.splitlines() if line]


@runtime_checkable
class IndexProbe(Protocol):
    status: str

    def check_bsl(self, path: str) -> None: ...

    def check_xml(self, path: str) -> None: ...

    def check_deletion(self, path: str) -> None: ...


@runtime_checkable
class IndexProbes(Protocol):
    code_index: IndexProbe
    graph: IndexProbe


def normalize_index_path(path: str, workspace_subdir: str = "") -> str:
    """Strip repo workspace_subdir so probes see paths under /repos/SRC."""
    p = path.replace("\\", "/").lstrip("./")
    sub = (workspace_subdir or "").replace("\\", "/").strip().strip("/")
    if not sub:
        return p
    if p == sub:
        return ""
    prefix = sub + "/"
    if p.startswith(prefix):
        return p[len(prefix) :]
    return p


def sample_paths(
    repo: str | Path,
    old_sha: str,
    new_sha: str,
    *,
    git: GitDiffRunner | None = None,
    workspace_subdir: str = "",
) -> Samples:
    runner = git or SubprocessGitDiffRunner()
    all_paths = runner.diff_name_only(repo, old_sha, new_sha)
    deletion_set = set(runner.diff_deletions(repo, old_sha, new_sha))

    bsl_paths: list[str] = []
    xml_paths: list[str] = []
    for path in all_paths:
        if path in deletion_set:
            continue
        norm = normalize_index_path(path, workspace_subdir)
        if not norm:
            continue
        if norm.endswith(".bsl"):
            bsl_paths.append(norm)
        elif norm.endswith(".xml"):
            xml_paths.append(norm)

    deletions = sorted(
        {
            normalize_index_path(p, workspace_subdir)
            for p in deletion_set
            if normalize_index_path(p, workspace_subdir)
        }
    )

    return Samples(
        bsl_paths=bsl_paths,
        xml_paths=xml_paths,
        deletions=deletions,
    )


def is_probeable_metadata_xml(path: str) -> bool:
    """True for top-level ``KindDir/Name.xml`` (cheap, reliable graph probes).

    Nested Forms/Ext/… XML is still indexable but often unmappable for content
    probes — prefer object roots so a single odd path cannot fail the night.
    """
    parts = path.replace("\\", "/").split("/")
    if len(parts) != 2 or not parts[1].endswith(".xml"):
        return False
    name = parts[1][: -len(".xml")]
    return bool(name) and "/" not in name


def sample_current_tree(
    repo: str | Path,
    *,
    workspace_subdir: str = "",
    limit: int = 8,
    required_layers: Sequence[str] | None = None,
    bsl_limit: int | None = None,
    xml_limit: int | None = None,
) -> Samples:
    """Recovery samples from working tree under workspace_subdir (capped).

    Default ``limit=8`` keeps content probes cheap (one batched cypher-shell /
    one BSL exec). Limits for BSL and XML are independent so XML-heavy trees
    cannot starve the BSL probe required by ``code_index``. Unused layer types
    get a zero quota (e.g. klon_opl does not spend budget on XML).
    """
    layers = (
        frozenset(required_layers)
        if required_layers is not None
        else frozenset({"code_index", "graph"})
    )
    want_bsl = "code_index" in layers or "graph" in layers
    want_xml = "graph" in layers
    if bsl_limit is not None:
        max_bsl = bsl_limit
    elif want_bsl and want_xml:
        max_bsl = max(1, limit // 2)
    elif want_bsl:
        max_bsl = limit
    else:
        max_bsl = 0
    if xml_limit is not None:
        max_xml = xml_limit
    elif want_bsl and want_xml:
        max_xml = max(1, limit // 2)
    elif want_xml:
        max_xml = limit
    else:
        max_xml = 0

    # Prefer typical 1C module roots for probes (often indexed), but never exclude
    # other .bsl — empty preferred set must still sample AccumulationRegisters/,
    # CommonForms/, Ext/, extensions, etc.
    _BSL_PREF = (
        "CommonModules/",
        "Catalogs/",
        "Documents/",
        "DataProcessors/",
        "Reports/",
        "InformationRegisters/",
        "BusinessProcesses/",
        "Tasks/",
    )

    root = Path(repo)
    sub = (workspace_subdir or "").replace("\\", "/").strip().strip("/")
    walk = root / sub if sub else root
    preferred_bsl: list[str] = []
    other_bsl: list[str] = []
    xml_paths: list[str] = []
    if walk.is_dir():
        for path in sorted(walk.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(walk)
            if ".git" in rel.parts:
                continue
            posix = rel.as_posix()
            if posix.endswith(".bsl"):
                if any(posix.startswith(p) for p in _BSL_PREF):
                    if len(preferred_bsl) < max_bsl:
                        preferred_bsl.append(posix)
                elif len(other_bsl) < max_bsl:
                    other_bsl.append(posix)
            elif (
                posix.endswith(".xml")
                and len(xml_paths) < max_xml
                and is_probeable_metadata_xml(posix)
            ):
                xml_paths.append(posix)
            # Do not stop early on other_bsl alone — preferred roots may sort later.
            xml_done = len(xml_paths) >= max_xml
            if len(preferred_bsl) >= max_bsl and xml_done:
                break
    bsl_paths = list(preferred_bsl)
    if len(bsl_paths) < max_bsl:
        bsl_paths.extend(other_bsl[: max_bsl - len(bsl_paths)])
    return Samples(
        bsl_paths=bsl_paths,
        xml_paths=xml_paths,
        deletions=[],
        integrity_unknown=True,
    )


def verify_layers_at_revision(
    conn: sqlite3.Connection,
    database: str,
    revision: str,
    required_layers: Sequence[str],
) -> None:
    """Refuse publish when a required layer is missing or not at ``revision``."""
    rows = {
        str(row["layer"]): row
        for row in conn.execute(
            """
            SELECT layer, status, applied_revision FROM layer_state
            WHERE database = ?
            """,
            (database,),
        )
    }
    for layer in required_layers:
        row = rows.get(layer)
        if row is None:
            raise RuntimeError(f"required layer missing before publish: {layer}")
        if str(row["status"] or "") != "ready":
            raise RuntimeError(
                f"required layer not ready before publish: {layer} "
                f"(status={row['status']!r})"
            )
        if str(row["applied_revision"] or "") != revision:
            raise RuntimeError(
                f"required layer revision mismatch for {layer}: "
                f"{row['applied_revision']!r} != {revision!r}"
            )


def verify_run_layer_results(
    results: Sequence[object],
    required_layers: Sequence[str],
    revision: str,
) -> None:
    """Gate publish on this run's layer results, ignoring stale SQLite rows."""
    by_layer = {str(getattr(item, "layer")): item for item in results}
    for layer in required_layers:
        item = by_layer.get(layer)
        if item is None:
            raise RuntimeError(
                f"required layer missing from this run: {layer}"
            )
        item_rev = str(getattr(item, "revision", "") or "")
        if item_rev != revision:
            raise RuntimeError(
                f"required layer revision mismatch for {layer}: "
                f"{item_rev!r} != {revision!r}"
            )


def _verify_empty_layer_status(
    probes: IndexProbes, *, need_code: bool, need_graph: bool
) -> None:
    """Explicit empty-index contract: status must be ready, probes are not skipped."""
    if need_code and probes.code_index.status != "ready":
        raise RuntimeError(
            f"code_index probe not ready ({probes.code_index.status})"
        )
    if need_graph:
        graph = getattr(probes, "graph", None)
        if graph is None:
            raise RuntimeError("graph probe required for this database")
        if graph.status != "ready":
            raise RuntimeError(f"graph probe not ready ({graph.status})")


EMPTY_LAYER_SAMPLE_WARNING = (
    "Проверка содержимого слоя не выполнена: нет подходящих файлов"
)


# Contract mirrored from compose/mcp_for_1c/1c-mcp-suite/graph_integrity.py
# (FIX-27): same O(1) store-count queries and the same orphan threshold. A
# parity test keeps the constants and verdicts in sync.
ORPHAN_ALARM_PCT = 1.0
HAS_METHOD_COUNT_CYPHER = "MATCH ()-[r:HAS_METHOD]->() RETURN count(r) AS has_method;"
GRAPH_OWNERSHIP_CYPHER = (
    "MATCH (n:MetadataObject) RETURN count(n) AS objects;",
    "MATCH (m:Module) RETURN count(m) AS modules;",
    "MATCH (c:Callable) RETURN count(c) AS callables;",
    HAS_METHOD_COUNT_CYPHER,
)
OWNERSHIP_OK = "ok"
_COUNT_HEADERS = ("objects", "modules", "callables", "has_method")


def graph_ownership_report(
    callables: int, modules: int, has_method: int, objects: int | None = None
) -> dict:
    """Ownership verdict; same state machine as ``graph_integrity.ownership_report``."""
    callables = max(0, int(callables or 0))
    modules = max(0, int(modules or 0))
    has_method = max(0, int(has_method or 0))
    objects = None if objects is None else max(0, int(objects))
    without_owner = max(0, callables - has_method)
    orphan_pct = round(100.0 * without_owner / callables, 3) if callables else 0.0
    if callables == 0:
        state = "empty" if not objects else "no_code_layer"
    elif modules == 0 or has_method == 0:
        state = "broken"
    elif orphan_pct >= ORPHAN_ALARM_PCT:
        state = "partial"
    else:
        state = OWNERSHIP_OK
    return {
        "state": state,
        "objects": objects if objects is not None else 0,
        "callables": callables,
        "modules": modules,
        "has_method": has_method,
        "without_owner": without_owner,
        "orphan_pct": orphan_pct,
    }


def graph_ownership_counts(
    neo4j_container: str,
    *,
    runner: DockerRunner | None = None,
    neo4j_user: str = "neo4j",
) -> dict[str, int]:
    """O(1) store counts (objects, modules, callables, has_method) in one exec."""
    if not str(neo4j_container or "").strip():
        raise RuntimeError("neo4j_container is required for graph health check")
    docker = runner if runner is not None else SubprocessRunner()
    user = str(neo4j_user or "neo4j").replace("'", "")
    script = "\\n".join(GRAPH_OWNERSHIP_CYPHER)
    # Password stays in container env (same contract as Neo4j auth in compose).
    inner = (
        'PASS="${HC_NEO4J_PASSWORD:-${NEO4J_PASSWORD:-}}"; '
        'if [ -z "$PASS" ]; then echo "graph health: no password" >&2; exit 2; fi; '
        f"printf '%b\\n' '{script}' | "
        f"cypher-shell -u '{user}' -p \"$PASS\" --format plain"
    )
    result = docker.run(
        ["docker", "exec", neo4j_container, "sh", "-c", inner],
        timeout=DEFAULT_RUNTIME_POLICY.docker_command_timeout_seconds,
    )
    text = (result.stdout or "") + "\n" + (result.stderr or "")
    counts: dict[str, int] = {}
    pending: str | None = None
    for raw in text.splitlines():
        line = raw.strip().strip('"')
        if line in _COUNT_HEADERS:
            pending = line
        elif pending is not None and re.fullmatch(r"\d+", line):
            counts[pending] = int(line)
            pending = None
    missing = [name for name in _COUNT_HEADERS if name not in counts]
    if missing:
        raise RuntimeError(
            f"graph health: missing counts {missing} in cypher output: {text!r}"
        )
    return counts


def graph_metadata_object_count(
    neo4j_container: str,
    *,
    runner: DockerRunner | None = None,
    neo4j_user: str = "neo4j",
) -> int:
    """``MetadataObject`` node count (part of the ownership counts batch)."""
    return graph_ownership_counts(
        neo4j_container, runner=runner, neo4j_user=neo4j_user
    )["objects"]


def verify_index_health(
    *,
    published_src: Path,
    required_layers: Sequence[str],
    neo4j_container: str = "",
    docker: DockerRunner | None = None,
    min_index_files: int = 1,
    min_graph_objects: int = 1,
) -> list[str]:
    """Cheap publish gate: SQLite files count + Neo4j ownership store counts.

    Graph integrity follows ``graph_integrity.ownership_report``: an orphan share
    below ``ORPHAN_ALARM_PCT`` is fine (e.g. 28 enum-form procedures = 0.012%);
    ``partial`` / ``broken`` / no code layer block publish. Per-file content
    probes stay available via ``verify_indexes`` / ``CONTOUR_CONTENT_PROBES=1``.
    """
    layers = frozenset(required_layers)
    if "code_index" in layers:
        assert_code_index_nonempty(Path(published_src), min_files=min_index_files)
    if "graph" in layers:
        counts = graph_ownership_counts(neo4j_container, runner=docker)
        if counts["objects"] < int(min_graph_objects):
            raise RuntimeError(
                f"graph empty: MetadataObject count={counts['objects']}, "
                f"need >= {min_graph_objects}"
            )
        report = graph_ownership_report(
            counts["callables"],
            counts["modules"],
            counts["has_method"],
            counts["objects"],
        )
        if report["state"] != OWNERSHIP_OK:
            raise RuntimeError(
                f"graph ownership {report['state']}: callables="
                f"{report['callables']} modules={report['modules']} "
                f"has_method={report['has_method']} "
                f"without_owner={report['without_owner']} "
                f"({report['orphan_pct']}%, alarm at {ORPHAN_ALARM_PCT}%)"
            )
    return []


def _probe_call(call, *, warnings: list[str], label: str) -> bool:
    """Run a probe call. Exit-2 / ProbeInconclusive → warning, not night fail."""
    try:
        from contour.adapters import ProbeInconclusive
    except ImportError:  # pragma: no cover - adapters always present in package
        ProbeInconclusive = ()  # type: ignore[misc, assignment]
    try:
        call()
        return True
    except ProbeInconclusive as exc:
        warnings.append(f"{label}: inconclusive ({exc})")
        return False


def verify_indexes(
    samples: Samples,
    probes: IndexProbes,
    *,
    required_layers: Sequence[str] | None = None,
) -> list[str]:
    """Verify probes. Return human-readable warnings (never silent content skip).

    Confirmed mismatches still raise. Inconclusive samples (probe exit 2) become
    warnings so one odd path cannot discard a multi-hour index run.
    """
    layers = (
        frozenset(required_layers)
        if required_layers is not None
        else frozenset({"code_index", "graph"})
    )
    need_code = "code_index" in layers
    need_graph = "graph" in layers
    graph = getattr(probes, "graph", None)
    warnings: list[str] = []

    if samples.is_empty():
        if samples.integrity_unknown:
            raise RuntimeError(
                "empty diff with unknown integrity is not success"
            )
        _verify_empty_layer_status(probes, need_code=need_code, need_graph=need_graph)
        if need_code or need_graph:
            warnings.append(EMPTY_LAYER_SAMPLE_WARNING)
        return warnings

    code_checked = False
    graph_checked = False
    code_attempted = False
    graph_attempted = False

    if need_code and samples.bsl_paths:
        code_attempted = True
        many = getattr(probes.code_index, "check_bsl_many", None)
        if callable(many):
            if _probe_call(
                lambda: many(list(samples.bsl_paths)),
                warnings=warnings,
                label="code_index",
            ):
                code_checked = True
        else:
            for path in samples.bsl_paths:
                if _probe_call(
                    lambda p=path: probes.code_index.check_bsl(p),
                    warnings=warnings,
                    label=f"code_index:{path}",
                ):
                    code_checked = True
    if need_graph:
        if graph is None:
            raise RuntimeError("graph probe required for this database")
        graph_bsl = [
            path
            for path in samples.bsl_paths
            if getattr(graph, "check_bsl_cmd", None)
        ]
        if graph_bsl:
            graph_attempted = True
            many_bsl = getattr(graph, "check_bsl_many", None)
            if callable(many_bsl):
                if _probe_call(
                    lambda: many_bsl(list(graph_bsl)),
                    warnings=warnings,
                    label="graph:bsl",
                ):
                    graph_checked = True
            else:
                for path in graph_bsl:
                    if _probe_call(
                        lambda p=path: graph.check_bsl(p),
                        warnings=warnings,
                        label=f"graph:bsl:{path}",
                    ):
                        graph_checked = True
        xml_paths = [
            path for path in samples.xml_paths if is_probeable_metadata_xml(path)
        ]
        skipped_xml = len(samples.xml_paths) - len(xml_paths)
        if skipped_xml:
            warnings.append(
                f"graph: skipped {skipped_xml} nested xml sample(s) "
                "(prefer Kind/Name.xml)"
            )
        if xml_paths:
            graph_attempted = True
            many_xml = getattr(graph, "check_xml_many", None)
            if callable(many_xml):
                if _probe_call(
                    lambda: many_xml(list(xml_paths)),
                    warnings=warnings,
                    label="graph:xml",
                ):
                    graph_checked = True
            else:
                for path in xml_paths:
                    if _probe_call(
                        lambda p=path: graph.check_xml(p),
                        warnings=warnings,
                        label=f"graph:xml:{path}",
                    ):
                        graph_checked = True
    for path in samples.deletions:
        if path.endswith(".bsl"):
            if need_code:
                if _probe_call(
                    lambda p=path: probes.code_index.check_deletion(p),
                    warnings=warnings,
                    label=f"code_index:del:{path}",
                ):
                    code_checked = True
            if need_graph and graph is not None:
                if _probe_call(
                    lambda p=path: graph.check_deletion(p),
                    warnings=warnings,
                    label=f"graph:del:{path}",
                ):
                    graph_checked = True
        elif path.endswith(".xml"):
            if need_graph and graph is not None:
                if _probe_call(
                    lambda p=path: graph.check_deletion(p),
                    warnings=warnings,
                    label=f"graph:del:{path}",
                ):
                    graph_checked = True
        else:
            if need_code:
                if _probe_call(
                    lambda p=path: probes.code_index.check_deletion(p),
                    warnings=warnings,
                    label=f"code_index:del:{path}",
                ):
                    code_checked = True
            if need_graph and graph is not None:
                if _probe_call(
                    lambda p=path: graph.check_deletion(p),
                    warnings=warnings,
                    label=f"graph:del:{path}",
                ):
                    graph_checked = True

    # Missing suitable samples for a required layer is not silent success.
    if need_code and not code_checked:
        if code_attempted:
            warnings.append("code_index: samples inconclusive (not a hard fail)")
        elif probes.code_index.status != "ready":
            raise RuntimeError(
                f"code_index probe not ready ({probes.code_index.status}); "
                "no BSL samples were available to check"
            )
        elif samples.integrity_unknown:
            raise RuntimeError(f"code_index: {EMPTY_LAYER_SAMPLE_WARNING}")
        else:
            warnings.append(f"code_index: {EMPTY_LAYER_SAMPLE_WARNING}")
    if need_graph and not graph_checked:
        if graph is None:
            raise RuntimeError("graph probe required for this database")
        if graph_attempted:
            warnings.append("graph: samples inconclusive (not a hard fail)")
        elif graph.status != "ready":
            raise RuntimeError(
                f"graph probe not ready ({graph.status}); "
                "no Graph samples were available to check"
            )
        elif samples.integrity_unknown:
            raise RuntimeError(f"graph: {EMPTY_LAYER_SAMPLE_WARNING}")
        else:
            warnings.append(f"graph: {EMPTY_LAYER_SAMPLE_WARNING}")
    return warnings

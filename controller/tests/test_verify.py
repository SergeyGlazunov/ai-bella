from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from contour.db import init_db
from contour.verify import (
    Samples,
    sample_current_tree,
    sample_paths,
    verify_index_health,
    verify_indexes,
    verify_layers_at_revision,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@dataclass
class FakeProbe:
    status: str
    bsl_checked: list[str] = field(default_factory=list)
    xml_checked: list[str] = field(default_factory=list)
    deletions_checked: list[str] = field(default_factory=list)

    def check_bsl(self, path: str) -> None:
        self.bsl_checked.append(path)

    def check_xml(self, path: str) -> None:
        self.xml_checked.append(path)

    def check_deletion(self, path: str) -> None:
        self.deletions_checked.append(path)


@dataclass
class FakeProbes:
    code_index: FakeProbe
    graph: FakeProbe


def test_sample_paths_classifies_bsl_xml_and_deletion(tmp_path: Path):
    repo = _init_repo(tmp_path)
    (repo / "src" / "CommonModules").mkdir(parents=True)
    (repo / "src" / "CommonModules" / "Foo.bsl").write_text("// foo", encoding="utf-8")
    (repo / "src" / "Catalogs").mkdir(parents=True)
    (repo / "src" / "Catalogs" / "Items.xml").write_text("<Meta/>", encoding="utf-8")
    (repo / "src" / "removed.xml").write_text("<Old/>", encoding="utf-8")
    old_sha = _commit_all(repo, "initial")

    (repo / "src" / "CommonModules" / "Foo.bsl").write_text("// changed", encoding="utf-8")
    (repo / "src" / "Catalogs" / "Items.xml").write_text("<Meta updated/>", encoding="utf-8")
    (repo / "src" / "removed.xml").unlink()
    new_sha = _commit_all(repo, "second")

    samples = sample_paths(repo, old_sha, new_sha, workspace_subdir="src")

    assert samples.bsl_paths == ["CommonModules/Foo.bsl"]
    assert samples.xml_paths == ["Catalogs/Items.xml"]
    assert samples.deletions == ["removed.xml"]


def test_verify_bsl_deletion_also_checks_graph():
    samples = Samples(
        bsl_paths=[],
        xml_paths=[],
        deletions=["CommonModules/Gone/Ext/Module.bsl"],
    )
    code = FakeProbe(status="ready")
    graph = FakeProbe(status="ready")
    verify_indexes(samples, FakeProbes(code_index=code, graph=graph))
    assert code.deletions_checked == ["CommonModules/Gone/Ext/Module.bsl"]
    assert graph.deletions_checked == ["CommonModules/Gone/Ext/Module.bsl"]


def test_verify_indexes_empty_diff_with_integrity_unknown_raises():
    samples = Samples(
        bsl_paths=[],
        xml_paths=[],
        deletions=[],
        integrity_unknown=True,
    )
    probes = FakeProbes(
        code_index=FakeProbe(status="ready"),
        graph=FakeProbe(status="ready"),
    )

    with pytest.raises(RuntimeError, match="(?i)integrity|unknown|empty"):
        verify_indexes(samples, probes)


def test_verify_indexes_empty_diff_all_ready_ok_when_integrity_known():
    samples = Samples(
        bsl_paths=[],
        xml_paths=[],
        deletions=[],
        integrity_unknown=False,
    )
    probes = FakeProbes(
        code_index=FakeProbe(status="ready"),
        graph=FakeProbe(status="ready"),
    )

    verify_indexes(samples, probes)


def test_verify_indexes_empty_diff_not_ready_raises():
    samples = Samples(
        bsl_paths=[],
        xml_paths=[],
        deletions=[],
        integrity_unknown=False,
    )
    probes = FakeProbes(
        code_index=FakeProbe(status="ready"),
        graph=FakeProbe(status="not_ready"),
    )

    with pytest.raises(RuntimeError, match="(?i)ready|probe|graph"):
        verify_indexes(samples, probes)


def test_verify_indexes_dispatches_samples_to_probes():
    samples = Samples(
        bsl_paths=["a.bsl"],
        xml_paths=["Catalogs/Items.xml"],
        deletions=["Catalogs/Old.xml"],
        integrity_unknown=False,
    )
    code = FakeProbe(status="ready")
    graph = FakeProbe(status="ready")
    probes = FakeProbes(code_index=code, graph=graph)

    verify_indexes(samples, probes)

    assert code.bsl_checked == ["a.bsl"]
    assert graph.xml_checked == ["Catalogs/Items.xml"]
    assert graph.deletions_checked == ["Catalogs/Old.xml"]
    assert code.deletions_checked == []


def test_verify_indexes_routes_bsl_deletion_to_code_index():
    samples = Samples(
        bsl_paths=[],
        xml_paths=[],
        deletions=["src/Foo.bsl", "Catalogs/Items.xml"],
        integrity_unknown=False,
    )
    code = FakeProbe(status="ready")
    graph = FakeProbe(status="ready")
    verify_indexes(samples, FakeProbes(code_index=code, graph=graph))
    assert code.deletions_checked == ["src/Foo.bsl"]
    assert graph.deletions_checked == ["src/Foo.bsl", "Catalogs/Items.xml"]


def test_sample_current_tree_empty_unknown_fails(tmp_path: Path):
    repo = tmp_path / "empty-tree"
    repo.mkdir()
    samples = sample_current_tree(repo)
    assert samples.is_empty()
    assert samples.integrity_unknown is True
    probes = FakeProbes(
        code_index=FakeProbe(status="ready"),
        graph=FakeProbe(status="ready"),
    )
    with pytest.raises(RuntimeError, match="(?i)integrity|unknown|empty"):
        verify_indexes(samples, probes)


def test_sample_current_tree_separate_limits_keep_bsl(tmp_path: Path):
    repo = tmp_path / "mixed"
    (repo / "Catalogs").mkdir(parents=True)
    for i in range(32):
        (repo / "Catalogs" / f"A{i:03d}.xml").write_text("<x/>", encoding="utf-8")
    (repo / "ZModule.bsl").write_text("// z", encoding="utf-8")
    samples = sample_current_tree(
        repo, required_layers=("code_index", "graph"), limit=32
    )
    assert "ZModule.bsl" in samples.bsl_paths
    assert len(samples.xml_paths) == 16
    assert all(p.startswith("Catalogs/") for p in samples.xml_paths)


def test_sample_current_tree_code_index_only_ignores_xml_quota(tmp_path: Path):
    repo = tmp_path / "opl"
    (repo / "Catalogs").mkdir(parents=True)
    for i in range(40):
        (repo / "Catalogs" / f"A{i:03d}.xml").write_text("<x/>", encoding="utf-8")
    (repo / "ZModule.bsl").write_text("// z", encoding="utf-8")
    samples = sample_current_tree(
        repo, required_layers=("code_index",), limit=32
    )
    assert samples.bsl_paths == ["ZModule.bsl"]
    assert samples.xml_paths == []


def test_sample_current_tree_skips_nested_xml(tmp_path: Path):
    from contour.verify import is_probeable_metadata_xml

    assert is_probeable_metadata_xml("Catalogs/Items.xml")
    assert not is_probeable_metadata_xml("Catalogs/Items/Forms/Form.xml")
    repo = tmp_path / "nest"
    (repo / "Catalogs" / "Items" / "Forms").mkdir(parents=True)
    (repo / "Catalogs" / "Items" / "Forms" / "Form.xml").write_text("<f/>", encoding="utf-8")
    (repo / "Catalogs" / "Items.xml").write_text("<c/>", encoding="utf-8")
    (repo / "CommonModules" / "Foo.bsl").parent.mkdir(parents=True, exist_ok=True)
    (repo / "CommonModules" / "Foo.bsl").write_text("// x", encoding="utf-8")
    samples = sample_current_tree(repo, required_layers=("code_index", "graph"), limit=8)
    assert samples.xml_paths == ["Catalogs/Items.xml"]


def test_verify_indexes_inconclusive_is_warning_not_raise():
    from contour.adapters import ProbeInconclusive

    samples = Samples(
        bsl_paths=["CommonModules/Foo.bsl"],
        xml_paths=["Catalogs/Items.xml"],
        deletions=[],
    )

    class Flaky(FakeProbe):
        def check_bsl(self, path: str) -> None:
            raise ProbeInconclusive("rc=2")

        def check_xml(self, path: str) -> None:
            raise ProbeInconclusive("rc=2")

    code = Flaky(status="ready")
    graph = Flaky(status="ready")
    warnings = verify_indexes(samples, FakeProbes(code_index=code, graph=graph))
    assert any("inconclusive" in w for w in warnings)


def test_sample_current_tree_prefers_typical_roots_but_keeps_other_bsl(
    tmp_path: Path,
):
    repo = tmp_path / "pref"
    repo.mkdir()
    (repo / "AccumulationRegisters" / "Qty" / "Ext").mkdir(parents=True)
    (repo / "AccumulationRegisters" / "Qty" / "Ext" / "RecordSetModule.bsl").write_text(
        "// reg", encoding="utf-8"
    )
    (repo / "CommonModules").mkdir()
    (repo / "CommonModules" / "Foo.bsl").write_text("// foo", encoding="utf-8")
    samples = sample_current_tree(
        repo, required_layers=("code_index",), bsl_limit=1
    )
    assert samples.bsl_paths == ["CommonModules/Foo.bsl"]

    samples_fallback = sample_current_tree(
        repo / "AccumulationRegisters",
        required_layers=("code_index",),
        bsl_limit=2,
    )
    assert samples_fallback.bsl_paths == ["Qty/Ext/RecordSetModule.bsl"]


def test_verify_indexes_xml_only_uses_empty_code_contract():
    samples = Samples(
        bsl_paths=[],
        xml_paths=["Catalogs/Items.xml"],
        deletions=[],
        integrity_unknown=False,
    )
    code = FakeProbe(status="not_ready")
    graph = FakeProbe(status="ready")
    with pytest.raises(RuntimeError, match="(?i)code_index|no BSL"):
        verify_indexes(
            samples,
            FakeProbes(code_index=code, graph=graph),
            required_layers=("code_index", "graph"),
        )
    assert code.bsl_checked == []
    assert graph.xml_checked == ["Catalogs/Items.xml"]


def test_verify_layers_at_revision_requires_ready_layers(tmp_path: Path):
    conn = init_db(str(tmp_path / "state.db"))
    conn.execute(
        """
        INSERT INTO layer_state (
          database, layer, status, applied_revision, storage_id,
          indexer_version, updated_at
        ) VALUES ('ubd', 'code_index', 'ready', 'r1', 's', 'i', 't')
        """
    )
    conn.commit()
    with pytest.raises(RuntimeError, match="graph"):
        verify_layers_at_revision(conn, "ubd", "r1", ("code_index", "graph"))
    conn.execute(
        """
        INSERT INTO layer_state (
          database, layer, status, applied_revision, storage_id,
          indexer_version, updated_at
        ) VALUES ('ubd', 'graph', 'ready', 'r1', 's', 'i', 't')
        """
    )
    conn.commit()
    verify_layers_at_revision(conn, "ubd", "r1", ("code_index", "graph"))


def test_verify_index_health_code_index_only(tmp_path: Path):
    src = tmp_path / "src"
    db = src / ".code-index"
    db.mkdir(parents=True)
    index = db / "index.db"
    import sqlite3

    conn = sqlite3.connect(index)
    conn.execute("CREATE TABLE files (path TEXT)")
    conn.execute("INSERT INTO files VALUES ('a.bsl')")
    conn.commit()
    conn.close()
    assert verify_index_health(
        published_src=src,
        required_layers=["code_index"],
    ) == []


class _CountsDocker:
    """cypher-shell --format plain output for the four ownership counts."""

    def __init__(self, *, objects: int, modules: int, callables: int, has_method: int):
        self.calls: list[list[str]] = []
        self._out = (
            f"objects\n{objects}\nmodules\n{modules}\n"
            f"callables\n{callables}\nhas_method\n{has_method}\n"
        )

    def run(self, cmd, *, timeout=None, env=None):
        self.calls.append(list(cmd))
        return type("R", (), {"stdout": self._out, "stderr": "", "returncode": 0})()


def test_verify_index_health_graph_count(tmp_path: Path):
    docker = _CountsDocker(objects=42, modules=10, callables=100, has_method=100)
    assert (
        verify_index_health(
            published_src=tmp_path,
            required_layers=["graph"],
            neo4j_container="neo4j-test",
            docker=docker,
        )
        == []
    )
    joined = " ".join(docker.calls[0])
    assert "MATCH (n:MetadataObject)" in joined
    assert "HAS_METHOD" in joined


def test_verify_graph_uses_ownership_report_threshold(tmp_path: Path):
    # (a) 28 orphan procedures of 240000 = 0.012% < 1.0% -> ok.
    ok = _CountsDocker(
        objects=50000, modules=14000, callables=240000, has_method=239972
    )
    assert (
        verify_index_health(
            published_src=tmp_path,
            required_layers=["graph"],
            neo4j_container="neo4j-test",
            docker=ok,
        )
        == []
    )
    # (b) HAS_METHOD collapsed -> broken/partial, publish must be blocked.
    bad = _CountsDocker(
        objects=50000, modules=14000, callables=240000, has_method=10000
    )
    with pytest.raises(RuntimeError, match="ownership"):
        verify_index_health(
            published_src=tmp_path,
            required_layers=["graph"],
            neo4j_container="neo4j-test",
            docker=bad,
        )
    # (c) no ownership edges at all -> broken.
    broken = _CountsDocker(objects=5, modules=0, callables=100, has_method=0)
    with pytest.raises(RuntimeError, match="ownership broken"):
        verify_index_health(
            published_src=tmp_path,
            required_layers=["graph"],
            neo4j_container="neo4j-test",
            docker=broken,
        )


def test_ownership_contract_matches_graph_integrity():
    import importlib.util

    mod_path = (
        Path(__file__).resolve().parents[2]
        / "compose"
        / "mcp_for_1c"
        / "1c-mcp-suite"
        / "graph_integrity.py"
    )
    if not mod_path.is_file():  # pragma: no cover - vendor tree absent
        pytest.skip("graph_integrity.py not present")
    spec = importlib.util.spec_from_file_location("_graph_integrity", mod_path)
    gi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gi)
    from contour import verify

    assert verify.ORPHAN_ALARM_PCT == gi.ORPHAN_ALARM_PCT
    assert "count(r)" in gi.HAS_METHOD_COUNT_CYPHER
    assert gi.HAS_METHOD_COUNT_CYPHER.split(" AS ")[0] in verify.HAS_METHOD_COUNT_CYPHER
    for args in [
        (240000, 14000, 239972, 1),
        (240000, 14000, 10000, 1),
        (100, 0, 0, 5),
        (0, 0, 0, 5),
        (0, 0, 0, 0),
        (1000, 10, 990, 5),
    ]:
        assert (
            verify.graph_ownership_report(*args)["state"]
            == gi.ownership_report(*args)["state"]
        )


def test_verify_index_health_graph_empty_raises(tmp_path: Path):
    class FakeDocker(_CountsDocker):
        def __init__(self):
            super().__init__(objects=0, modules=0, callables=0, has_method=0)

    with pytest.raises(RuntimeError, match="graph empty"):
        verify_index_health(
            published_src=tmp_path,
            required_layers=["graph"],
            neo4j_container="neo4j-test",
            docker=FakeDocker(),
        )

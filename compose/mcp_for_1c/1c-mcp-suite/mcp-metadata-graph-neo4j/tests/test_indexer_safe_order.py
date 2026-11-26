"""A3 (Release 1, Stage 1): безопасный порядок FULL в indexer.py.

Тяжёлые фазы (XML-граф, разбор BSL, резолв) считаются в памяти; Neo4j
трогается только в короткой финальной фазе записи:

  clear_metadata_layer -> write_graph -> clear_code_layer -> write_code_graph
  -> relations_snapshot_write -> fingerprint_write -> _seed_partial_state

Если резолв упал или оборван, ни один clear_* вызван быть не должен —
в Neo4j остаётся вчерашний целый граф (E3).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import indexer
from graph_integrity import ownership_report


class FakeNeo:
    def __init__(self, *a, **kw):
        pass

    def wait(self, timeout=120.0):
        return None

    def rows(self, cypher, parameters=None):
        raise AssertionError(
            f"FULL не должен читать Neo4j для резолва: {cypher[:60]}")

    def query(self, cypher, parameters=None):
        raise AssertionError("прямой query в тесте не ожидается")


GRAPH = {
    "meta_nodes": [{"id": "Catalog.Товары", "name": "Товары",
                    "kind_eng": "Catalog", "properties": {}}],
    "attr_nodes": [], "ts_nodes": [], "edges": [],
    "unresolved": {},
    "stats": {"meta_objects": 1, "attributes": 0, "tabular_sections": 0,
              "forms": 0, "enum_values": 0, "type_nodes": 0,
              "edges_total": 0, "unresolved_refs": 0},
}

CODE_GRAPH = {
    "stats": {"module_nodes": 1, "callable_nodes": 1, "parameter_nodes": 0,
              "callsite_nodes": 0, "type_nodes": 0, "edges_total": 0,
              "resolved": 0, "unresolved": 0, "skipped": 0,
              "reason_counts": {}, "inferred_types": 0,
              "fixpoint_iterations": 1},
}


def _fake_index():
    return SimpleNamespace(common_modules=set(), callable_ids=set(),
                           metadata_full_set=set())


class Harness:
    def __init__(self, monkeypatch, tmp_path):
        self.events: list[str] = []
        self.src = tmp_path
        (tmp_path / "Configuration.xml").write_text("<x/>", encoding="utf-8")
        self.build_call_graph_error: Exception | None = None
        self.index_source: str | None = None
        mp = monkeypatch
        ev = self.events

        for var in ("METADATA_FORCE_REINDEX", "METADATA_FORCE_XML",
                    "METADATA_FORCE_BSL", "METADATA_SKIP_BSL"):
            mp.delenv(var, raising=False)
        mp.setenv("METADATA_SRC_DIR", str(tmp_path))
        mp.setenv("METADATA_FORCE_REINDEX", "true")

        mp.setattr(indexer, "Neo4j", FakeNeo)
        mp.setattr(indexer, "fingerprint_workspace_multi", lambda *a, **kw: (
            {".xml": "xml-new", ".bsl": "bsl-new"},
            {"mode": "stat", "files": 2, "by_suffix": {".xml": 1, ".bsl": 1},
             "bytes": 10, "elapsed_sec": 0.01, "newest_mtime": 0}))
        mp.setattr(indexer, "fingerprint_get_meta",
                   lambda neo, kind: {"value": kind, "mode": "stat"})
        mp.setattr(indexer, "fingerprint_matches",
                   lambda old, new, mode: (False, "изменился"))
        mp.setattr(indexer, "check_ownership",
                   lambda neo: ownership_report(1, 1, 1, objects=1))

        mp.setattr(indexer, "walk_workspace",
                   lambda src, tally=None: ev.append("walk_xml") or ["obj"])
        mp.setattr(indexer, "build_graph",
                   lambda objects: ev.append("build_graph") or GRAPH)
        mp.setattr(indexer, "walk_workspace_bsl",
                   lambda src, modules_info=None, tally=None:
                   ev.append("walk_bsl") or [])
        mp.setattr(indexer, "build_index_from_graph",
                   lambda graph, modules: ev.append("index_from_graph")
                   or _fake_index())
        mp.setattr(indexer, "build_index_from_neo4j",
                   lambda neo, modules: ev.append("index_from_neo4j")
                   or _fake_index())

        def fake_build_call_graph(modules, index, *a, **kw):
            ev.append("build_call_graph:start")
            if self.build_call_graph_error is not None:
                raise self.build_call_graph_error
            ev.append("build_call_graph:done")
            return CODE_GRAPH

        mp.setattr(indexer, "build_call_graph", fake_build_call_graph)

        mp.setattr(indexer, "clear_metadata_layer",
                   lambda neo: ev.append("clear_metadata_layer")
                   or {"deleted_nodes": 0})
        mp.setattr(indexer, "write_graph",
                   lambda neo, graph, config_name=None:
                   ev.append("write_graph")
                   or {"nodes_written": {}, "edges_written": {}})
        mp.setattr(indexer, "clear_code_layer",
                   lambda neo: ev.append("clear_code_layer")
                   or {"deleted_nodes": 0})
        mp.setattr(indexer, "write_code_graph",
                   lambda neo, cg: ev.append("write_code_graph")
                   or {"nodes_written": {}, "edges_written": {}})
        mp.setattr(indexer, "relations_snapshot_write",
                   lambda neo: ev.append("relations_snapshot_write")
                   or {"CALLS": 1})
        mp.setattr(indexer, "fingerprint_write",
                   lambda neo, value, kind="metadata_xml", mode="stat":
                   ev.append(f"fingerprint_write:{kind}"))
        mp.setattr(indexer, "scan_workspace",
                   lambda root, **kw: ({"_root": "h"}, {"mode": "stat"}))
        mp.setattr(indexer, "write_stored",
                   lambda neo, digests, chunk_size=5000:
                   ev.append("seed_partial_state") or {"chunks": 1})


@pytest.fixture
def h(monkeypatch, tmp_path):
    return Harness(monkeypatch, tmp_path)


WRITES = ("clear_metadata_layer", "write_graph", "clear_code_layer",
          "write_code_graph")


def test_full_reindex_computes_call_graph_before_clearing_neo4j(h):
    rc = indexer.main()

    assert rc == 0
    ev = h.events
    done = ev.index("build_call_graph:done")
    first_clear = ev.index("clear_metadata_layer")
    assert done < first_clear, ev
    # Фаза 1 и фаза 2 целиком считаются до первой записи в Neo4j.
    for step in ("walk_xml", "build_graph", "walk_bsl", "index_from_graph"):
        assert ev.index(step) < first_clear, (step, ev)
    # Индекс резолвера — из графа в памяти, не из Neo4j.
    assert "index_from_neo4j" not in ev


def test_full_reindex_neo4j_write_window_order(h):
    assert indexer.main() == 0
    ev = h.events
    tail = [e for e in ev[ev.index("clear_metadata_layer"):]]
    assert tail == [
        "clear_metadata_layer", "write_graph",
        "clear_code_layer", "write_code_graph",
        "relations_snapshot_write",
        "fingerprint_write:bsl_source", "fingerprint_write:metadata_xml",
        "seed_partial_state",
    ]


def test_exception_in_build_call_graph_never_touches_neo4j(h):
    h.build_call_graph_error = MemoryError("boom")

    with pytest.raises(MemoryError):
        indexer.main()

    for w in WRITES:
        assert w not in h.events, h.events
    assert "clear_metadata_layer" not in h.events
    assert "clear_code_layer" not in h.events
    assert not any(e.startswith("fingerprint_write") for e in h.events)


def test_resolve_timeout_in_full_never_touches_neo4j(h):
    from bsl_resolver import ResolveTimeout
    h.build_call_graph_error = ResolveTimeout("iter1")

    with pytest.raises(ResolveTimeout):
        indexer.main()

    assert not [e for e in h.events if e in WRITES]


def test_bsl_only_computes_call_graph_before_clear_code_layer(h, monkeypatch):
    monkeypatch.delenv("METADATA_FORCE_REINDEX")
    monkeypatch.setenv("METADATA_FORCE_BSL", "true")
    monkeypatch.setattr(
        indexer, "fingerprint_matches",
        lambda old, new, mode: (True, "совпал"))

    class BslNeo(FakeNeo):
        def rows(self, cypher, parameters=None):
            h.events.append("neo_rows")
            if "count(m) AS n" in cypher:
                return [{"n": 5}]
            return []

    monkeypatch.setattr(indexer, "Neo4j", BslNeo)

    assert indexer.main() == 0
    ev = h.events
    assert "clear_metadata_layer" not in ev and "write_graph" not in ev
    assert "index_from_neo4j" in ev
    assert ev.index("build_call_graph:done") < ev.index("clear_code_layer")
    assert ev.index("walk_bsl") < ev.index("clear_code_layer")


def test_bsl_only_failure_in_build_call_graph_keeps_code_layer(h, monkeypatch):
    monkeypatch.delenv("METADATA_FORCE_REINDEX")
    monkeypatch.setenv("METADATA_FORCE_BSL", "true")
    monkeypatch.setattr(
        indexer, "fingerprint_matches",
        lambda old, new, mode: (True, "совпал"))

    class BslNeo(FakeNeo):
        def rows(self, cypher, parameters=None):
            return [{"n": 5}] if "count(m) AS n" in cypher else []

    monkeypatch.setattr(indexer, "Neo4j", BslNeo)
    h.build_call_graph_error = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        indexer.main()

    assert "clear_code_layer" not in h.events

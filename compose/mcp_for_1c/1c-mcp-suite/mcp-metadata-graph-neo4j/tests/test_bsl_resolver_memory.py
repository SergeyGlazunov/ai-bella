"""A1/A2 (Release 1, Stage 1): память и бюджет времени в фикс-пойнте резолва.

Без Neo4j. Проверяется структура цикла `build_call_graph`, а не арифметика
резолва: к началу итерации k+1 результат итерации k обязан быть сброшен
(иначе 781 тыс. callsite + ~2 млн рёбер лежат в RAM дважды — инцидент
2026-11-26), а `max_seconds` обязан срабатывать ВНУТРИ прохода.
"""
from __future__ import annotations

import pytest

import bsl_resolver
from bsl_parser import ParsedModule, ParsedProcedure
from bsl_resolver import build_call_graph, build_index_from_modules


def _func(name: str, body: str) -> ParsedProcedure:
    return ParsedProcedure(
        name=name, kind="Function", is_export=False, directive="",
        parameters=[], body_text=body, body_text_raw=body,
        line_start=1, line_end=3,
    )


def _modules(n_procs: int = 6) -> list[ParsedModule]:
    # Функции возвращают типизируемое выражение -> return_facts -> реестр
    # растёт на итерации 1 -> фикс-пойнт обязан сделать итерацию 2.
    procs = [
        _func(f"Ф{i}", "Возврат Справочники.Товары.СоздатьЭлемент();")
        for i in range(n_procs)
    ]
    return [ParsedModule(
        module_id="Catalog.Товары.ObjectModule", module_kind="ObjectModule",
        parent_metadata_id="Catalog.Товары", source_path="",
        is_server=True, is_client=False, procedures=procs,
    )]


def _index(mods):
    return build_index_from_modules(
        mods, metadata_objects={"Товары": "Catalog.Товары"})


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_resolve_pass_clears_previous_pass_result_before_next_iteration():
    mods = _modules()
    seen: list[tuple[int, object]] = []

    def hook(iteration: int, held_pass_result) -> None:
        seen.append((iteration, held_pass_result))

    cg = build_call_graph(mods, _index(mods), max_iterations=5,
                          on_iteration_start=hook)

    assert cg["stats"]["fixpoint_iterations"] >= 2, "нужна итерация 2"
    by_iter = dict(seen)
    assert by_iter[1] is None
    # Главное: при входе в итерацию 2 результат итерации 1 уже сброшен.
    assert by_iter[2] is None
    # А итоговый результат при этом не потерян.
    assert cg["stats"]["callable_nodes"] == 6


def test_resolve_pass_respects_max_seconds_inside_iteration(monkeypatch):
    mods = _modules(n_procs=6)
    clock = FakeClock()
    monkeypatch.setattr(bsl_resolver, "_monotonic", clock)
    monkeypatch.setattr(bsl_resolver, "_DEADLINE_CHECK_EVERY", 1)

    iter_of_call: list[int] = []
    current = {"iter": 0}
    real_infer = bsl_resolver.infer_local_types

    def counting_infer(*a, **kw):
        iter_of_call.append(current["iter"])
        return real_infer(*a, **kw)

    monkeypatch.setattr(bsl_resolver, "infer_local_types", counting_infer)

    def hook(iteration: int, _held) -> None:
        current["iter"] = iteration
        if iteration == 2:
            clock.t = 1000.0  # бюджет 0.01 с давно вышел

    cg = build_call_graph(mods, _index(mods), max_iterations=5,
                          max_seconds=0.01, on_iteration_start=hook)

    # Итерация 1 пройдена целиком, итерация 2 оборвана, не обойдя список.
    assert iter_of_call.count(1) == 6
    assert iter_of_call.count(2) < 6
    # Вернулся завершённый результат итерации 1 (а не пустой/частичный).
    assert cg["stats"]["fixpoint_iterations"] == 1
    assert cg["stats"]["resolve_timed_out"] is True
    assert cg["stats"]["callable_nodes"] == 6
    assert "max_seconds" in cg["stats"]["fixpoint_stop_reason"]


def test_max_seconds_expired_on_iteration_1_raises_explicit_timeout(monkeypatch):
    mods = _modules()
    clock = FakeClock()
    monkeypatch.setattr(bsl_resolver, "_monotonic", clock)
    monkeypatch.setattr(bsl_resolver, "_DEADLINE_CHECK_EVERY", 1)

    def hook(iteration: int, _held) -> None:
        clock.t = 1000.0

    with pytest.raises(bsl_resolver.ResolveTimeout):
        build_call_graph(mods, _index(mods), max_seconds=0.01,
                         on_iteration_start=hook)


def test_max_seconds_from_env(monkeypatch):
    mods = _modules()
    clock = FakeClock()
    monkeypatch.setattr(bsl_resolver, "_monotonic", clock)
    monkeypatch.setattr(bsl_resolver, "_DEADLINE_CHECK_EVERY", 1)
    monkeypatch.setenv("METADATA_RESOLVE_MAX_SECONDS", "0.5")

    def hook(iteration: int, _held) -> None:
        clock.t = 1000.0

    with pytest.raises(bsl_resolver.ResolveTimeout):
        build_call_graph(mods, _index(mods), on_iteration_start=hook)


def test_no_budget_means_no_spill_and_normal_result(monkeypatch):
    monkeypatch.delenv("METADATA_RESOLVE_MAX_SECONDS", raising=False)
    mods = _modules()
    cg = build_call_graph(mods, _index(mods), max_iterations=3)
    assert cg["stats"]["resolve_timed_out"] is False


def test_build_index_from_graph_matches_neo4j_variant():
    """Индекс из результата build_graph == индекс, читаемый из Neo4j."""
    import json

    graph = {
        "meta_nodes": [
            {"id": "CommonModule.Общий", "name": "Общий",
             "kind_eng": "CommonModule",
             "properties": {"Server": True, "ClientManagedApplication": True}},
            {"id": "Catalog.Товары", "name": "Товары", "kind_eng": "Catalog",
             "properties": {}},
            {"id": "Document.Заказ", "name": "Заказ", "kind_eng": "Document",
             "properties": {}},
        ],
        "attr_nodes": [
            {"id": "Catalog.Товары.Attr.Артикул", "name": "Артикул",
             "parent": "Catalog.Товары"},
            {"id": "Catalog.Товары.TS.Цены.Attr.Цена", "name": "Цена",
             "parent": "Catalog.Товары.TS.Цены"},
        ],
        "ts_nodes": [
            {"id": "Catalog.Товары.TS.Цены", "name": "Цены",
             "parent": "Catalog.Товары"},
        ],
        "edges": [
            {"rel": "HAS_ATTRIBUTE", "src": "Catalog.Товары",
             "dst": "Catalog.Товары.Attr.Артикул", "props": {}},
            {"rel": "HAS_TABULAR_SECTION", "src": "Catalog.Товары",
             "dst": "Catalog.Товары.TS.Цены", "props": {}},
            {"rel": "HAS_ATTRIBUTE", "src": "Catalog.Товары.TS.Цены",
             "dst": "Catalog.Товары.TS.Цены.Attr.Цена", "props": {}},
        ],
    }
    mods = _modules(2)

    class FakeNeo:
        def rows(self, cypher, parameters=None):
            if "CommonModule" in cypher and "properties_json" in cypher:
                return [{"id": "CommonModule.Общий",
                         "props": json.dumps(
                             graph["meta_nodes"][0]["properties"])}]
            if "kind_eng IN" in cypher:
                kinds = set(parameters["kinds"])
                return [{"id": n["id"], "name": n["name"],
                         "kind": n["kind_eng"]}
                        for n in graph["meta_nodes"] if n["kind_eng"] in kinds]
            if "HAS_ATTRIBUTE|HAS_TABULAR_SECTION" in cypher:
                return [{"id": "Catalog.Товары",
                         "names": ["Артикул", "Цены"]}]
            raise AssertionError(cypher)

    via_neo = bsl_resolver.build_index_from_neo4j(FakeNeo(), mods)
    via_graph = bsl_resolver.build_index_from_graph(graph, mods)

    assert via_graph.common_modules == via_neo.common_modules
    assert via_graph.callable_ids == via_neo.callable_ids
    assert via_graph.metadata_objects == via_neo.metadata_objects
    assert via_graph.metadata_full_set == via_neo.metadata_full_set
    assert via_graph.common_module_props == via_neo.common_module_props
    assert via_graph.object_attributes == via_neo.object_attributes

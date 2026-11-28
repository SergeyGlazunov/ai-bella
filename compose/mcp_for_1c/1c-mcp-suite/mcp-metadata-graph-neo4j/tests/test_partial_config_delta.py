"""Релиз 2 (C1–C4): opt-in инкрементальная обработка Configuration.xml.

Флаг `METADATA_PARTIAL_CONFIG_XML` (по умолчанию выключен). Выключен —
поведение прежнее: любая правка корневых файлов → `full_reindex_reason`
→ `apply_changes` выходит с кодом 3. Включён — Configuration.xml
раскладывается на (a) множество ChildObjects и (б) хеш остальных корневых
свойств; инкрементально обрабатывается только дельта (a) при неизменных (б),
неизменных прочих корневых *.xml и числе затронутых владельцев ≤ max_partial.

Всё офлайн: Neo4j подменяется FakeNeo.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import apply_changes
import partial_fingerprint as pf
from partial_fingerprint import ROOT_KEY, build_plan, scan_workspace

NS = ('xmlns="http://v8.1c.ru/8.3/MDClasses" '
      'xmlns:xr="http://v8.1c.ru/8.3/xcf/readable"')


def _cfg_xml(children, compat="Version8_3_20", language="Русский") -> str:
    kids = "\n".join(f"      <{k}>{n}</{k}>" for k, n in children)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {NS}>
  <Configuration uuid="11111111-2222-3333-4444-555555555555">
    <InternalInfo><xr:ContainedObject><xr:ClassId>a</xr:ClassId></xr:ContainedObject></InternalInfo>
    <Properties>
      <Name>Тест</Name>
      <CompatibilityMode>{compat}</CompatibilityMode>
      <DefaultLanguage>Language.{language}</DefaultLanguage>
    </Properties>
    <ChildObjects>
{kids}
    </ChildObjects>
  </Configuration>
</MetaDataObject>
"""


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _object_xml(root: Path, kind_dir: str, name: str, body: str = "x") -> None:
    _write(root, f"{kind_dir}/{name}.xml", f"<MetaDataObject>{name}{body}</MetaDataObject>")


def _make_ws(root: Path, children=(("Catalog", "A"), ("CommonModule", "Old")),
             dump="v1", **cfg) -> None:
    _write(root, "Configuration.xml", _cfg_xml(children, **cfg))
    _write(root, "ConfigDumpInfo.xml", f"<ConfigDumpInfo>{dump}</ConfigDumpInfo>")
    for kind, name in children:
        d = {"Catalog": "Catalogs", "CommonModule": "CommonModules"}[kind]
        _object_xml(root, d, name)
        if kind == "CommonModule":
            _write(root, f"CommonModules/{name}/Ext/Module.bsl", "Процедура П()\nКонецПроцедуры")


def _scan(root: Path, flag=True):
    return scan_workspace(root, config_xml=flag)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("METADATA_PARTIAL_CONFIG_XML", raising=False)


# ─── C1 ──────────────────────────────────────────────────────────────────


def test_default_flag_off_preserves_exit3_on_configuration_xml(tmp_path, monkeypatch):
    """C1: флаг выключен → поведение 1:1 как раньше, в т.ч. exit 3."""
    old, new = tmp_path / "old", tmp_path / "new"
    _make_ws(old)
    _make_ws(new, children=(("Catalog", "A"), ("CommonModule", "Old"), ("Catalog", "B")))
    cur_old, meta_old = scan_workspace(old)
    cur_new, meta_new = scan_workspace(new)
    # Без флага снимок вообще не считается и не пишется.
    assert "config_snapshot" not in meta_new

    plan = build_plan(cur_new, cur_old, max_partial=300)
    assert plan.full_reindex_reason == "изменились корневые файлы конфигурации"

    # Даже если снимки подсунуть — без флага они игнорируются.
    _, m_on_old = scan_workspace(old, config_xml=True)
    _, m_on_new = scan_workspace(new, config_xml=True)
    plan = build_plan(cur_new, cur_old, max_partial=300,
                      current_config=m_on_new["config_snapshot"],
                      stored_config=m_on_old["config_snapshot"])
    assert plan.full_reindex_reason

    # И сам скрипт: exit 3 без обращения к upsert.
    fake = _FakeNeo(cur_old, meta_old.get("config_snapshot"))
    code = _run_main(monkeypatch, new, fake)
    assert code == 3
    assert fake.upserts == []
    assert fake.config_written is None


# ─── C2 ──────────────────────────────────────────────────────────────────


def test_flag_on_handles_allowlisted_child_objects_and_config_dump_info(tmp_path):
    """C2: флаг включён → дельта ChildObjects + ConfigDumpInfo без FULL."""
    old, new = tmp_path / "old", tmp_path / "new"
    _make_ws(old)
    # new: добавлен Catalog B, удалён CommonModule Old, ConfigDumpInfo другой.
    _make_ws(new, children=(("Catalog", "A"), ("Catalog", "B")), dump="v2")
    cur_old, m_old = _scan(old)
    cur_new, m_new = _scan(new)
    assert cur_old[ROOT_KEY] != cur_new[ROOT_KEY]

    plan = build_plan(cur_new, cur_old, max_partial=300,
                      current_config=m_new["config_snapshot"],
                      stored_config=m_old["config_snapshot"],
                      partial_config_xml=True)
    assert plan.full_reindex_reason is None, plan.full_reindex_reason
    assert "Catalog.B" in plan.added
    assert "CommonModule.Old" in plan.removed
    assert ROOT_KEY not in plan.touched
    assert plan.config_delta == {"added": ["Catalog.B"], "removed": ["CommonModule.Old"]}

    # ConfigDumpInfo один, без реальных владельцев → тоже не FULL.
    only_dump = tmp_path / "only_dump"
    _make_ws(only_dump, dump="v9")
    cur_d, m_d = _scan(only_dump)
    plan = build_plan(cur_d, cur_old, max_partial=300,
                      current_config=m_d["config_snapshot"],
                      stored_config=m_old["config_snapshot"],
                      partial_config_xml=True)
    assert plan.full_reindex_reason is None
    assert plan.total == 0

    # Флаг из env тоже работает (partial_config_xml=None → env).
    import os
    os.environ["METADATA_PARTIAL_CONFIG_XML"] = "true"
    try:
        plan = build_plan(cur_new, cur_old, max_partial=300,
                          current_config=m_new["config_snapshot"],
                          stored_config=m_old["config_snapshot"])
        assert plan.full_reindex_reason is None
    finally:
        del os.environ["METADATA_PARTIAL_CONFIG_XML"]


# ─── C3 ──────────────────────────────────────────────────────────────────


def test_flag_on_forces_full_on_disallowed_root_edit_or_max_partial_or_no_state(tmp_path):
    """C3: правка свойств корня / неизвестный корневой XML / > max_partial /
    нет сохранённого снимка / нет текущего снимка → FULL (exit 3)."""
    base = tmp_path / "base"
    _make_ws(base)
    cur_old, m_old = _scan(base)
    snap_old = m_old["config_snapshot"]

    def plan_for(name, mutate, *, max_partial=300, stored_snap=snap_old,
                 stored=cur_old, drop_current_snap=False):
        ws = tmp_path / name
        _make_ws(ws)
        mutate(ws)
        cur, m = _scan(ws)
        return build_plan(cur, stored, max_partial=max_partial,
                          current_config=None if drop_current_snap else m["config_snapshot"],
                          stored_config=stored_snap, partial_config_xml=True)

    def add_child(ws):
        _write(ws, "Configuration.xml",
               _cfg_xml((("Catalog", "A"), ("CommonModule", "Old"), ("Catalog", "B"))))
        _object_xml(ws, "Catalogs", "B")

    def add_two_children(ws):
        _write(ws, "Configuration.xml", _cfg_xml(
            (("Catalog", "A"), ("CommonModule", "Old"), ("Catalog", "B"), ("Catalog", "C"))))
        _object_xml(ws, "Catalogs", "B")
        _object_xml(ws, "Catalogs", "C")

    cases = {
        "root_property_compat": plan_for(
            "p1", lambda ws: _write(ws, "Configuration.xml", _cfg_xml(
                (("Catalog", "A"), ("CommonModule", "Old")), compat="Version8_3_24"))),
        "root_property_language": plan_for(
            "p2", lambda ws: _write(ws, "Configuration.xml", _cfg_xml(
                (("Catalog", "A"), ("CommonModule", "Old")), language="English"))),
        "unknown_root_xml_added": plan_for(
            "p3", lambda ws: _write(ws, "Foo.xml", "<Foo/>")),
        "unknown_root_xml_with_valid_child_delta": plan_for(
            "p4", lambda ws: (add_child(ws), _write(ws, "Foo.xml", "<Foo/>"))),
        "max_partial_exceeded": plan_for("p5", add_two_children, max_partial=1),
        "no_stored_snapshot": plan_for("p6", add_child, stored_snap=None),
        "no_current_snapshot": plan_for("p7", add_child, drop_current_snap=True),
        "no_stored_state": plan_for("p8", add_child, stored={}),
    }
    for label, plan in cases.items():
        assert plan.full_reindex_reason, f"{label}: ожидали FULL"

    # Контроль: тот же add_child в пределах порога — инкрементально.
    ok = plan_for("p_ok", add_child, max_partial=300)
    assert ok.full_reindex_reason is None
    assert "Catalog.B" in ok.added


def test_flag_on_forces_full_if_child_delta_disagrees_with_files(tmp_path):
    """Доп. страховка: ChildObjects убрал объект, а его файлы остались."""
    old, new = tmp_path / "old", tmp_path / "new"
    _make_ws(old)
    _make_ws(new)
    _write(new, "Configuration.xml", _cfg_xml((("Catalog", "A"),)))  # Old убран, файлы на месте
    cur_old, m_old = _scan(old)
    cur_new, m_new = _scan(new)
    plan = build_plan(cur_new, cur_old, max_partial=300,
                      current_config=m_new["config_snapshot"],
                      stored_config=m_old["config_snapshot"],
                      partial_config_xml=True)
    assert plan.full_reindex_reason


# ─── C4 ──────────────────────────────────────────────────────────────────


class _FakeNeo:
    """Минимальный Neo4j: хранит отпечатки, отдаёт заданные счётчики владения."""

    def __init__(self, stored_digests, stored_config, ownership=(10, 3, 10)):
        self.chunks = {"partial_owners_000": json.dumps(stored_digests)} if stored_digests else {}
        self.config_data = json.dumps(stored_config) if stored_config else None
        self.ownership = ownership          # (callables, modules, has_method)
        self.upserts: list[str] = []
        self.queries: list[str] = []
        self.config_written = None
        self.digests_written = None

    def wait(self, timeout=0):
        return None

    def query(self, cypher, parameters=None):
        self.queries.append(cypher)
        return []

    def rows(self, cypher, parameters=None):
        parameters = parameters or {}
        if "MERGE" in cypher:
            if parameters.get("kind") == pf.CONFIG_SNAPSHOT_KIND:
                self.config_written = json.loads(parameters["data"])
                self.config_data = parameters["data"]
            else:
                self.digests_written = json.loads(parameters["data"])
            return [{"written": 1}]
        if "DELETE n" in cypher and "keep" in parameters:
            return [{"dropped": 0}]
        if "{kind: $kind}" in cypher:
            return [{"data": self.config_data}] if self.config_data else []
        if "STARTS WITH $prefix" in cypher and "n.data" in cypher:
            return [{"kind": k, "data": v} for k, v in sorted(self.chunks.items())]
        if "stale_after_incremental" in cypher:
            return [{"debt": 0}]
        if "HAS_METHOD" in cypher and "count(r)" in cypher:
            return [{"c": self.ownership[2]}]
        if "(n:Callable)" in cypher:
            return [{"c": self.ownership[0]}]
        if "(n:Module)" in cypher:
            return [{"c": self.ownership[1]}]
        if "(n:MetadataObject)" in cypher:
            return [{"c": 5}]
        return []


def _run_main(monkeypatch, src: Path, fake: _FakeNeo, flag: bool = False) -> int:
    monkeypatch.setattr(apply_changes, "Neo4j", lambda *a, **kw: fake)
    monkeypatch.setattr(apply_changes, "upsert_file",
                        lambda neo, root, rel: (fake.upserts.append(rel) or {"status": "created"}))
    monkeypatch.setattr(apply_changes, "fingerprint_write", lambda *a, **kw: None)
    monkeypatch.setattr(apply_changes, "relations_snapshot_write", lambda *a, **kw: None)
    monkeypatch.setenv("METADATA_SRC_DIR", str(src))
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    if flag:
        monkeypatch.setenv("METADATA_PARTIAL_CONFIG_XML", "true")
    monkeypatch.setattr(sys, "argv", ["apply_changes"])
    return apply_changes.main()


def _setup_apply(tmp_path, ownership):
    old, new = tmp_path / "old", tmp_path / "new"
    _make_ws(old)
    _make_ws(new, children=(("Catalog", "A"), ("Catalog", "B")), dump="v2")
    cur_old, m_old = _scan(old)
    fake = _FakeNeo(cur_old, m_old["config_snapshot"], ownership=ownership)
    return new, fake


def test_apply_changes_exits_3_if_post_apply_ownership_degraded(tmp_path, monkeypatch):
    """C4: после применения владение разрушено → exit 3, а не молчаливый 0."""
    new, fake = _setup_apply(tmp_path, ownership=(100, 0, 0))   # модулей нет → broken
    code = _run_main(monkeypatch, new, fake, flag=True)
    assert fake.upserts, "инкремент должен был примениться"
    assert code == 3


def test_apply_changes_flag_on_success_updates_snapshot_and_exits_0(tmp_path, monkeypatch):
    new, fake = _setup_apply(tmp_path, ownership=(100, 10, 100))
    code = _run_main(monkeypatch, new, fake, flag=True)
    assert code == 0
    assert any(r.endswith("Catalogs/B.xml") for r in fake.upserts)
    # Удалённый CommonModule снесён: код и срез метаданных.
    assert any("DETACH DELETE" in q and "MetadataObject" in q for q in fake.queries)
    assert any("Callable" in q and "DETACH DELETE" in q for q in fake.queries)
    # Снимок обновлён: B в ChildObjects, Old нет.
    kids = {tuple(x) for x in fake.config_written["children"]}
    assert ("Catalog", "B") in kids and ("CommonModule", "Old") not in kids
    assert ROOT_KEY in fake.digests_written


def test_apply_changes_flag_on_degraded_but_ownership_ok_state_check_only_when_flag(
        tmp_path, monkeypatch):
    """Без флага проверка владения не меняет код выхода (поведение как раньше)."""
    old, new = tmp_path / "old", tmp_path / "new"
    _make_ws(old)
    _make_ws(new)
    _object_xml(new, "Catalogs", "A", body="changed")
    cur_old, _ = _scan(old, flag=False)
    fake = _FakeNeo(cur_old, None, ownership=(100, 0, 0))
    code = _run_main(monkeypatch, new, fake, flag=False)
    assert code == 0

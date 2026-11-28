"""A4 (Release 1, Stage 1): лимиты памяти и METADATA_MAX_ITERATIONS=1.

Оверлей УБД ограничивает `metadata-indexer` и `neo4j`. Но one-shot контейнер
`contour-graph-full-*` создаётся сервисом с `extends: file: <compose.yaml>` —
а `extends` читает ТОЛЬКО указанный файл и не видит соседний
`docker-compose.override.yml` из `-f`. Поэтому `METADATA_MAX_ITERATIONS=1` и
`mem_limit` из оверлея в one-shot сами не приедут: их обязан нести
`_build_override()`. Этот тест держит оба места в синхроне.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from contour import index_graph
from contour.index_graph import _build_override

REPO = Path(__file__).resolve().parents[2]
OVERLAY = REPO / "deploy-ai2" / "mcp_for_1c-ubd" / "docker-compose.override.yml"


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader, понимающий compose-теги `!override` / `!reset`."""


def _passthrough(loader, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_constructor("!override", _passthrough)
_ComposeLoader.add_constructor("!reset", _passthrough)


def _load(text: str) -> dict:
    return yaml.load(text, Loader=_ComposeLoader)


def _env(service: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    env = service.get("environment") or []
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    for item in env:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out


def _mem_bytes(value) -> int:
    m = re.fullmatch(r"(\d+)\s*([kmg]?)b?", str(value).strip().lower())
    assert m, f"mem_limit не конечное число: {value!r}"
    n = int(m.group(1))
    return n * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[m.group(2)]


def _one_shot(stage: str = "graph_full") -> dict:
    text = _build_override(
        stage,
        base_service="metadata-indexer",
        job_service="contour-graph-full-abc",
        container_name="contour-graph-full-abc",
        base_file="/srv/ai-contour/compose/graph-ubd/compose.yaml",
    )
    return _load(text)["services"]["contour-graph-full-abc"]


def test_ubd_overlay_and_contour_override_inherit_max_iter_and_mem_limits():
    overlay = _load(OVERLAY.read_text(encoding="utf-8"))["services"]

    # ── metadata-indexer в оверлее ──
    indexer = overlay["metadata-indexer"]
    assert _env(indexer)["METADATA_MAX_ITERATIONS"] == "1"
    indexer_mem = _mem_bytes(indexer["mem_limit"])
    assert 0 < indexer_mem <= 8 * 1024**3

    # ── neo4j в оверлее ──
    neo = overlay["neo4j"]
    neo_env = _env(neo)
    assert neo_env["NEO4J_server_memory_heap_initial__size"] == "1g"
    assert neo_env["NEO4J_server_memory_heap_max__size"] == "2g"
    assert neo_env["NEO4J_server_memory_pagecache_size"] == "1g"
    neo_mem = _mem_bytes(neo["mem_limit"])
    assert 0 < neo_mem <= 8 * 1024**3
    # neo4j + индексатор должны помещаться в ~15.6 GiB WSL2 с запасом.
    assert indexer_mem + neo_mem <= 12 * 1024**3

    # ── итоговый one-shot FULL: extends не наследует оверлей, значит
    #    значения обязаны быть прописаны в самом _build_override ──
    job = _one_shot("graph_full")
    assert job["extends"]["service"] == "metadata-indexer"
    job_env = _env(job)
    assert job_env["METADATA_MAX_ITERATIONS"] == _env(indexer)["METADATA_MAX_ITERATIONS"]
    assert job_env["METADATA_FORCE_REINDEX"] == "true"
    assert job_env["NEO4J_TIMEOUT_SEC"] == "3600"
    assert job_env["METADATA_PARTIAL_CONFIG_XML"] == _env(indexer)[
        "METADATA_PARTIAL_CONFIG_XML"
    ]
    assert _mem_bytes(job["mem_limit"]) == indexer_mem
    assert 0 < _mem_bytes(job["mem_limit"]) <= 8 * 1024**3


def test_delta_one_shot_does_not_get_full_reindex_env():
    job = _one_shot("graph")
    assert "METADATA_FORCE_REINDEX" not in _env(job)
    assert "METADATA_MAX_ITERATIONS" not in _env(job)
    # Release 2 canary: apply_changes one-shot must still see the flag.
    assert _env(job)["METADATA_PARTIAL_CONFIG_XML"] == "true"


def test_override_constants_match_overlay():
    overlay = _load(OVERLAY.read_text(encoding="utf-8"))["services"]
    indexer = overlay["metadata-indexer"]
    assert index_graph.GRAPH_FULL_MAX_ITERATIONS == int(
        _env(indexer)["METADATA_MAX_ITERATIONS"])
    assert _mem_bytes(index_graph.GRAPH_FULL_MEM_LIMIT) == _mem_bytes(
        indexer["mem_limit"])
    assert index_graph.GRAPH_PARTIAL_CONFIG_XML == _env(indexer)[
        "METADATA_PARTIAL_CONFIG_XML"
    ]

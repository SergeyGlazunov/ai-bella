# VENDOR

Vendor trees shipped inside this kit. Do not invent pinned SHAs — missing pins are blockers for release packaging.

## `compose/bsl-indexer/`

| Field | Value |
|-------|--------|
| Upstream | https://github.com/Regsorm/code-index-mcp |
| Role | BSL / code-index MCP + daemon; build context for `ai2-bsl-*` images |
| Local pin (commit/tag) | **UNKNOWN** — tree is a vendored copy without `.git`; resolve before release packaging |
| Local patches | Tracked only as diffs in this repo; prefer upstream PR when possible |
| Update method | Compare against upstream tag/release; replace tree; rebuild `ai2-bsl-indexer:local`; smoke MCP `:8011`/`:8211`/`:8311` |
| Contract used by Contour | v0.49+ daemon is the **sole writer** of `index.db`: its watcher indexes changes and drops vanished files/dirs natively. Contour only polls `bsl-indexer daemon status --json` (`ready` x2, `error`/`unwatched` fail fast) and `bsl-indexer stats --path /repos/SRC --json` (`files > 0`); it never runs `bsl-indexer index` / `clean`. Verify the native deletion cleanup on the live stand before relying on it (stand checklist). |

## `compose/mcp_for_1c/`

| Field | Value |
|-------|--------|
| Upstream (historical stand reference) | `https://github.com/shultzMAN87/mcp_for-1C.git` (from prior UBD deploy notes / `GraphStackGitUrl`) |
| Role | Metadata indexer, graph MCP, query-builder; Neo4j-facing jobs |
| Local pin (commit/tag) | **UNKNOWN** — vendored `1c-mcp-suite` without verified upstream SHA in-kit |
| Local patches | AI-Contour overlays live under `deploy-ai2/mcp_for_1c-*`, not silent edits to vendor when avoidable. **Release 1 vendor patch contract** (`mcp-metadata-graph-neo4j/`, patched in the indexer stage, not by the orchestrator): `bsl_resolver.py` drops the previous `pass_result` before the next iteration and honours an in-iteration `max_seconds` / `METADATA_RESOLVE_MAX_SECONDS`; `indexer.py` computes `walk_workspace()`/`build_graph()` and `build_call_graph()` in RAM **before** `clear_metadata_layer()`, then does the short Neo4j write phase (`clear_metadata_layer` → `write_graph` → `clear_code_layer` → `write_code_graph` → fingerprints). Their tests live next to the sources (A1–A3). |
| Local patches (Release 2, flagged) | **`METADATA_PARTIAL_CONFIG_XML`** (default **`false`**, opt-in; do not enable on the stand without a measured dry run). Touches `partial_fingerprint.py`, `apply_changes.py` and a 4-line seed hook in `indexer.py::_seed_partial_state`. Flag off = behaviour byte-for-byte as before: any `ROOT_KEY` / `Configuration.xml` change → `full_reindex_reason` → `apply_changes.py` exit `3`. Flag on: `Configuration.xml` is split into the `ChildObjects` set of `(kind, name)` and a canonical hash of everything else (uuid, `InternalInfo`, `Properties`: compatibility, languages, globals); `ConfigDumpInfo.xml` alone never forces FULL; any other root `*.xml` change → FULL. Incremental **only if** a previous snapshot is stored in Neo4j (`:Fingerprint {kind:'partial_config_xml'}`, JSON, written by `write_stored(..., config_snapshot=)` and seeded by the indexer after FULL), the root-properties hash and the other root XMLs are unchanged, the ChildObjects delta agrees with the files on disk, and touched owners ≤ `METADATA_MAX_PARTIAL` (300). Added owners go through `upsert_file`; removed ones through `_clear_meta_object_slice` + `_clear_module_code_slice` (no orphan `:Callable`). After apply, `ownership_report` state ≠ `ok` → exit `3` (never a silent `0`). Tests: `tests/test_partial_config_delta.py` (C1–C4). |
| Update method | Diff against known upstream commit; **rebuild `ai2-metadata-indexer`** after any change under `mcp-metadata-graph-neo4j/` (the one-shot `contour-graph-full-*` containers inherit the image); smoke graph MCP; check `docker inspect contour-graph-full-*` for `METADATA_MAX_ITERATIONS=1` and `HostConfig.Memory > 0`. |
| Contract used by Contour | `apply_changes.py` exit `3` = FULL needed; `graph_integrity.ownership_report` (`ORPHAN_ALARM_PCT = 1.0`) is mirrored in `controller/src/contour/verify.py` (parity test `test_ownership_contract_matches_graph_integrity`). Keep both in sync when the vendor threshold changes. |
| Operational trade-offs | `METADATA_MAX_ITERATIONS=1` (UBD overlay) is a deliberate product choice: later `:INFERRED_TYPE` saturation is dropped for a stable FULL inside the night (~1.5–2.5+ h, not an SLA). Return to 2–3 iterations only after measuring peak RSS/duration on 2–3 green runs with WSL2 memory headroom. The ~5 min Neo4j write window is an accepted torn-read period (MCP answers `degraded`); the graph MCP container is **not** stopped by Contour. |

## `compose/ai-stack/`

| Field | Value |
|-------|--------|
| Role | Template for Open WebUI + OmniRoute (not necessarily bit-identical to live `deploy-ai2/ai-stack`) |
| Pin | Follow image tags in compose / `.env.example`; live stand may pin differently |

## Policy

1. Never commit filled `.env` or connection JSON.  
2. Prefer overlays in `deploy-ai2/` over rewriting vendor sources.  
3. Before a “release kit” tarball: fill **Local pin** rows or list them under `release-manifest.json` → `missing`.

# Stage 0 stand ops (2026-11-26 evening) — package A

Companion to [`2026-11-26-ubd-graph-full-aborted-incomplete-neo4j.md`](2026-11-26-ubd-graph-full-aborted-incomplete-neo4j.md).

## Git vs stand-only

| Change | Via git? | Where |
|---|---|---|
| `METADATA_MAX_ITERATIONS=1`, `mem_limit` on `metadata-indexer` (+ Neo4j `mem_limit` in template) | **Yes** | `deploy-ai2/mcp_for_1c-ubd/docker-compose.override.yml` → deploy to live compose |
| Close orphaned `runs` / reset `indexing`/`building` | No | `/srv/ai-contour/state/state.db` |
| Disable `ai-contour.timer` for one night | No | systemd |
| Catch-up / `contour open` | No | operator / Contour CLI |

**Live compose path on ADM-SAPHX-TECH** (not the deploy-ai2 folder name):

`/srv/ai2/compose/mcp_for_1c/docker-compose.override.yml`

Contour `graph_compose_dir` for UBD points at this tree. Deploy = merge the `metadata-indexer` env/mem_limit from the git overlay into **this** file (live Neo4j already has `mem_limit: 8g` and larger heap — do not silently downgrade without an ops decision).

## Ownership snapshot (0.1) before rebuild

Measured 2026-11-26 ~22:30 +10 against UBD Neo4j `:7574`:

| Metric | Value |
|---|---|
| `:Module` | **0** |
| `:Callable` | 241467 |
| `:HAS_METHOD` | **0** |
| `:MetadataObject` | 11305 |
| orphan share | **100%** (callables with no HAS_METHOD) |

MCP `:8101/healthz` was `200`, but call-graph ownership is unusable until FULL catch-up with `METADATA_MAX_ITERATIONS=1`.

## Deploy checklist (after branch merge)

```bash
# on stand, as root / with write to compose dir
# 1) ensure metadata-indexer block contains:
#      mem_limit: 6g
#      environment: METADATA_MAX_ITERATIONS=1
# 2) Contour one-shot must inherit via extends — verify on next FULL:
CID=$(docker ps --filter name=contour-graph-full -q | head -n1)
docker inspect "$CID" --format 'Memory={{.HostConfig.Memory}} Env={{.Config.Env}}'
# expect METADATA_MAX_ITERATIONS=1 and Memory≈6GiB
```

## Package A intent (tonight)

- Do **not** let night run `MAX_ITERATIONS=8` FULL (hang risk).
- Prefer: timer off **or** timer on only after deploy verified.
- By 08:00: MCP/chat up; fresh UBD graph optional (catch-up) vs degraded ownership until catch-up.

## Done on stand (2026-11-26 ~22:35 +10)

| Step | Result |
|---|---|
| Git | Branch `fix/stage0-ubd-max-iterations-1` → merged to `main` (`a1e2c7b`) |
| Live overlay | `/srv/ai2/compose/mcp_for_1c/docker-compose.override.yml` has `METADATA_MAX_ITERATIONS=1`, `mem_limit: 6g` on `metadata-indexer` (Neo4j already `mem_limit: 8g`) |
| `ai-contour.timer` | **disabled** / inactive (will not fire 01:30) |
| Run 178 / UBD state | `runs` closed `failed`; `layer_state.graph=failed`; `lifecycle=failed` |
| `reads_closed:ubd:*` | cleared |
| MCP / WebUI | `:8101` `:8201` `:3000` → 200 |
| Catch-up FULL | **not** started (package A); UBD call ownership still 100% orphan until manual FULL with max_iter=1 |

# STATUS

**Updated:** 2026-12-01  
**Repo:** https://github.com/SergeyGlazunov/ai-bella  
**Stand:** ADM-SAPHX-TECH — contour owns index/publish (`ai-contour.timer` enabled)

## Chat model cutover (token / reasoning analysis)

| When (Asia/Vladivostok) | Change | Scope | Baseline for analysis |
|-------------------------|--------|-------|------------------------|
| **2026-12-01** (applied ~midday local; WebUI restarted after DB update) | `reasoning_effort`: **medium → high** | Workspace models: `glm-SA (UBD)`, `glm-SA (KB)`, `glm-BA (UBD)`, `glm-BA (KB)` (base `for_bella` → glm-5.3 / flash / 5.4). Not changed: raw `qwen-dns/glm-5.3*`, `Qwen-SA (UBD)`, `glm 5.4 (Тестирование)`. | OmniRoute call_logs and token usage **before** this date = medium; **on/after** this date for those four models = high. Compare `reasoning_effort` in request bodies and reasoning-token counters. |

Detail: [docs/incidents/2026-12-01-glm-reasoning-effort-high.md](docs/incidents/2026-12-01-glm-reasoning-effort-high.md).

## Active runtime

| Role | Fact |
|------|------|
| Canon data | Contour sources: `/srv/ai-contour/sources/{ubd,kb,klon_opl}` |
| Chat | Open WebUI `:3000` (healthy); OmniRoute `:20128` |
| MDD MCP | `:8080` (do not confuse with WebUI) |
| УБД graph MCP | `:8101` (`ai2-mcp-metadata-graph`) — `/healthz` → ok |
| УБД code MCP | `:8011` (`ai2-bsl-indexer`) — MCP on `/mcp` (no `/healthz`; 404 is normal) |
| КБ graph / code | `:8201` `/healthz` ok / `:8211` MCP `/mcp` |
| OPL code | `:8311` MCP `/mcp` |
| Orchestrator | **`ai-contour.timer` enabled** — `01:30 Asia/Vladivostok`, `observe_deadline: "07:00"` |
| DB order (live + example) | `kb → klon_opl → ubd` (YAML key order; not hard-coded in Contour) |

## Nightly

| Task | When | Entry |
|------|------|--------|
| **contour** (`ai-contour.timer`) | 01:30 Asia/Vladivostok | `/opt/ai-contour/venv/bin/contour update` |
| AI-contour KB nightly export | 01:00 | `tools/kb/Update-And-Export-Kb.ps1` (export/package only) |
| AI-contour klon_opl nightly export | 02:00 | `tools/klon_opl/Export-KlonOpl.ps1` (export/package only) |

Legacy `UBD Config Sync` indexing must stay **Disabled**. Contour owns UBD index/publish. Commands: [NIGHTLY.md](NIGHTLY.md).

## Release 1 telemetry (first green FULL after 2026-11-26 incident)

Stand night **2026-11-26/27** (`ai-contour.service` 01:30→02:58, exit 0):

| Metric | Value |
|--------|-------|
| Runs | kb 179 `published`; klon_opl 180 `deferred` (no package); ubd 181 `published` |
| UBD `graph_full` job 180 | container `1dcf344ca5ff…`, exit 0, OOM=false |
| Env / memory | `METADATA_MAX_ITERATIONS=1`, `HostConfig.Memory=6442450944` (6g) |
| Resolve | **1 iteration only** (~54.9 min); stop reason `METADATA_MAX_ITERATIONS=1` |
| Coverage | resolve coverage ≈ 90.76%; callsites 782223 |
| Neo4j write window | clear+write after resolve ≈ 15:39:52→16:55:46 UTC (~16 min torn-read) |
| Full indexer wall | **79.0 min** (log); Contour ubd run ≈ 01:35–02:58 local |
| Ownership after | modules=14650, callables=241727, has_method=241659, orphans=68 (**0.028%**, ok) |
| Before (stage0) | Module≈0 / HAS_METHOD=0 / orphan ≈100% |
| Follow-up nights | 2026-11-27/28 also published (ubd+kb ready) |

`graph_full_needed` and `reads_closed:*` cleared after publish. Orphaned kb run 154 auto-closed by `reconcile_orphaned_runs`.

## Release 2 (canary — passed)

Prep **2026-11-28** (day):

| Step | Result |
|------|--------|
| Deploy + rebuild `metadata-indexer` | OK |
| Seed `:Fingerprint kind=partial_config_xml` | OK — 11320 ChildObjects, no Neo4j wipe |
| `apply_changes --dry-run` + flag on | **exit 0** |
| Overlay + Contour inject | `METADATA_PARTIAL_CONFIG_XML=true` |

Night **2026-11-28/29** (`ai-contour.service` 01:30→01:33, exit 0, ~3 min wall):

| DB | Run | Result |
|----|-----|--------|
| kb | 185 | `published` — `bsl_index` ok; **`graph` exit 0** (no FULL; previously exit 3→FULL) |
| klon_opl | 186 | `deferred` (no package) |
| ubd | 187 | `deferred` (`already published`) |

Before flag (e.g. night 27/28): kb/ubd still `graph` exit 3 → `graph_full`. After flag: kb incremental path works. UBD will exercise ChildObjects delta on the next real `Configuration.xml` commit. See `VENDOR.md`.

## Agent / toolchain (this machine)

| Tool | Version / note |
|------|----------------|
| Git | 2.56 (Windows); remote `origin` → ai-bella |
| Python | 3.12.10 (`controller` venv; needs `tzdata` on Windows for tests) |
| Docker Engine | via `DOCKER_HOST=tcp://127.0.0.1:2375` |
| WSL | Ubuntu Running (v2) |

## Blockers / open

1. Vendor provenance for `compose/mcp_for_1c` / `compose/bsl-indexer` incomplete — see [README.md](README.md) § Vendor.
2. Live secrets stay on disk (gitignored); not in Git.
3. Optional: raise `METADATA_MAX_ITERATIONS` to 2–3 only after peak-RSS proof on green nights.

## Next action

1. Keep Windows `UBD Config Sync` **Disabled**; exporters package-only.
2. After night: `journalctl -u ai-contour.service --since 01:00` + `contour status` (watch УБД when `Configuration.xml` changes).

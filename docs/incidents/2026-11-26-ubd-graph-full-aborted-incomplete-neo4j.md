# Incident report: UBD nightly graph_full aborted; Neo4j left half-rebuilt; MCP manually restored

- **Stand:** ADM-SAPHX-TECH (ai2), Windows 11 + WSL2 Ubuntu, Docker Engine `DOCKER_HOST=tcp://127.0.0.1:2375`
- **Date of report:** 2026-11-26 (morning Asia/Vladivostok, after host reboot)
- **Night under review:** 2026-11-25/26 (timer 01:30 local = 15:30 UTC)
- **User-visible symptoms (morning):**
  - Host saturated (~100% CPU from ~03:00 local), Docker API often unresponsive
  - `ubd-graph` MCP down (`:8101` connection refused) while FULL writer still alive
  - After reboot + manual `docker start`: MCP `/healthz` ok, but Neo4j content is **incomplete** (not yesterday’s good graph)
- **Related prior reports:**
  - [`2026-11-24-ubd-graph-mcp-left-stopped.md`](2026-11-24-ubd-graph-mcp-left-stopped.md) — same MCP-left-stopped / observe-budget pattern
  - [`2026-11-17-kb-graph-stale-report.md`](2026-11-17-kb-graph-stale-report.md) — KB starvation / FULL cost

This document is for another agent to analyze Contour orchestration, metadata-indexer FULL cost, and UBD dump→FULL loop. Paths are on the live stand unless noted. Repo mirror: `C:\AI-contour` (controller + `compose/mcp_for_1c`).

**Local evidence pack (Windows):** `C:\AI-contour\workdir\evidence-20261126\`  
(includes full docker log of aborted FULL, state dump, Neo4j counts).

---

## Executive summary

Nightly Contour started UBD as usual. Incremental graph **exit 3** (“изменились корневые файлы конфигурации”) because `src/Configuration.xml` content changed in git (dump-sanitize commits touch it constantly). Contour started **`graph_full`**. Within ~1 minute the writer **deleted Neo4j metadata layer 1** (80 871 nodes) and rebuilt metadata; then entered call-graph resolve. Resolve **iteration 2** (from ~02:55 local) pegged host CPU for hours; speed collapsed from ~900 proc/s to ~10–12 proc/s. Operator reboot ~07:10 local killed writer (`Exited 255`) at ~**62%** of iter2.

After reboot, `ai2-mcp-metadata-graph` stayed **stopped** (Contour `docker stop` + `unless-stopped`). Manual `docker start` restored MCP health, but Neo4j now serves a **half-built** graph. Contour state still: UBD `lifecycle=indexing`, `graph=building`, `reads_closed:ubd:*=1`, `graph_full_needed=1`, run **178** unfinished.

**Root loop (why UBD “stopped making the night”):** almost every dump commit changes `Configuration.xml` → exit 3 → FULL → multi-hour resolve on ~241k procedures → often exceeds night / observe budget / operator patience → MCP dark or Neo4j incomplete.

Same night: KB package `20261126-010002` exported OK on Windows; Contour KB `bsl_index` failed again (`database is locked`).

---

## Architecture (relevant pieces)

| Piece | Fact |
|---|---|
| Timer | `ai-contour.timer` → `01:30 Asia/Vladivostok` → `contour update` |
| Config | `/etc/ai-contour/contour.yaml` |
| State | `/srv/ai-contour/state/state.db` |
| Run logs | `/srv/ai-contour/logs/runs/` |
| Alerts | `/srv/ai-contour/logs/contour-alert.log` |
| UBD sources | git `/srv/ai-contour/sources/ubd` → `src/` mounted into indexer as `/data/1c-xml` |
| UBD graph MCP | `ai2-mcp-metadata-graph` `:8101` |
| UBD Neo4j | `ai2-neo4j` `:7574`/`:7787` |
| UBD code-index | `ai2-bsl-indexer` `:8011` |
| Observe budget | `runtime.writer_max_observe_seconds: 21600` (6h) — Contour does **not** kill writer on timeout |
| Indexer | `compose/mcp_for_1c/1c-mcp-suite/mcp-metadata-graph-neo4j/` (`partial_fingerprint.py`, `bsl_resolver.py`, `indexer.py`) |
| Contour FULL trigger | `controller/src/contour/index_graph.py` — delta exit 3 → `METADATA_FORCE_REINDEX=true` one-shot |

Close-reads: Contour `docker stop` of graph MCP before write; reopen only on successful pipeline path (same contract as 2026-11-24 report).

---

## Timeline (UTC unless noted)

Local TZ = Asia/Vladivostok (UTC+10).

| UTC | Local (+10) | Event |
|---|---|---|
| 2026-11-25 15:00 | 01:00 | Windows `AI-contour KB nightly export` OK → `ready-20261126-010002` (8861 files, checksum `fc0552eb…`) |
| 15:30:02 | 01:30 | Run **176** `kb` starts (target `…:20261126-010002`) |
| 15:30:30–15:30:53 | 01:30 | Job **171** `kb/bsl_index` **failed** exit 1 — `database is locked` (`contour-bsl_index-4a58080e1637.log`) |
| 15:30:55 | 01:30 | KB lifecycle `failed`; run **177** `klon_opl` deferred (`no new package`) |
| **15:31:10** | **01:31** | Run **178** `ubd` starts (`target=60304fb7…`); still **unfinished** after incident |
| ~15:31 | ~01:31 | UBD close-reads → `ai2-mcp-metadata-graph` stopped (Exited 0); meta `reads_closed:ubd:graph=1` |
| 15:34:59–15:47:37 | 01:34–01:47 | Job **172** `ubd/bsl_index` **ok** |
| 15:47:37–15:48:02 | 01:47–01:48 | Job **173** `ubd/bsl_clean` **ok** |
| 15:48:08–15:50:06 | 01:48–01:50 | Job **174** `ubd/graph` **failed** exit **3** (delta) |
| **15:50:09** | **01:50** | Job **175** `ubd/graph_full` started — container `9135ff12…` / name `contour-graph-full-dac10801187c` |
| 15:51:02 | 01:51 | FULL: fingerprint change; begin XML reindex |
| **15:51:12–15:52:08** | **01:51–01:52** | **Delete Neo4j layer 1:** 80 871 nodes removed; metadata rewritten (11 305 `:MetadataObject`) |
| 15:52:39+ | 01:52+ | Phase 2 BSL; parse ~18016 files |
| 15:55:56–16:55:02 | 01:55–02:55 | Resolve **iteration 1** over 241 599 procedures (~59.4 min) |
| **16:55:22** | **~02:55** | Resolve **iteration 2** starts — matches Grafana CPU floor from ~03:00 |
| 18:26→20:58 | 04:26→06:58 | Iter2 progress ~55%→62%; rate falls ~24→10 proc/s; ETA climbs (~1.5h→~2.5h remaining) |
| ~21:08 | ~07:08 | Host reboot; container **Exited (255)**; FinishedAt `2026-11-25T21:08:29Z` |
| ~21:31 | ~07:31 | Operator marked job 175 failed via `contour jobs fail 175 --force` (after recovery) |
| Post-reboot | | Manual `docker start ai2-mcp-metadata-graph` → `:8101/healthz` 200; Neo4j counts show partial graph |

Contrast previous night (success): `contour-graph-full-123d05a8891a` / job **166** — Started `2026-11-24T15:47:17Z`, Finished `19:20:03Z`, Exit **0** (~3.5 h).

---

## Error catalogue

### E1 — Incremental graph always forced to FULL (exit 3 / root files)

| | |
|---|---|
| **Symptom** | Delta job log: `ИТОГ: полная переиндексация: изменились корневые файлы конфигурации` then Contour starts `graph_full`. |
| **Where** | `partial_fingerprint.build_plan`: if `ROOT_KEY` (`_root`) in added/changed → `full_reindex_reason`. `owner_of("Configuration.xml")` → `ROOT_KEY`. Contour maps indexer exit **3** → FULL. |
| **Why** | UBD git is fed by `dump-sanitize` commits that rewrite `src/Configuration.xml` very often (**94** commits touching it since 2026-11-01). Content-hash fingerprint (not mtime) correctly sees real composition edits. |
| **Tonight’s real diff** (published `836a9a83` → staged `60304fb7`): `Configuration.xml` +14/−7 (new Roles / ScheduledJobs, removed CommonModule); `ConfigDumpInfo.xml` +362/−323. |
| **Code** | `compose/mcp_for_1c/.../partial_fingerprint.py` (`ROOT_KEY`, `build_plan`); docs in `compose/mcp_for_1c/README.md` § «Когда частичное невозможно». |
| **Evidence** | `/srv/ai-contour/logs/runs/contour-graph-59b268ff….log`; Windows copy `workdir/evidence-20261126/delta-exit3.log`; `git log -- src/Configuration.xml` as user `ai-contour`. |

```
INFO Обходим выгрузку: /data/1c-xml
INFO   ✓ единиц 25952, файлов 55948, за 1.9 мин
INFO ИТОГ: полная переиндексация: изменились корневые файлы конфигурации
WARNING Частичное обновление не подходит: изменились корневые файлы конфигурации
```

### E2 — FULL resolve iteration 2 too slow for night window

| | |
|---|---|
| **Symptom** | After iter1 (~1 h), iter2 burns host CPU for hours; progress logger shows collapsing proc/s and growing ETA. |
| **Where** | `bsl_resolver.build_call_graph` / `_resolve_pass`: each iteration walks **all** ~241k procedures with growing `param_types`/`return_types`. PERF-7 early-stop (`FIXPOINT_MIN_GAIN_PCT`) only evaluates **after** an iteration finishes. |
| **Why** | Structural cost of FULL call-graph on UBD-sized config + stand resource pressure (WSL `vmmemWSL` ~14–15 GiB, disk often ~100% during thrash). Not a clean hang: CPU stayed high (~580–650% counter / Grafana ~100%) until reboot. |
| **Evidence** | Docker logs of `contour-graph-full-dac10801187c` saved to `workdir/evidence-20261126/ubd-graph-full-dac10801187c.log` (~133 KB). Sample end state: |

```
2026-11-25 16:55:02 … build_call_graph: итерация 1/8 за 59.4 мин — callsites 781668 …
2026-11-25 16:55:22 … [резолв, итерация 2] 18200/241599 (8%), … 909 проц/с
…
2026-11-25 20:58:43 … [резолв, итерация 2] 150200/241599 (62%), осталось ~2.5 ч, 10 проц/с, прошло 4.1 ч
```

Earlier in iter2 (~18:26Z / 04:26 local) already ~55% at ~24 proc/s — Grafana “from 03:00” is iter2, **not** a late job start (FULL started 01:50).

### E3 — Neo4j destroyed early; chat after reboot serves incomplete graph

| | |
|---|---|
| **Symptom** | After recovery MCP is healthy, but graph is not last published good snapshot. |
| **Where** | FULL path logs `Очищаем прежний слой метаданных в Neo4j` at ~15:51 UTC before resolve completes. |
| **Why** | Writer deletes layer 1 immediately after deciding FULL. Abort mid-resolve leaves metadata rebuilt + call-graph partial. |
| **Post-incident Neo4j counts** (HTTP `:7574`, 2026-11-26 morning): `MetadataObject=11305`, `nodes=1432797`, `rels=2052465`. Log after layer1 rewrite also reported `11305 :MetadataObject` — matches. |
| **Risk** | Bella/`ubd-graph` can answer with **wrong/missing** CALLS edges; operators may think “old graph restored” because MCP is up. |

### E4 — MCP left stopped; Contour flags still closed after reboot

| | |
|---|---|
| **Symptom** | `:8101` refused until manual `docker start ai2-mcp-metadata-graph`. |
| **Where** | Same as 2026-11-24: close-reads `docker stop`; `unless-stopped` does not restart stopped containers; incomplete run does not `reads.open()`. |
| **State after triage (still):** | `reads_closed:ubd:graph=1`, `reads_closed:ubd:code_index=1`, `reads_close_requested:ubd:*=1`, `graph_full_needed=1`. |
| **Job 175** | Forced `failed` by operator (`contour jobs fail 175 --force --reason "host reboot…"`); `exit_code` null; `log_path` null (stdout only in `docker logs`). |
| **Run 178** | `finished_at` still **NULL**, `result` NULL — orchestrator run row orphaned by reboot. |

### E5 — KB `database is locked` (recurring, same night)

| | |
|---|---|
| **Symptom** | Nightly KB index fails; package accepted but not published. |
| **Tonight** | Published still `…:20261125-010004`; staged `…:20261126-010002`; lifecycle `failed` / `bsl_index failed with exit 1`. |
| **Log** | `/srv/ai-contour/logs/runs/contour-bsl_index-4a58080e1637.log` — `flush_to_disk` / `database is locked` on `/repos/SRC/.code-index/index.db` (daemon `ai2-bsl-kb` vs Contour one-shot). |
| **Note** | Daytime catch-up 2026-11-24 ~21:56Z had succeeded for KB (`run 175 published`); night pattern returns. |

### E6 — Host / Docker API wedged under FULL (ops)

| | |
|---|---|
| **Symptom** | `curl http://127.0.0.1:2375/_ping` timeouts; `wsl -d Ubuntu` → VHDX sharing violation; `wsl --shutdown` left zombie `vmmemWSL` (~14.5 GiB) that non-elevated `taskkill` could not kill (Access denied). |
| **Why** | FULL + Neo4j saturate WSL VM; Docker Engine API becomes unusable for stop/inspect. Forced host reboot was the practical kill switch. |
| **Implication** | Cannot rely on graceful `docker stop` of writer during peak FULL; observability from Windows is limited to Neo4j HTTP (sometimes), Grafana CPU, and later `docker logs` of exited container. |

---

## State snapshot (after recovery actions)

Captured 2026-11-26 morning into `workdir/evidence-20261126/state-dump.txt`.

**UBD**

- `lifecycle_status=indexing`
- `published_revision=836a9a83996518cf154f4f3490953aa2bbcc87c4` (graph layer still claims this applied rev while Neo4j was wiped/rebuilt for `60304fb7…`)
- `staged/received=60304fb7aa084fa77c6e857352fb7b5d8f56c9bf`
- `code_index=ready` on staged rev
- `graph=building` on published rev `836a9a83…`

**KB**

- `lifecycle=failed`, detail `bsl_index failed with exit 1`
- published `…:20261125-010004`, staged `…:20261126-010002`

**Containers (writer)**

```
contour-graph-full-dac10801187c  Exited (255)   Started=2026-11-25T15:50:09Z Finished=2026-11-25T21:08:29Z
contour-graph-b752e5c8a655       Exited (3)     Started=2026-11-25T15:48:08Z Finished=2026-11-25T15:50:05Z
```

**MCP after manual start:** `:8101/healthz` → `200 ok`; `:8201` KB graph also up.

---

## Root-cause chain (for analyzing agent)

```
dump-sanitize commits frequently rewrite Configuration.xml
        ↓ content fingerprint (_root)
delta graph exit 3 every (almost) night
        ↓ Contour index_graph
graph_full METADATA_FORCE_REINDEX=true
        ↓ within ~1 min
Neo4j layer1 DELETE + metadata rewrite  (old graph gone)
        ↓
call-graph resolve iter1 ~1h, iter2 multi-hour @ collapsing rate
        ↓ night window / observe 6h / operator reboot
writer dead (255) OR deferred with MCP still stopped
        ↓ manual docker start MCP
chat “works” on INCOMPLETE Neo4j  ← dangerous false recovery
```

Secondary: KB SQLite lock prevents KB publish same night; does not cause UBD FULL, but steals early minutes and repeats alert noise.

---

## What was / was not done during triage

Done:

1. Confirmed writer alive via CPU (`vmmemWSL`) while Docker API dead.
2. Host reboot (operator) to stop FULL.
3. `docker start ai2-mcp-metadata-graph` → healthz ok.
4. `contour jobs fail 175 --force --reason "host reboot killed graph_full Exited 255 at ~62% resolve iter 2"`.
5. Saved FULL docker logs + Neo4j counts + state dump under `workdir/evidence-20261126/`.
6. Attempted `contour open --database ubd` — MCP already running; **meta `reads_closed:ubd:*` remained set** (flags not cleared by manual start).

Not done:

- Did **not** finish UBD `graph_full` catch-up after reboot.
- Did **not** clear/rebuild Neo4j to last known-good snapshot (none preserved once layer1 deleted).
- Did **not** fix KB `database is locked` race.
- Did **not** change dump-sanitize / partial-fingerprint policy.

---

## Suggested questions for the analyzing agent

1. **Product policy:** Should Contour refuse to `docker start` / serve graph MCP while `layer_state.graph=building` or fingerprints incomplete after aborted FULL?
2. **Dump pipeline:** Can `dump-sanitize` avoid rewriting `Configuration.xml` when only sanitized leaves change? Or should `_root` ignore some churn (roles-only?) — dangerous if composition really changes.
3. **Partial updates:** Is there a safe incremental path when `Configuration.xml` only adds Roles/ScheduledJobs without restructuring objects Contour cares about?
4. **FULL performance:** Why did 2026-11-24 FULL finish in ~3.5h but 2026-11-25 iter2 degrade to 10 proc/s? Memory limits (`.wslconfig`), Neo4j heap, disk, concurrent load?
5. **PERF-7:** Should early-stop / time budget abort **inside** `_resolve_pass`, not only between iterations?
6. **Observe budget:** On `WriterStillAlive`, should Contour kill writer **or** reopen MCP only if Neo4j still has previous published fingerprint (tonight that was already impossible after layer1 delete)?
7. **State repair:** How to close orphaned run **178**, clear `reads_closed:ubd:*`, and mark graph layer failed/dirty until catch-up FULL succeeds?
8. **KB lock:** Serialize Contour `bsl_index` vs daemon watcher on `ai2-bsl-kb` (pause watcher / exclusive lock / separate index.db path).

---

## Quick verification commands

```powershell
$env:DOCKER_HOST='tcp://127.0.0.1:2375'
docker ps -a --filter name=ai2-mcp-metadata-graph --format "{{.Names}} {{.Status}}"
curl.exe -sS -m 5 http://127.0.0.1:8101/healthz
docker logs --tail 50 contour-graph-full-dac10801187c
```

```bash
# as ai-contour in Linux / via nsenter
contour --config /etc/ai-contour/contour.yaml status --database ubd
contour --config /etc/ai-contour/contour.yaml status --database kb
sqlite3 /srv/ai-contour/state/state.db "SELECT key,value FROM meta WHERE key LIKE '%ubd%' OR key LIKE 'graph_full%';"
sqlite3 /srv/ai-contour/state/state.db "SELECT * FROM jobs WHERE id>=171;"
git -C /srv/ai-contour/sources/ubd log -5 -- src/Configuration.xml
```

```cypher
// Neo4j UBD :7574
MATCH (n:MetadataObject) RETURN count(n);
MATCH (n) RETURN count(n);
MATCH ()-[r]->() RETURN count(r);
```

Catch-up (only when host healthy; long-running):

```bash
contour --config /etc/ai-contour/contour.yaml update --database ubd --force-window
# expect another graph_full; do not expose MCP as “fresh” until lifecycle ready + publish
```

---

## Attachments / IDs cheat-sheet

| ID | Meaning |
|---|---|
| Run **178** | UBD night 2026-11-25/26 — unfinished (`finished_at` null) |
| Job **174** | UBD delta graph exit 3 — container `59b268ff…` / `contour-graph-b752e5c8a655` |
| Job **175** | UBD `graph_full` aborted — container `9135ff12…` / name `contour-graph-full-dac10801187c` Exit 255 |
| Job **171** | KB `bsl_index` locked |
| Revisions | published graph claim `836a9a83…`; staged/target `60304fb7…` |
| Evidence dir | `C:\AI-contour\workdir\evidence-20261126\` (`ubd-graph-full-dac10801187c.log`, `state-dump.txt`, `neo-counts.json`, `delta-exit3.log`) |
| Prior twin | Job 162 / `contour-graph-full-1ebae89e8272` on 2026-11-23/24 (observe budget / reboot 255) |

---

## Operator note (do not misread recovery)

**MCP up ≠ graph good.** After this incident, treating `:8101/healthz=200` as “UBD restored” is incorrect until a FULL completes and Contour publishes (`lifecycle=ready`, graph layer `ready` on staged revision, fingerprints consistent). Current Neo4j is a mid-FULL corpse with rewritten metadata and truncated call-graph resolve.

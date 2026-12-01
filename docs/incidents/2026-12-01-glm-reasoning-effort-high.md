# 2026-12-01 — GLM workspace `reasoning_effort` medium → high

## Cutover

- **Date:** 2026-12-01 (Asia/Vladivostok).
- **Stand:** ADM-SAPHX-TECH Open WebUI (`ai2-open-webui`) + OmniRoute (`ai2-omniroute`).
- **Change:** `params.reasoning_effort` **medium → high** for:

  | Model id | Display name |
  |----------|--------------|
  | `-` | glm-SA (UBD) |
  | `glm-sa-kb-` | glm-SA (KB) |
  | `glm-ba-ubd` | glm-BA (UBD) |
  | `glm-ba-kb` | glm-BA (KB) |

- Base combo remains `for_bella` (typically `bella/glm-5.3`, with flash / 5.4 fallbacks).
- WebUI was restarted after the SQLite update so cached model params reload.

## Why this matters for later analysis

Any token / latency / reasoning-token study that spans this day must split series:

1. **Before cutover** — those four models sent `reasoning_effort: "medium"` (confirmed in OmniRoute call_logs through 2026-11-30 / early 2026-12-01 UTC samples).
2. **After cutover** — same models send `reasoning_effort: "high"`. Expect higher reasoning tokens and possibly longer latency; chat completion tokens may also shift.

## Where to measure

- OmniRoute: `/app/data/call_logs/YYYY-MM-DD/*.json` — fields `summary.model` / `requestedModel` / `comboName`, `requestBody.reasoning_effort`, `summary.tokens`.
- Filter combo `for_bella` or models `glm-5.3` / `bella/glm-5.3` when attributing load to this cutover.
- Do **not** attribute raw `qwen-dns/glm-5.3` or Qwen-SA / glm-5.4 test workspace models to this change unless their params were updated separately.

## Also on this day (ops, not reasoning)

- OmniRoute container memory raised 4g → 6g (live + git `deploy-ai2/ai-stack/docker-compose.yml`) after `resourcePressure` / `cgroup_ratio` 503s.

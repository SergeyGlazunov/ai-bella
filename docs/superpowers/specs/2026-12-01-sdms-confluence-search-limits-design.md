# 2026-12-01 — лимиты поиска SDMS / Confluence

## Goal

Не давать модели «перебирать всё» в SDMS и Confluence: мягкие правила в скиллах + жёсткие cap в Open WebUI tools (`sdms_read`, `confluence_dc`). Hard-cap **выше** skill-guidance.

## Caps

| Surface | Skill (soft) | Tool hard-cap |
|---------|--------------|---------------|
| Confluence search `limit` | ≤ 10, один поиск за ход мысли | clamp ≤ **20** |
| Confluence get_page | 1–2 страницы | без изменения API |
| SDMS tool-calls / ответ | ≤ 8 | — |
| SDMS children → get cards | ≤ 5 карточек; остальное таблицей | children list ≤ **50**, `truncated` |
| SDMS comments `page` | 1 страница | `page` ≤ **5** |

## Out of scope v1

Per-turn global call counter inside tools; write paths; changing SDMS upstream API.

## Deploy

1. Update skills under `integrations/skills/webui` and `integrations/skills/cursor`.
2. Patch live `tool` rows in Open WebUI SQLite; keep source under `integrations/tools/webui/`.
3. Restart WebUI if tool cache requires it.

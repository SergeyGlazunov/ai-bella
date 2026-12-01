# Open WebUI tools (stand)

Canonical sources for live tools in `ai2-open-webui` SQLite (`tool` table).

| File | WebUI tool id |
|------|----------------|
| `sdms_read.py` | `sdms_read` |
| `confluence_dc.py` | `confluence_dc` |

After editing: update the `tool.content` row and clear `/app/backend/data/cache/tools/<id>` (or restart WebUI). Soft limits live in `integrations/skills/webui/{sdms,confluence}.md`.

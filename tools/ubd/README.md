# tools/ubd

УБД helpers for ai2 graph FULL. Nightly git fetch + index/publish owns **contour** (`ai-contour.timer`).

| File | Role |
|------|------|
| `neo4j_timeout_bootstrap.py` | FULL indexer bootstrap: `NEO4J_TIMEOUT_SEC` + smaller delete batches |

Live stand uses a direct GitLab remote in `/etc/ai-contour/contour.yaml`; token lives in `/srv/ai-contour/secrets/git-credentials` (ai-contour credential helper), not in yaml. Leave **UBD Config Sync** and **UBD Config Git Sync** Disabled — Windows mirror is not on the runtime path.

Bootstrap must also exist on Linux at `/srv/ai2/tools/ubd/neo4j_timeout_bootstrap.py` when the metadata-indexer FULL job mounts it.

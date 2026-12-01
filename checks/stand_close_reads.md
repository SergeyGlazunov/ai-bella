# Stand gate: Close UBD reads

**Host:** ADM-SAPHX-TECH (боевой контур).  
**Purpose:** Доказать, что «закрытие чтения» совпадает с `contour.reads`: это **мета-флаги окна записи** (`reads_close_requested:<db>:<layer>`, `reads_closed:<db>:<layer>`), а **не** `docker stop` graph MCP и не отключение BSL от сети чата. Нужно перед cutover.  
**Package:** `contour.reads` — `DatabaseReadController.close_layer/open_layer`, `apply_close`, `verify_closed`, `wait_server_idle`.

Имена ниже — **prod**. Для ai2: graph/BSL/сеть из [deploy-ai2/README.md](../deploy-ai2/README.md); сеть чата обычно `ai2-stack`, не `ai-stack_default`.

Do not use: `docker stop mcp-metadata-graph` как «закрытие», `docker stop bsl-indexer`, `bsl-indexer daemon stop`, sleep-N as drain, ESTABLISHED-only as idle proof.

## Контракт (кратко)

| Что | Поведение |
| --- | --- |
| `close_layer("graph")` / `apply_close` | **Не** вызывает `docker stop`. Ставит `reads_close_requested:<db>:graph=1` и `reads_closed:<db>:graph=1`. `graph_mcp` остаётся `running`. |
| `verify_closed` / `_layer_verify_closed("graph")` | Всегда `True` (мета-закрытие); статус контейнера не проверяется. |
| `open_layer("graph")` | Самовосстановление: если `graph_mcp` не `running` (остановлен извне / после ребута) → `docker start`; затем флаги `reads_closed` и `reads_close_requested` сбрасываются. |
| `close_layer("code_index")` | IdleProbe обязан быть idle; BSL остаётся в сети чата (WAL). Флаг — окно записи. |
| Окно записи Neo4j | Граф считается в RAM (MCP отдаёт целый вчерашний `stale`). Финальная запись (`clear_metadata_layer` → `write_graph` → `clear_code_layer` → `write_code_graph`, ~3–7 мин ночью) — **принятое окно torn read**: ответы MCP помечаются `degraded` через `ownership_report`. |
| Источник истины | `database_state.lifecycle_status`, `layer_state.<db>.<layer>.status`, `published_revision`, `ownership_report.state == ok` (в `verify.py`). |

| Config field | Stand value |
| --- | --- |
| `graph_mcp` | `mcp-metadata-graph` |
| `bsl_container` | `bsl-indexer` |
| `bsl_publish_port` | `8011` |
| `webui_network` | `ai-stack_default` |

Run from Windows + Git Bash (`MSYS_NO_PATHCONV=1`) or WSL with Docker CLI on the stand Engine.

---

## Preconditions

- `mcp-metadata-graph` и `bsl-indexer` существуют и в норме **running**.
- `bsl-indexer` подключён к `ai-stack_default` (шаг 0).
- Нет живого writer (`contour status`, `docker ps --filter name=contour-graph-`).
- Запланировать окно обслуживания; шаг 6 (restore) обязателен даже при PASS.

---

## 0. Baseline snapshot (рекомендуется)

```bash
docker inspect -f '{{.State.Status}}' mcp-metadata-graph
docker inspect -f '{{.State.Status}}' bsl-indexer
docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' bsl-indexer
contour --config /etc/ai-contour/contour.yaml status --database ubd
```

Сохранить вывод в `STATUS.md`.

---

## 1. Graph close НЕ останавливает контейнер

Через Python (или во время реального `contour update`) проверить, что после закрытия слоя graph:

```bash
sqlite3 /srv/ai-contour/state/state.db \
  "select key,value from meta where key like 'reads_close%:ubd:graph';"
# ожидаем reads_close_requested:ubd:graph=1 и reads_closed:ubd:graph=1 во время записи

docker inspect -f '{{.State.Status}}' mcp-metadata-graph
```

**Pass:** флаги выставлены, статус `mcp-metadata-graph` остаётся **`running`**.

**Fail:** `mcp-metadata-graph` остановлен самим оркестратором (`docker stop` в логах/`docker events`) → регрессия контракта.

---

## 2. BSL остаётся в сети чата

```bash
docker network inspect ai-stack_default -f '{{range .Containers}}{{.Name}} {{end}}' | tr ' ' '\n' | grep -x bsl-indexer
```

**Pass:** `bsl-indexer` в `ai-stack_default` на всём протяжении записи (WAL читается параллельно). **Do not** `docker network disconnect` и **do not** `docker stop bsl-indexer`.

---

## 3. Verify closed (пакет)

`verify_closed(cfg, docker)` возвращает `True` независимо от статуса graph MCP — это мета-закрытие. Дополнительно, стенд-only:

```bash
[ "$(docker inspect -f '{{.State.Status}}' bsl-indexer)" = "running" ] && echo container-running
docker top bsl-indexer | grep -Eq '[b]sl-indexer serve' && echo serve-alive
```

Контейнер не `running` или `serve` пропал → close-reads сломал демон, не PASS.

---

## 4. Prove BSL server idle (IdleProbe)

```bash
# From kit root (venv / PYTHONPATH=controller/src)
python3 -c 'from contour.bsl_ctl import idle_bsl; import os, sys; sys.exit(0 if idle_bsl(os.environ.get("BSL_CONTAINER", "bsl-indexer")) else 1)'
# Pass: exit 0
# Fail: exit 1 (fail-closed)
```

В конфиге IdleProbe — `contour.idle_bsl` (in-process, без shell-shim). Sleep-N is **not** drain. `wait_server_idle` больше не требует остановки graph MCP.

---

## 5. Окно torn read (наблюдение)

Во время финальной записи FULL (первые минуты после `clear_metadata_layer`) вызвать `metadata_stats` у graph MCP:

- ожидается `code.ownership.degraded = true` / `state != ok`, пока граф неполон;
- после `write_code_graph` и `fingerprint_write` — `state == ok`, `degraded = false`.

Записать фактическую длительность окна (ориентир ~3–7 мин) в `STATUS.md`.

---

## 6. Restore / self-heal

`open_layer("graph")` сам делает `docker start`, если graph MCP остановлен. Ручной вариант:

```bash
contour --config /etc/ai-contour/contour.yaml open --database ubd --force   # сбросить флаги + самовосстановление
# или
docker start mcp-metadata-graph
until [ "$(docker inspect -f '{{.State.Status}}' mcp-metadata-graph 2>/dev/null)" = "running" ]; do sleep 1; done
docker network connect ai-stack_default bsl-indexer   # только если контейнер оказался вне сети
```

**Pass restore:** graph `running`, `bsl-indexer` на `ai-stack_default`, `reads_closed:ubd:*` пусты.

Если алерт ночного прогона содержит строку `reads_closed flag still set ... contour open --database ubd --force` — выполнить эту команду.

---

## Pass / fail criteria

| Result | Criteria |
| --- | --- |
| **PASS** | Флаги `reads_closed` ставятся/снимаются; graph MCP не останавливается оркестратором; `open_layer("graph")` поднимает внешне остановленный MCP; BSL в сети чата; IdleProbe idle; окно torn read помечено `degraded`; restore OK |
| **FAIL (blocker)** | Оркестратор делает `docker stop graph_mcp`; BSL отключён от сети; idle не доказан; флаги `reads_closed` не сброшены после успеха; `ownership` не `ok` после FULL |

On **FAIL:** do **not** cut over. Record commands tried and failure mode in `STATUS.md` (stand section).

---

## Record results

После живого прогона оператор обновляет `STATUS.md`:

- **Stand → Close reads:** PASS or FAIL
- Exact **IdleProbe** command
- Фактическая длительность окна torn read
- Restore verified yes/no
- Date / operator initials (no secrets)

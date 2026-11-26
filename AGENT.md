# AI-Contour — для агента

Контракт продукта, вектор и алгоритм правки — **[docs/superpowers/specs/2026-10-18-installable-contour-design.md](docs/superpowers/specs/2026-10-18-installable-contour-design.md)**. Его читают до кода; для новой работы он выше этого файла.

Этот файл — операционные инварианты агента и запреты на стенде. Факты стенда — **[STATUS.md](STATUS.md)**. Эксплуатация и установка для человека — **[USER.md](USER.md)**. При расхождении с контрактом продукта верен контракт.

Ночной прогон, догон одной базы и команды с флагами — **[NIGHTLY.md](NIGHTLY.md)**. Для такого запроса команды не собирать поиском по репозиторию.

Живой стенд не переключать/не переустанавливать без явного разрешения. История чата не нужна.

Обычные технические решения внутри этого документа — самостоятельно. Блокер — только нет доступа к стенду/данным или подтверждённая невозможность требования. Нужен доступ к **существующей реализации стенда** (команды дельты/FULL индексаторов); не выдумывать API.

## 1. Что строим

Один внутренний веб-сервис для аналитиков по выгрузке УБД: метаданные, BSL; опционально Confluence, SDMS, MDD.

- Git — только изменения (fetch + FF), не полная выгрузка каждый раз.
- Индексаторы — дельта по возможности; FULL только по контракту индексатора (не еженочная норма).
- Одна рабочая копия и одни индексы; **вторых поколений нет**.
- На **legacy-стенде** чтение УБД закрывается на время записи и открывается после проверки.
- В **трёхбазовом contour** после частичной индексации отключать только затронутый инструмент; остальные независимые базы продолжают работать; непроверенный индекс не считать опубликованным (см. контракт продукта).
- Живые Open WebUI и OmniRoute сохранить; переустановка/смена образов чат-слоя в миграцию **не** входят.

**Не входит в legacy v1 на стенде:** поколения индексов, marketplace MCP/Skills, webhook, Golden Image, универсальный Windows-installer, HA. KB/`klon_opl` уже есть в nightly PS/ai2 и в schema v2 kit; запрет `kb`/`mdm` в validate относится к **legacy feature-flags**, не к профилям `databases.*` в contour v2. Skills/Tools **в комплекте** — markdown в `integrations/skills/` (не отдельный продукт).

## 2. Принципы

1. Чиним то, что ломало стенд: DrvFs, portproxy, «git pull = успех».
2. Один оркестратор; PowerShell не дублирует git/index.
3. Одна копия данных; дельта по умолчанию.
4. Незавершённый индекс не маскировать успехом.
5. Legacy УБД: close reads перед записью; после сбоя закрытие удерживается. Contour multi-db: недоступен только затронутый инструмент; исходники сохранять для достройки/пересборки.
6. Секреты не в образе и не в argv.
7. Приоритет kit-работы: штатная ночь, восстановление, понятная ошибка, изоляция баз — не экзотическая FS-защита.
8. Чат-слой не трогать без явного задания.

## 3. Стек и пути

| Слой | Решение |
| --- | --- |
| Хост | Windows 11 + WSL2 |
| УБД (целевое) | `/srv/ai/ubd` на ext4 (не `/mnt/c`) |
| Sync | Python в WSL + `systemd.timer` |
| Состояние | SQLite `/srv/ai/state.db`, lock `/srv/ai/sync.lock` |
| Пакет | `/opt/ai-sync/`, `config.yaml`, `bootstrap.sh` |

Живой стенд (факт): projects `ai-stack`, `mcp_for_1c`, `bsl-indexer`; тома `ai-stack_*`, `mcp_for_1c_neo4j-data`, `bsl-indexer_bsl-indexer-home`. Не создавать project `ai-contour`.

Код: `controller/`. Адаптеры: `integrations/`. Stand gates: `checks/`. Vendor compose: `compose/` (их upstream README не схлопывать).

## 4. Конфиг (суть)

См. [contour.example.yaml](contour.example.yaml). Ключевое:

- окно `01:30–06:00` `Asia/Vladivostok`; вне окна — `deferred`, без старта новой записи; `schedule.observe_deadline: "07:00"` — предел наблюдения за уже запущенным писателем (см. §6.7);
- `METADATA_MAX_ITERATIONS=1` (оверлей УБД) — осознанный trade-off: режем позднее насыщение `:INFERRED_TYPE` ради стабильности стенда и укладки FULL в ночь (~1.5–2.5+ ч, не SLA). Возврат на 2–3 итерации — только после замера peak RSS/длительности на 2–3 зелёных прогонах;
- `duration_warn_seconds: null` не блокирует запись в окне (не hard-stop);
- `alert.command` — один канал, текст на stdin;
- `kb` / `mdm` в v1 — ошибка validate.

## 5. SQLite / ready

Компоненты `source | code_index | graph`: `applied_commit`, `status`, `storage_id`, `indexer_version`, container/exec ids.

```text
ready =
  status == ready
  AND applied_commit == target
  AND storage instance совпадает (не только имя volume)
  AND indexer_version совпадает
```

Писатель: create контейнер/exec → записать id в job → start. Не `--rm` без учёта.

## 6. Reconcile (инварианты)

Полный порядок — в коде `controller/src/contour/reconcile.py`. Контракты:

1. `flock`; Docker ping; добить/наблюдать живые jobs. Если `reap` вернул `idle` (нет `busy`/`unknown`), осиротевшие `runs` (`finished_at IS NULL` после краша/ребута) закрываются как `failed`, `layer_state building` и `lifecycle indexing` → `failed`; `published_revision` не меняется. При `busy`/`unknown` — не трогать.
2. Адаптеры probes/idle **до** close.
3. **Close reads (graph и code_index — только мета-флаги):** `reads_close_requested:<db>:<layer>` / `reads_closed:<db>:<layer>` — метаданные активного окна записи оркестратора. Контейнер graph MCP **не** останавливается (`docker stop` убран); BSL code-index **не** отключается от WebUI-сети (WAL читается параллельно с индексом). `open_layer("graph")` сохраняет самовосстановление: если graph MCP остановлен извне — `docker start`, затем флаги сбрасываются. Источник истины о свежести — `database_state.lifecycle_status`, `layer_state`, `published_revision` и `ownership_report`. IdleProbe: `integrations/idle_bsl.sh`. Не `daemon stop` / не `docker stop bsl-indexer`.
   **Принятое окно torn read:** вычисление графа идёт в RAM, MCP отдаёт целый вчерашний (stale) граф; в финальной записи Neo4j (`clear_metadata_layer` → `write_graph` → `clear_code_layer` → `write_code_graph`, порядка ~5 мин ночью) граф временно неполон — MCP помечает ответы `degraded` по `ownership_report`. Это осознанный компромисс вместо `docker stop` MCP.
4. Watcher: не вырезать `[[paths]]` из `daemon.toml` (изоляция — сеть/флаги). Heal `.bak` при повреждении toml.
5. **Activate = in-place** (git checkout / mirror) — тот же inode каталога. Не `published.replace(previous)`. Preserve `.code-index`.
6. После activate: assert mount `/repos/SRC`; **`docker restart` только если assert упал**, не каждую ночь.
7. Index на стабильном дереве; BSL без `--force` из лога; graph FULL только exit **3**. BSL: единственный писатель `index.db` — демон `bsl-indexer` (его watcher); Contour **не** вызывает `docker exec bsl-indexer index|clean`, а ждёт `ready` демона (≥2 опроса подряд) и проверяет `stats files > 0`.
   **Observe deadline:** `schedule.window_*` гейтит только *старт*. Уже запущенный писатель наблюдается не дольше `min(runtime.writer_max_observe_seconds, до schedule.observe_deadline)`; по исчерпании Contour **останавливает** контейнер графа (`docker stop -t 30`), снимает лог, помечает job `failed` с синтетическим `exit_code = -15` (`NULL`, если stop не удался), `graph_full_needed` остаётся `1`, прогон `deferred`. `--force-window` снимает и окно, и `observe_deadline` (остаётся только `writer_max_observe_seconds`). Если дедлайн уже прошёл до старта — немедленный defer без запуска писателя.
8. Verify; перед publish/open code_index — mount healthy + `index.db` не пустой; иначе не публиковать. Graph: `ownership_report.state == ok` (порог сирот `ORPHAN_ALARM_PCT = 1.0%`, не `orphan == 0`) — иначе не `mark_published`. После `WriterStillAlive`/`WriteWindowClosed`/сбоя после activate `reads.open()` вызывается всегда; run → `deferred`/`failed`, слой `failed`, публикации нет.
9. Prune legacy `*.prev-*` только если inode не смонтирован в BSL.
10. Успех только при согласованных индексах; иначе не `published`, алерт. Identity-gate recovery не должна блокировать git fetch, если upstream уже впереди.

## 7. Запреты

- Поколения / `active.json` / вторая копия индексов.
- `compose pull`/recreate open-webui/omniroute; `down -v`; новый project с пустыми томами чата.
- Cutover без PASS gates + drill бэкапа чат-слоя + явного разрешения.
- Открыть MCP после bind-swap без reconcile индексов на одном SHA.
- Секреты в доках / логах / argv.

## 8. Приёмка (кратко)

Существующий пользователь WebUI; те же модели; УБД-инструменты отвечают; вне окна запись не стартует; kill оркестратора не даёт второго писателя; failed → алерт; graph MCP не гасится `docker stop` (окно записи = мета-флаги, возможен ~5-мин torn read с пометкой `degraded`), BSL MCP не ампутировать от чата.

## 9. Статус

Текущие факты стенда и блокеры — только в [STATUS.md](STATUS.md). Без секретов и пересказа чата.

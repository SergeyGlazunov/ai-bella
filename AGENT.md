# AI-Contour — для агента

Этот файл — **контракт продукта** и операционные инварианты. Его читают до кода. При расхождении с другими документами для новой работы верен он.

Факты стенда — **[STATUS.md](STATUS.md)**. Эксплуатация для человека — **[USER.md](USER.md)**. Ночной прогон и догон — **[NIGHTLY.md](NIGHTLY.md)** (команды не собирать поиском по репо).

Живой стенд не переключать/не переустанавливать без явного разрешения. История чата не нужна.

Обычные технические решения внутри этого документа — самостоятельно. Блокер — только нет доступа к стенду/данным или подтверждённая невозможность требования. Нужен доступ к **существующей реализации стенда** (команды дельты/FULL индексаторов); не выдумывать API.

---

## A. Вектор и приоритет

Вектор один. Репозиторий ставится на чистый Linux и поднимает контур. Ночь обновляет уже созданные профили и не сообщает успех без проверки.

Правка уместна, только если двигает одно из двух, в этом порядке:

1. Чистую установку: общий слой, один шаблон базы, `contour add-database`.
2. Ночь профиля: выгрузка дошла, нужные слои проиндексированы, ревизия проверена, сбой одной базы можно повторить.

Понятная ошибка, повтор одной базы и сохранность уже опубликованных исходников — когда без них ломается п.1 или п.2.

Пять правил защиты (не расширять): непроверенный индекс не публикуется; писатель один, базы по очереди; сбой базы не гасит чат, общие MCP и соседние базы; секреты не в git и не в argv; живой стенд не трогают без явного «да».

Не делать даже по ревью: защита от злонамеренного ввода и экзотических FS, второе поколение индексов, лишние копии данных, переписывание индексаторов, проверки, которые не меняют установку или ночь.

## B. Граница комплекта

Хост — Linux (WSL или сервер). Установщик не вызывает `wsl.exe` и не читает диск `C:`. Префикс `ai2-` и история правок этой машины в комплект не входят.

**Всегда (общий слой):** Open WebUI, OmniRoute, MDD, SDMS, Confluence (tools в WebUI), оркестратор `contour`, `/srv/ai-contour`, `ai-contour.timer`. Проект compose общего слоя — `contour` (без `ai2-`).

**На каждую базу:** code-index всегда; graph + Neo4j + query-builder — только если граф выбран. Источник: `git` | пакет | каталог. Контейнеры создаются выключенными, пока нет выгрузки. УБД / КБ / klon — примеры профилей.

**Опционально на другой машине:** скрипт выгрузки 1С (Windows), на хост контура не ставится.

Оркестратор `contour` — ночная половина комплекта, не отдельный проект.

## C. База и ночь

`contour add-database` создаёт профиль и выключенные контейнеры; `contour update` новые базы не выдумывает.

Префикс → имена проекта/контейнеров/томов без `ai2-`. Пути: `/srv/ai-contour/sources/<имя>`, inbox `/srv/ai-contour/inbox/<имя>`. Порты — блок с шагом 100 от `8100`: graph `+1`, query `+9`, code-index `+11`. `compose create`, не `up`.

| Источник | Выгрузка есть | Ревизия |
| --- | --- | --- |
| `git` | FF принёс коммиты | git SHA, маркер `.contour-revision` |
| пакет | готовый пакет в inbox | ревизия пакета |
| каталог | дерево с `.contour-revision` | текст маркера |

Нет маркера у каталога → `failed` до индексации.

`ai-contour.timer` 01:30 `Asia/Vladivostok`; окно записи 01:30 inclusive … 07:00 exclusive (observe). Базы строго по очереди, один lock. Нет выгрузки → `waiting` (не провал ночи). Нет новой выгрузки при опубликованной ревизии → тихий пропуск. Непроверенный индекс не публикуется.

Сбои: `waiting`/пропуск — без алерта; `deferred`/`failed` — в ночном алерте; после failed индексации MCP базы остаётся закрытым, исходники на диске. Повтор: `contour update --database <имя>` или следующая ночь.

## D. Установка (целевой продукт)

На машине уже есть Linux, Docker, systemd. `bootstrap.sh` поднимает общий слой, ставит `ai-contour.timer` (enable — cutover), баз не создаёт. Чужие тома не копирует.

Секреты хоста генерирует установщик (WebUI/OmniRoute/Neo4j/MCP). SDMS/Confluence — личные токены пользователя чата. API-ключ модели: пустой ответ не блокирует установку; иначе `contour register-model` / вопрос при bootstrap. Vision Bridge для помеченных провайдеров (сейчас `glm-5.3`).

**Gap kit сейчас (не скрывать):** bootstrap ещё не поднимает полный общий слой как в §D; `add-database` нет; живой стенд на префиксе `ai2-` и занятых портах — см. [STATUS.md](STATUS.md). Правки оценивать: входит в комплект / нет / ещё не хватает.

## E. Как изменение попадает в контур

Три вида: **продукт** (увидит чистая установка) / **эта машина** (порт, `ai2-`, живой контейнер — в шаблон не переносить) / **идея** (нет абзаца здесь — в код не идёт).

В код только продукт:

1. Одна фраза (двигает §A п.1 или п.2; без «на этом стенде»).
2. Слой: всегда / база / другая машина.
3. Абзац в **этом** файле. Нет абзаца — нет кода.
4. Код + тест на фразу в этом репо. Не ручная копия под `ai2-`.
5. Локальная проверка.
6. Стенд последним, только по явному «да».
7. Один коммит на фразу: документ и код вместе.

До кода агент показывает три строки (иначе работу не принимать): фраза / слой / какой абзац меняется.

## F. Приёмка продукта (чистая машина)

- Установка без баз: без `wsl.exe`/чтения `C:`; отвечают WebUI, OmniRoute, MDD; tools SDMS/Confluence без личных ключей; `contour validate`; таймер на месте; контейнеров баз нет.
- Добавление базы: профиль без `ai2-`, выключенные MCP; в чате tools базы ещё нет.
- Ночь: нет выгрузки → `waiting` без алерта; две базы по очереди в окне; сбой одной не гасит чат/соседей и не публикует мусор.

**Не входит:** поколения индексов / blue-green; универсальный Windows-installer; переписывание индексаторов; установка Docker/systemd скриптом kit; переустановка живого стенда; дашборд/API управления без абзаца в §E.

---

## 1. Что строим (стенд / kit сейчас)

Один внутренний веб-сервис для аналитиков: метаданные, BSL; опционально Confluence, SDMS, MDD, dns-docs.

- Git — только изменения (fetch + FF).
- Индексаторы — дельта по возможности; FULL только по контракту индексатора.
- Одна рабочая копия и одни индексы; **вторых поколений нет**.
- Multi-db: после частичной индексации отключать только затронутый инструмент; непроверенный индекс не опубликован.
- Живые Open WebUI и OmniRoute сохранить; reinstall чат-слоя в миграцию **не** входит.

Skills/Tools в комплекте — markdown в `integrations/skills/` и код в `integrations/tools/` (не отдельный продукт). Запрет `kb`/`mdm` в validate — legacy feature-flags, не профили `databases.*` v2.

Принятые решения чат-слоя (контракт в skills/tools, не отдельные design-md): skill `brainstorming`; MCP `dns-docs`; `rag.full_context=true` для вложений WebUI; hard-cap поиска SDMS/Confluence в tools выше soft-лимитов skills.

## 2. Принципы

1. Чиним то, что ломало стенд: DrvFs, portproxy, «git pull = успех».
2. Один оркестратор; PowerShell не дублирует git/index.
3. Одна копия данных; дельта по умолчанию.
4. Незавершённый индекс не маскировать успехом.
5. Contour multi-db: недоступен только затронутый инструмент; исходники сохранять для достройки.
6. Секреты не в образе и не в argv.
7. Приоритет: штатная ночь, восстановление, понятная ошибка, изоляция баз.
8. Чат-слой не трогать без явного задания.

## 3. Стек и пути

| Слой | Решение |
| --- | --- |
| Хост (целевой) | Linux + Docker + systemd |
| Хост (живой стенд) | Windows 11 + WSL2 |
| Данные | `/srv/ai-contour/` (на стенде также `/srv/ai2`) |
| Sync | Python + `ai-contour.timer` |
| Состояние | SQLite под `/srv/ai-contour/state/`, lock под `locks/` |
| Пакет | `/opt/ai-contour/`, `/etc/ai-contour/contour.yaml`, `bootstrap.sh` |

Живой стенд: префикс `ai2-*`, projects/тома — факт в [STATUS.md](STATUS.md). Не создавать пустой project `ai-contour` поверх живых томов без явного задания.

Код: `controller/`. Адаптеры: `integrations/`. Stand gates: `checks/`. Vendor: `compose/`. Overlays: `deploy-ai2/`.

## 4. Конфиг (суть)

См. [contour.example.yaml](contour.example.yaml). Ключевое:

- окно старта `01:30–06:00` `Asia/Vladivostok`; вне окна — `deferred`; `schedule.observe_deadline: "07:00"` — предел наблюдения за писателем (см. §6.7);
- IdleProbe: `contour.idle_bsl` (in-process); content probes bash не нужны — `verify_index_health`;
- порядок ночи: package (без graph → с graph) → git; не полагаться на порядок ключей YAML;
- `METADATA_MAX_ITERATIONS=1` (оверлей УБД) — trade-off стабильности ночи;
- `duration_warn_seconds: null` не hard-stop;
- `alert.command` — один канал, текст на stdin;
- `kb` / `mdm` в legacy v1 flags — ошибка validate.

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
3. **Close reads (graph и code_index — только мета-флаги):** `reads_close_requested:<db>:<layer>` / `reads_closed:<db>:<layer>`. Контейнер graph MCP **не** останавливается (`docker stop` убран); BSL **не** отключается от WebUI-сети. `open_layer("graph")`: если graph MCP остановлен извне — `docker start`, затем флаги сбрасываются. Источник истины о свежести — `database_state.lifecycle_status`, `layer_state`, `published_revision`, `ownership_report`. IdleProbe: `contour.idle_bsl`. Не `daemon stop` / не `docker stop bsl-indexer`.
   **Torn read:** граф считается в RAM (MCP отдаёт вчерашний); короткая запись Neo4j (~5 мин) может быть `degraded` по `ownership_report` — осознанный компромисс вместо `docker stop` MCP.
4. Watcher: не вырезать `[[paths]]` из `daemon.toml`. Heal `.bak` при повреждении toml.
5. **Activate = in-place** (git checkout / mirror) — тот же inode. Preserve `.code-index`.
6. После activate: assert mount `/repos/SRC`; **`docker restart` только если assert упал**.
7. Index на стабильном дереве; BSL без `--force` из лога; graph FULL только exit **3**. BSL: единственный писатель `index.db` — демон; Contour ждёт `ready` (≥2 опроса) и `stats files > 0`, не вызывает `docker exec … index|clean`.
   **Observe deadline:** окно гейтит только *старт*. Наблюдение ≤ `min(runtime.writer_max_observe_seconds, до observe_deadline)`; по исчерпании — `docker stop -t 30` писателя графа, job `failed` (`exit_code = -15`), `graph_full_needed=1`, прогон `deferred`. `--force-window` снимает окно и deadline (остаётся только `writer_max_observe_seconds`).
8. Verify; перед publish/open code_index — mount healthy + непустой `index.db`. Graph: `ownership_report.state == ok` (`ORPHAN_ALARM_PCT = 1.0%`). После `WriterStillAlive`/`WriteWindowClosed`/сбоя после activate `reads.open()` всегда; run → `deferred`/`failed`, публикации нет.
9. Prune legacy `*.prev-*` только если inode не смонтирован в BSL.
10. Успех только при согласованных индексах; иначе не `published`, алерт. Identity-gate recovery не блокирует git fetch, если upstream уже впереди.

## 7. Запреты

- Поколения / `active.json` / вторая копия индексов.
- `compose pull`/recreate open-webui/omniroute; `down -v`; новый project с пустыми томами чата.
- Cutover без PASS gates + drill бэкапа чат-слоя + явного разрешения.
- Открыть MCP после bind-swap без reconcile индексов на одном SHA.
- Секреты в доках / логах / argv.

## 8. Приёмка стенда (кратко)

Существующий пользователь WebUI; те же модели; УБД-инструменты отвечают; вне окна запись не стартует; kill оркестратора не даёт второго писателя; failed → алерт; graph MCP не гасится `docker stop` на окно записи; BSL MCP не ампутировать от чата.

## 9. Статус

Текущие факты стенда и блокеры — только в [STATUS.md](STATUS.md). Без секретов и пересказа чата.

"""
PERF-8 — частичный fingerprint: что именно изменилось в выгрузке.
==================================================================

Задача. Сейчас fingerprint — одна сумма на всю выгрузку: изменился хоть
один байт, переиндексируется весь слой. Правка одного общего модуля стоит
столько же, сколько полная замена конфигурации, — около двух часов. На
вопрос «мне опять ждать два часа?» ответ был «да», и это неправильный
ответ.

Идея. Считать сумму не на выгрузку целиком, а **на каждый объект
метаданных и каждый модуль отдельно**. Тогда сравнение двух состояний даёт
не «изменилось / не изменилось», а конкретный список: что добавлено, что
изменено, что удалено. Дальше по этому списку работает точечное обновление
из `incremental.py`.

Чего это НЕ ускоряет. Обход дерева остаётся: чтобы узнать, что изменилось,
надо посмотреть на все файлы. Это те же 3–14 минут `stat` на виндовом
bind-mount, что и сейчас, — не лучше и не хуже. Экономия начинается после
обхода: вместо полной пересборки идёт работа только по изменившимся
единицам.

Граница честности. Слой 2 (граф вызовов) собирается ГЛОБАЛЬНЫМ фикс-пойнтом:
тип параметра в модуле A зависит от вызова в модуле B. Точечное обновление
такой сходимости не даёт — см. шапку `incremental.py`. Поэтому частичный
режим оставляет граф локально верным и глобально слегка отстающим, и это
надо не прятать, а измерять: сколько накоплено «долга» и когда пора
прогнать полную сборку. Для этого здесь считается `stale_debt`.

Где хранится состояние. В самом графе, на узлах, которые уже есть:
`:MetadataObject.fp` для объекта, `:Module.fp` для модуля. Отдельная
таблица файлов была бы третьим источником правды, который рано или поздно
разойдётся с графом; узел, которого нет в графе, — это ровно объект,
которого нет в индексе, и наоборот.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable, Optional

from bsl_parser import classify_bsl_path
from metadata_xml import KIND_BY_DIR, KIND_BY_ENG
from progress_log import ProgressLogger

log = logging.getLogger(__name__)

# Ключ для файлов, которые не принадлежат ни объекту, ни модулю:
# Configuration.xml, DefinedTypes на верхнем уровне и прочее корневое.
# Их изменение затрагивает конфигурацию целиком, поэтому такой ключ —
# сигнал «частичным обновлением не обойтись».
ROOT_KEY = "_root"

# ─── Режимы отпечатка (PERF-3; двойник в graph_writer — форматы строк
#     обязаны совпадать, это контролирует test_matches_indexer_exactly) ───
#
# FP_MODE_CONTENT — по sha256 содержимого. Дефолт с 2026-10-26: mtime
#                   ненадёжен там, где дерево перестейджируется (git clone
#                   --no-hardlinks / копирование) — contour делает это
#                   каждую ночь, и stat-режим превращался в «изменились
#                   корневые файлы» → FULL ~3 ч на неизменных данных.
# FP_MODE_STAT    — по (путь, размер, mtime_ns). Opt-out для легаси
#                   «дерево лежит на месте» + windows bind-mount, где
#                   чтение гигабайта стоило 12 минут.
FP_MODE_STAT = "stat"
FP_MODE_CONTENT = "content"

_STAT_TRUTHY = ("1", "true", "yes", "y", "on")

# ─── Релиз 2: opt-in дельта Configuration.xml ────────────────────────────
#
# METADATA_PARTIAL_CONFIG_XML (по умолчанию ВЫКЛЮЧЕН). Выключен — любая
# правка корневых файлов (ROOT_KEY) = FULL, как и раньше. Включён —
# Configuration.xml раскладывается на ChildObjects и «остальные свойства
# корня»; инкрементально обрабатывается только дельта ChildObjects.
PARTIAL_CONFIG_XML_ENV = "METADATA_PARTIAL_CONFIG_XML"

# Узел :Fingerprint с последним принятым снимком Configuration.xml. Префикс
# НЕ начинается с FP_CHUNK_PREFIX, поэтому write_stored не считает его
# «лишним куском» и не удаляет.
CONFIG_SNAPSHOT_KIND = "partial_config_xml"
CONFIG_SNAPSHOT_VERSION = 1

# Корневые XML, правка которых не требует переиндексации сама по себе:
# Configuration.xml разбирается отдельно, ConfigDumpInfo.xml — служебный
# список версий выгрузки (не содержит данных, которые читает индексатор).
_CONFIG_FILE = "Configuration.xml"
_CONFIG_DUMP_INFO_FILE = "ConfigDumpInfo.xml"


def partial_config_xml_enabled(flag: Optional[bool] = None) -> bool:
    """Явный флаг важнее env; без него — METADATA_PARTIAL_CONFIG_XML (false)."""
    if flag is not None:
        return bool(flag)
    return os.environ.get(PARTIAL_CONFIG_XML_ENV, "").strip().lower() in _STAT_TRUTHY


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _canon_props(el, parent_local: str, out: list) -> None:
    """Канонический обход всего дерева, КРОМЕ Configuration/ChildObjects."""
    name = _local(el.tag)
    if name == "ChildObjects" and parent_local == "Configuration":
        return
    attrs = sorted((_local(k), v) for k, v in el.attrib.items())
    out.append([name, attrs, (el.text or "").strip()])
    out.append("(")
    for ch in el:
        _canon_props(ch, name, out)
    out.append(")")


def parse_configuration_xml(path) -> Optional[dict]:
    """
    Configuration.xml → `{"children": [[kind, name], …], "props_hash": sha256}`.

    `children` — отсортированное множество пар (вид, имя) из ChildObjects;
    `props_hash` — хеш всего остального (uuid, InternalInfo, Properties:
    режим совместимости, языки, глобальные настройки…). None, если файл
    не читается или не разбирается: вызывающий обязан трактовать это как FULL.
    """
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as e:
        log.warning("Configuration.xml не разобран (%s) — дельта невозможна", e)
        return None
    cfg = root if _local(root.tag) == "Configuration" else next(
        (c for c in root if _local(c.tag) == "Configuration"), None)
    if cfg is None:
        return None
    children = set()
    for co in cfg:
        if _local(co.tag) != "ChildObjects":
            continue
        for ch in co:
            kind, name = _local(ch.tag), (ch.text or "").strip()
            if kind and name:
                children.add((kind, name))
    canon: list = []
    _canon_props(root, "", canon)
    props_hash = hashlib.sha256(
        json.dumps(canon, ensure_ascii=False, separators=(",", ":"))
        .encode("utf-8")).hexdigest()
    return {"children": sorted([k, n] for k, n in children),
            "props_hash": props_hash}


def child_owner_id(kind: str, name: str) -> Optional[str]:
    """(Catalog, Контрагенты) → "Catalog.Контрагенты"; None для видов, которые
    индексатор не читает (Language, Role, Subsystem…) — их дельта безвредна."""
    if kind not in KIND_BY_ENG:
        return None
    return f"{KIND_BY_ENG[kind][1]}.{name}"


def _fp_strict_from_env(strict: Optional[bool]) -> bool:
    """Свести (strict, env) в один флаг: True=content, False=stat.

    None → контент по умолчанию, stat только при METADATA_FINGERPRINT_STAT.
    Явный strict форсирует режим поверх env — как в graph_writer.
    """
    if strict is not None:
        return bool(strict)
    env = os.environ.get("METADATA_FINGERPRINT_STAT", "")
    return env.strip().lower() not in _STAT_TRUTHY


def _sha256_file(p, chunk: int = 65536) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def owner_of(rel_path: str) -> Optional[str]:
    """
    Кому принадлежит файл: id объекта метаданных, id модуля или ROOT_KEY.

    Возвращает None для файлов, которые индексатор всё равно не читает
    (картинки, макеты в бинарном виде и т. п.) — их изменение не должно
    вызывать переиндексацию.

    Разбор путей не дублируется: используются те же `classify_bsl_path` и
    таблица `KINDS`, что и в самом индексаторе. Своя копия правил рано или
    поздно разошлась бы с настоящей — ровно тот класс дефектов, который
    Заход 4 разбирал пять раз подряд.
    """
    rel = rel_path.replace("\\", "/")
    parts = rel.split("/")
    if parts and parts[0] == "tests-extension":
        parts = parts[1:]
    if not parts:
        return None

    low = rel.lower()

    # ─ BSL: модуль ─
    if low.endswith(".bsl"):
        info = classify_bsl_path(rel)
        return info[0] if info else None

    if not low.endswith(".xml"):
        return None

    # ─ Верхнеуровневый XML объекта: Catalogs/Контрагенты.xml ─
    if len(parts) == 2 and parts[0] in KIND_BY_DIR:
        return f"{KIND_BY_DIR[parts[0]][1]}.{parts[1][:-4]}"

    # ─ Вложенный XML внутри объекта: Catalogs/Контрагенты/Forms/…/Form.xml ─
    #
    # Принадлежит РОДИТЕЛЬСКОМУ объекту, а не сам по себе: формы и макеты
    # описаны в верхнем XML, отдельными объектами не являются. Их правка
    # обязана перестраивать родителя — иначе изменение реквизитов формы
    # (а их читает резолвер, см. FIX-4.1) осталось бы незамеченным.
    if len(parts) > 2 and parts[0] in KIND_BY_DIR:
        return f"{KIND_BY_DIR[parts[0]][1]}.{parts[1]}"

    # ─ Корневые файлы конфигурации ─
    if len(parts) == 1:
        return ROOT_KEY

    return None


def is_upsertable(rel_path: str) -> bool:
    """
    Умеет ли `incremental.upsert_file` обработать этот файл.

    Точечное обновление принимает только .bsl и ВЕРХНЕУРОВНЕВЫЙ XML объекта
    (`Catalogs/Контрагенты.xml`). Вложенные XML — формы, макеты — не
    самостоятельные объекты: они описаны внутри верхнего XML, и
    upsert_xml_file возвращает по ним `skipped`.

    Отсеиваем их заранее, а не отправляем в базу ради отказа: у одной
    обработки таких файлов бывает десяток, и каждый — лишний круг по сети
    плюс строка в логе о том, что всё идёт по плану.

    На полноту обновления это не влияет. Правка формы меняет отпечаток
    РОДИТЕЛЬСКОГО объекта (см. owner_of), а вместе с ним переобновляются и
    модули форм — там и читаются реквизиты формы, которые нужны резолверу.
    """
    rel = rel_path.replace("\\", "/")
    low = rel.lower()
    if low.endswith(".bsl"):
        return True
    if not low.endswith(".xml"):
        return False
    parts = rel.split("/")
    if parts and parts[0] == "tests-extension":
        parts = parts[1:]
    return len(parts) == 2 and parts[0] in KIND_BY_DIR


def scan_workspace(root: Path, keep_files: bool = False,
                   strict: Optional[bool] = None,
                   config_xml: Optional[bool] = None
                   ) -> tuple[dict[str, str], dict]:
    """
    Один обход дерева → отпечаток на каждого владельца.

    Возвращает `({owner_id: sha256}, meta)`. `strict`/env задают режим
    (content/stat, см. FP_MODE_*): по умолчанию content — stat-кортеж с
    mtime ломается на рестейджинге дерева (clone/копия каждую ночь).

    `keep_files=True` дополнительно кладёт в meta раскладку
    `{owner_id: [relpath, …]}`. Нужна применению плана: чтобы обновить
    изменившуюся единицу, надо знать её файлы, а второй обход ради этого
    стоил бы ещё три минуты. 53 785 путей в памяти — несколько мегабайт,
    несопоставимо дешевле.
    """
    t0 = time.monotonic()
    want_config = partial_config_xml_enabled(config_xml)
    other_root: dict[str, str] = {}
    content_mode = _fp_strict_from_env(strict)
    mode = FP_MODE_CONTENT if content_mode else FP_MODE_STAT
    per_owner: dict[str, list[str]] = {}
    # PERF-8b. Заодно копим строки для ОБЩЕГО fingerprint'а по расширениям —
    # того самого, на который смотрит indexer.py.
    #
    # Зачем. Частичное обновление не трогало ключи `metadata_xml` и
    # `bsl_source`, поэтому следующий старт контейнеров видел расхождение и
    # запускал полную двухчасовую переиндексацию — отменяя всю экономию.
    # Считать их отдельным проходом значило бы платить второй обход диска
    # (те же 3–12 минут), а данные для них собираются здесь же.
    #
    # ВАЖНО: в общий отпечаток входят ВСЕ файлы с расширением, включая те,
    # у которых нет владельца (их 2 625). Иначе значение не совпало бы с
    # тем, что считает индексер, и расхождение осталось бы вечным.
    global_lines: dict[str, list[str]] = {".xml": [], ".bsl": []}
    files = skipped = 0
    total_bytes = 0

    stack = [(str(root), "")]
    while stack:
        current, prefix = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as e:
            log.warning("частичный fingerprint: каталог недоступен: %s (%s)",
                        current, e)
            continue
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append((entry.path, rel + "/"))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                low = rel.lower()
                suffix = ".xml" if low.endswith(".xml") else (
                    ".bsl" if low.endswith(".bsl") else None)
                if suffix is None:
                    continue
                st = entry.stat(follow_symlinks=False)
                owner = owner_of(rel)
            except OSError:
                continue

            if content_mode:
                try:
                    token = _sha256_file(entry.path)
                except OSError:
                    continue
                line = f"{rel}\t{token}"
            else:
                # st_mtime_ns, а не st_mtime: float-секунды на некоторых
                # файловых системах теряют наносекунды.
                line = f"{rel}\t{st.st_size}\t{st.st_mtime_ns}"
            global_lines[suffix].append(line)

            # Релиз 2: корневые XML, кроме Configuration/ConfigDumpInfo, — это
            # «неизвестные» файлы; их токены нужны, чтобы заметить правку.
            if (want_config and owner == ROOT_KEY and suffix == ".xml"
                    and rel not in (_CONFIG_FILE, _CONFIG_DUMP_INFO_FILE)):
                other_root[rel] = line.split("\t", 1)[1]

            if owner is None:
                skipped += 1
                continue
            files += 1
            total_bytes += st.st_size
            per_owner.setdefault(owner, []).append(line)

    digests = {}
    for owner, lines in per_owner.items():
        lines.sort()
        digests[owner] = hashlib.sha256(
            "\n".join(lines).encode("utf-8")).hexdigest()

    global_digests = {}
    for suffix, lines in global_lines.items():
        lines.sort()
        global_digests[suffix] = hashlib.sha256(
            "\n".join(lines).encode("utf-8")).hexdigest()

    meta = {
        "mode":        mode,
        "owners":      len(digests),
        "files":       files,
        "skipped":     skipped,
        "bytes":       total_bytes,
        "elapsed_sec": time.monotonic() - t0,
        # PERF-8b: значения для ключей metadata_xml / bsl_source индексера.
        "global_digests": global_digests,
    }
    if want_config:
        snap = parse_configuration_xml(Path(root) / _CONFIG_FILE)
        if snap is not None:
            snap = {"v": CONFIG_SNAPSHOT_VERSION, **snap,
                    "other_root": dict(sorted(other_root.items()))}
        meta["config_snapshot"] = snap
    if keep_files:
        meta["files_by_owner"] = {
            owner: sorted(line.split("\t", 1)[0] for line in lines)
            for owner, lines in per_owner.items()
        }
    return digests, meta


def dependent_owners(owner: str, all_owners: Iterable[str]) -> list[str]:
    """
    Кого ещё придётся перестроить вместе с этой единицей.

    Обновление XML объекта сносит его срез целиком — вместе с узлами его
    модулей (`_clear_meta_object_slice` удаляет всё по префиксу id). Значит
    после перестройки объекта надо заново залить и его модули, даже если
    сами модули не менялись. Без этого правка одного реквизита справочника
    молча уносила бы весь его код из графа.

    Для модуля зависимых нет: модуль обновляется сам по себе.
    """
    if "." not in owner:
        return []
    # Модуль? Тогда зависимых нет.
    tail = owner.rsplit(".", 1)[-1]
    if tail in ("ObjectModule", "ManagerModule") or ".Form." in owner:
        return []
    if owner.startswith("CommonModule."):
        return []
    prefix = owner + "."
    return sorted(o for o in all_owners if o.startswith(prefix))


class ChangePlan:
    """
    Что делать с выгрузкой: список добавленного, изменённого и удалённого.

    `full_reindex_reason` заполнен, когда частичным обновлением обойтись
    нельзя. Отдельное поле, а не исключение: вызывающий должен видеть и
    причину, и сам список — по нему понятно, почему решение такое.
    """

    def __init__(self, added: set[str], changed: set[str], removed: set[str],
                 reason: Optional[str] = None):
        self.added = added
        self.changed = changed
        self.removed = removed
        self.full_reindex_reason = reason
        # Релиз 2: дельта ChildObjects, если план построен по снимку
        # Configuration.xml (флаг METADATA_PARTIAL_CONFIG_XML). None — иначе.
        self.config_delta: Optional[dict] = None

    @property
    def total(self) -> int:
        return len(self.added) + len(self.changed) + len(self.removed)

    @property
    def touched(self) -> set[str]:
        return self.added | self.changed | self.removed

    def as_dict(self) -> dict:
        return {
            "added":   sorted(self.added),
            "changed": sorted(self.changed),
            "removed": sorted(self.removed),
            "total":   self.total,
            "full_reindex_reason": self.full_reindex_reason,
            "config_delta": self.config_delta,
        }

    def summary(self) -> str:
        if self.full_reindex_reason:
            return f"полная переиндексация: {self.full_reindex_reason}"
        if not self.total:
            return "изменений нет"
        return (f"изменений {self.total}: добавлено {len(self.added)}, "
                f"изменено {len(self.changed)}, удалено {len(self.removed)}")


def _config_delta(current_config: Optional[dict], stored_config: Optional[dict],
                  current: dict[str, str]):
    """
    Дельта Configuration.xml (только при включённом флаге).

    Возвращает `(child_added, child_removed)` — множества id владельцев, либо
    строку — причину полной переиндексации. Инкрементально можно, ТОЛЬКО если:
    есть оба снимка, хеш остальных свойств корня и прочие корневые *.xml
    не менялись, а дельта ChildObjects согласована с файлами выгрузки.
    ConfigDumpInfo.xml в снимок не входит — его правка сама по себе не FULL.
    """
    if not current_config:
        return "Configuration.xml текущей выгрузки не разобран — дельта невозможна"
    if not stored_config:
        return "снимка прошлой Configuration.xml в графе нет — дельта невозможна"
    if current_config.get("props_hash") != stored_config.get("props_hash"):
        return "изменились корневые свойства Configuration.xml (не ChildObjects)"
    if (current_config.get("other_root") or {}) != (stored_config.get("other_root") or {}):
        return "изменились прочие корневые XML вне белого списка"

    def owners(snap):
        out = {}
        for kind, name in snap.get("children") or []:
            oid = child_owner_id(kind, name)
            if oid:
                out[oid] = (kind, name)
        return set(out)

    now, was = owners(current_config), owners(stored_config)
    child_added, child_removed = now - was, was - now
    # Согласованность с файлами: иначе инкремент разойдётся с FULL.
    for o in sorted(child_removed):
        if o in current:
            return f"{o} убран из ChildObjects, но его файлы остались в выгрузке"
    for o in sorted(child_added):
        if o not in current:
            return f"{o} добавлен в ChildObjects, но его файлов в выгрузке нет"
    return child_added, child_removed


def build_plan(current: dict[str, str], stored: dict[str, str],
               max_partial: int = 0, *,
               current_config: Optional[dict] = None,
               stored_config: Optional[dict] = None,
               partial_config_xml: Optional[bool] = None) -> ChangePlan:
    """
    Сравнивает текущее состояние с сохранённым.

    `max_partial` — порог, выше которого частичное обновление теряет смысл:
    если поменялась половина конфигурации, полная пересборка и быстрее, и
    даёт корректный глобальный резолв. 0 — без порога.

    Пустое сохранённое состояние — не «всё добавлено», а «мы ничего не
    знаем»: первый прогон обязан быть полным, иначе слой 2 соберётся из
    несвязанных кусков.
    """
    if not stored:
        return ChangePlan(set(), set(), set(),
                          reason="сохранённого состояния нет — первая индексация")

    cur_keys, old_keys = set(current), set(stored)
    added = cur_keys - old_keys
    removed = old_keys - cur_keys
    changed = {k for k in (cur_keys & old_keys) if current[k] != stored[k]}

    config_delta = None
    if ROOT_KEY in (added | changed):
        if not partial_config_xml_enabled(partial_config_xml):
            return ChangePlan(added, changed, removed,
                              reason="изменились корневые файлы конфигурации")
        # Релиз 2. Корень как единица не обрабатывается; вместо него —
        # дельта ChildObjects, если все условия выполнены.
        if ROOT_KEY in added:
            return ChangePlan(added, changed, removed,
                              reason="корневого состояния в графе не было")
        delta = _config_delta(current_config, stored_config, current)
        if isinstance(delta, str):
            return ChangePlan(added, changed, removed, reason=delta)
        child_added, child_removed = delta
        changed.discard(ROOT_KEY)
        added |= child_added
        changed -= child_added
        removed |= child_removed
        config_delta = {"added": sorted(child_added),
                        "removed": sorted(child_removed)}

    plan = ChangePlan(added, changed, removed)
    plan.config_delta = config_delta
    if max_partial and plan.total > max_partial:
        plan.full_reindex_reason = (
            f"изменилось {plan.total} единиц при пороге {max_partial} — "
            f"полная пересборка быстрее и даёт корректный глобальный резолв")
    return plan


# ─── Хранение состояния в графе ───────────────────────────────────────────


# ─── Хранение: один блок JSON, а не свойство на каждом узле ──────────────
#
# Как было и почему не сработало. Отпечаток каждого владельца писался
# свойством `fp` на его собственный узел. Звучало красиво — «граф сам себе
# реестр», — но означало 24 795 поисков по индексу на каждое сохранение.
# Первая версия делала это ещё и запросом без метки (PERF-4 в третий раз),
# вторая — с метками, но всё равно упиралась в таймаут: 500 строк не
# уложились в 600 секунд при том, что чтение отвечает за 0,1 с.
#
# Ошибка была не в запросе, а в решении. Я выбрал схему по признаку
# «элегантно», не посчитав, во что она обходится. 24 795 обращений к базе
# ради данных, которые нужны целиком и всегда сразу, — это не реестр, это
# перебор.
#
# Как стало. Весь набор отпечатков — один JSON, разложенный по нескольким
# служебным узлам :Fingerprint. Чтение — один запрос, запись — несколько
# (по числу кусков). Метка :Fingerprint уже имеет констрейнт на `kind`,
# то есть индекс; ничего нового в схему не добавляется.
#
# Что теряется. Отпечаток больше не исчезает сам вместе с удалённым узлом.
# Это и не нужно: удаление определяется сравнением ключей набора с текущим
# обходом — ровно так работает build_plan, — а не наличием узла.

FP_CHUNK_PREFIX = "partial_owners_"

# Владельцев на один узел. 5 000 записей — это около 600 КБ JSON:
# достаточно крупно, чтобы кусков было мало, и достаточно скромно, чтобы
# не упереться в лимиты payload и в память при разборе.
FP_CHUNK_SIZE = 5000

READ_CHUNKS_CYPHER = """
MATCH (n:Fingerprint) WHERE n.kind STARTS WITH $prefix
RETURN n.kind AS kind, n.data AS data
ORDER BY n.kind
"""

WRITE_CHUNK_CYPHER = """
MERGE (n:Fingerprint {kind: $kind})
SET n.data = $data, n.updated_at = timestamp()
RETURN count(*) AS written
"""

DROP_EXTRA_CHUNKS_CYPHER = """
MATCH (n:Fingerprint) WHERE n.kind STARTS WITH $prefix AND NOT n.kind IN $keep
DELETE n
RETURN count(*) AS dropped
"""


def read_stored(neo) -> dict[str, str]:
    """Отпечатки, сохранённые при прошлом прогоне. Один запрос."""
    rows = neo.rows(READ_CHUNKS_CYPHER, {"prefix": FP_CHUNK_PREFIX})
    out: dict[str, str] = {}
    for r in rows:
        raw = r.get("data")
        if not raw:
            continue
        try:
            out.update(json.loads(raw))
        except (ValueError, TypeError) as e:
            # Битый кусок не должен выглядеть как «этих объектов не было»:
            # тогда план показал бы их как новые и спровоцировал лишнюю
            # работу. Честнее сказать и потребовать полного прогона.
            log.warning("Кусок отпечатков %s не читается (%s) — состояние "
                        "неполное, потребуется полная переиндексация",
                        r.get("kind"), e)
    return out


READ_CONFIG_SNAPSHOT_CYPHER = """
MATCH (n:Fingerprint {kind: $kind})
RETURN n.data AS data
"""


def read_config_snapshot(neo) -> Optional[dict]:
    """Последний принятый снимок Configuration.xml или None (нет/битый)."""
    rows = neo.rows(READ_CONFIG_SNAPSHOT_CYPHER, {"kind": CONFIG_SNAPSHOT_KIND})
    for r in rows or []:
        raw = r.get("data")
        if not raw:
            continue
        try:
            snap = json.loads(raw)
        except (ValueError, TypeError) as e:
            log.warning("Снимок Configuration.xml не читается (%s) — "
                        "дельта невозможна, потребуется FULL", e)
            return None
        if isinstance(snap, dict) and snap.get("v") == CONFIG_SNAPSHOT_VERSION:
            return snap
        return None
    return None


def write_config_snapshot(neo, snapshot: dict) -> None:
    payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"),
                         sort_keys=True)
    neo.rows(WRITE_CHUNK_CYPHER, {"kind": CONFIG_SNAPSHOT_KIND, "data": payload})


def write_stored(neo, digests: dict[str, str],
                 chunk_size: int = FP_CHUNK_SIZE,
                 config_snapshot: Optional[dict] = None) -> dict:
    """
    Сохраняет весь набор отпечатков. Возвращает статистику записи.

    Пишется набор ЦЕЛИКОМ, а не только изменившееся: он и читается целиком,
    а частичная запись означала бы, что при сбое посреди прогона состояние
    останется несогласованным — часть ключей от старого обхода, часть от
    нового. Различить такое потом нечем.
    """
    keys = sorted(digests)
    chunks = [keys[i:i + chunk_size] for i in range(0, len(keys), chunk_size)]

    written_chunks = 0
    kept: list[str] = []
    for idx, keys_chunk in enumerate(chunks):
        kind = f"{FP_CHUNK_PREFIX}{idx:03d}"
        payload = json.dumps({k: digests[k] for k in keys_chunk},
                             ensure_ascii=False, separators=(",", ":"))
        neo.rows(WRITE_CHUNK_CYPHER, {"kind": kind, "data": payload})
        kept.append(kind)
        written_chunks += 1

    # Набор мог сократиться — лишние куски от прошлого раза убираем, иначе
    # в состоянии остались бы владельцы, которых давно нет.
    dropped = 0
    rows = neo.rows(DROP_EXTRA_CHUNKS_CYPHER,
                    {"prefix": FP_CHUNK_PREFIX, "keep": kept})
    if rows:
        dropped = rows[0].get("dropped") or 0

    # Релиз 2: снимок Configuration.xml пишется тем же шагом, что и набор —
    # одна «точка принятия» состояния. None (флаг выключен) — ничего не трогаем.
    if config_snapshot is not None:
        write_config_snapshot(neo, config_snapshot)

    return {"sent": len(keys), "written": len(keys),
            "chunks": written_chunks, "dropped_chunks": dropped,
            "missing_count": 0}


STALE_DEBT_CYPHER = """
MATCH (cs:CallSite) WHERE cs.reason = 'stale_after_incremental'
RETURN count(cs) AS debt
"""


def stale_debt(neo) -> int:
    """
    Сколько callsite'ов помечено устаревшими после точечных обновлений.

    Это и есть «долг» частичного режима, выраженный числом. Пока его не
    измеряли, понять, насколько граф отстал от истины, было нечем — и
    единственным честным ответом оставалось «прогоняйте полную сборку на
    всякий случай».
    """
    rows = neo.rows(STALE_DEBT_CYPHER)
    return rows[0]["debt"] if rows else 0

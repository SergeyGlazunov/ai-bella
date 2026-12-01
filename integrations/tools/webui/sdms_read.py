"""
title: SDMS (read)
author: system_analytics
version: 1.3.0
license: MIT
description: SDMS DNS Shop — чтение задач, ВЗ, комментариев, вложений и заявок ЗР. JWT и email пользователя в UserValves. Без записи. Скриншоты заявки описывает sdms_describe_images. Hard-cap: children≤50, comment page≤5.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from pydantic import BaseModel, Field

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Hard caps (skill soft-limits are lower — see integrations/skills/webui/sdms.md)
MAX_CHILDREN = 50
MAX_COMMENT_PAGE = 5
IMAGE_MIME = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/webp": "image/webp",
    "image/gif": "image/gif",
}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VISION_PROMPT = (
    "Опиши скриншот из заявки SDMS. Перечисли видимые поля, значения, "
    "сообщения об ошибках и то, что выделено или обведено. "
    "Не добавляй текст, которого на изображении нет."
)


class _ImgCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "img":
            return
        attr = {key.lower(): (value or "") for key, value in attrs}
        src = attr.get("src", "").strip()
        if src:
            self.found.append((src, attr.get("alt", "").strip()))


def _host_is_fetchable(hostname: str) -> bool:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _absolutize(src: str, web_origin: str) -> str:
    text = (src or "").strip()
    if text.startswith("data:image/"):
        return text
    origin = (web_origin or "").rstrip("/")
    if text.startswith("//") and origin:
        scheme = urlparse(origin).scheme or "https"
        return f"{scheme}:{text}"
    if text.startswith("/") and origin:
        return origin + text
    return text


def _name_from_url(url: str, alt: str, index: int) -> str:
    if alt:
        return alt
    path = urlparse(url).path if not url.startswith("data:") else ""
    leaf = path.rsplit("/", 1)[-1].strip()
    return leaf or f"screenshot-{index}"


def extract_html_images(html: str, web_origin: str) -> tuple[list[dict], list[dict]]:
    """Картинки из <img src>: data:image и http(s). #download и чужие адреса — в skipped."""
    parser = _ImgCollector()
    try:
        parser.feed(html or "")
    except Exception as exc:
        return [], [{"reason": f"HTML описания не разобран: {type(exc).__name__}"}]
    allowed_host = (urlparse(web_origin).hostname or "").lower()
    selected: list[dict] = []
    skipped: list[dict] = []
    for index, (src, alt) in enumerate(parser.found, start=1):
        url = _absolutize(src, web_origin)
        name = _name_from_url(url, alt, index)
        if "#download-" in url.lower():
            skipped.append({"name": name, "reason": "ссылка #download открывается только в браузере"})
            continue
        if url.startswith("data:image/"):
            selected.append({"source": "description", "name": name, "url": url})
            continue
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            skipped.append({"name": name, "reason": "адрес картинки не http(s) и не data:image"})
            continue
        host = parsed.hostname.lower()
        if host != allowed_host and not _host_is_fetchable(host):
            skipped.append({"name": name, "reason": "адрес картинки не скачиваем"})
            continue
        selected.append({"source": "description", "name": name, "url": url})
    return selected, skipped


def _file_ext(item: dict) -> str:
    ext = str(item.get("extension") or "").lower().lstrip(".")
    if ext:
        return "." + ext
    for key in ("name", "url", "downloadUrl"):
        leaf = str(item.get(key) or "").split("?", 1)[0].rsplit("/", 1)[-1]
        if "." in leaf:
            return "." + leaf.rsplit(".", 1)[-1].lower()
    return ""


def _file_http_url(item: dict) -> str:
    for key in ("url", "downloadUrl"):
        value = str(item.get(key) or "").strip()
        if value.lower().startswith(("http://", "https://")) and "#download-" not in value.lower():
            return value
    return ""


def select_file_images(files: list) -> tuple[list[dict], list[dict]]:
    selected: list[dict] = []
    skipped: list[dict] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "file")
        ext = _file_ext(item)
        url = _file_http_url(item)
        if ext not in IMAGE_EXT:
            continue
        if not url:
            skipped.append({"name": name, "reason": "нет прямой ссылки, байты по Bearer не скачиваются"})
            continue
        selected.append({"source": "file", "name": name, "url": url})
    return selected, skipped


def merge_image_refs(
    html_images: list[dict], file_images: list[dict], limit: int = MAX_IMAGES
) -> tuple[list[dict], list[dict]]:
    chosen: list[dict] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for ref in html_images + file_images:
        url = ref["url"]
        if url in seen:
            continue
        seen.add(url)
        if len(chosen) >= limit:
            skipped.append({"name": ref["name"], "reason": f"лимит {limit} картинок"})
            continue
        chosen.append(ref)
    return chosen, skipped


def sniff_image(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_data_image(url: str) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
    header, sep, payload = url.partition(",")
    if not sep or not header.startswith("data:image/") or "base64" not in header:
        return None, None, "data URI не base64-картинка"
    mime = header[5:].split(";", 1)[0].lower()
    if mime not in IMAGE_MIME:
        return None, None, "тип картинки не поддерживается"
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return None, None, "битый base64"
    if len(raw) > MAX_IMAGE_BYTES:
        return None, None, "больше 4 МБ"
    sniffed = sniff_image(raw)
    if sniffed is None:
        return None, None, "содержимое не картинка"
    return raw, sniffed, None


def card_html_and_guid(parsed: dict) -> tuple[str, str]:
    data = parsed.get("data")
    if not isinstance(data, dict):
        data = parsed
    html = data.get("description") if isinstance(data.get("description"), str) else ""
    guid = ""
    for key in ("guid", "id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            guid = value.strip()
            break
    return html, guid


def file_items(parsed: dict) -> list:
    data = parsed.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def api_failed(parsed: dict) -> bool:
    if parsed.get("error"):
        return True
    code = parsed.get("code")
    if code in (None, 0, "0"):
        return False
    return not isinstance(parsed.get("data"), (dict, list))


def vision_text(payload: dict) -> tuple[Optional[str], Optional[str]]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, "vision не вернул описание"
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, "vision не вернул описание"
    content = message.get("content")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        text = "\n".join(parts).strip()
    else:
        text = ""
    if not text:
        return None, "vision вернул пустое описание"
    return text, None


def describe_refs(
    refs: list[dict],
    download: Callable[[str], tuple[Optional[bytes], Optional[str], Optional[str]]],
    vision: Callable[[bytes, str], tuple[Optional[str], Optional[str]]],
) -> list[dict]:
    images = []
    for ref in refs:
        item = {"source": ref["source"], "name": ref["name"]}
        data, mime, error = download(ref["url"])
        if error or data is None or mime is None:
            item["error"] = error or "картинка не скачалась"
            images.append(item)
            continue
        text, vision_error = vision(data, mime)
        if vision_error or not text:
            item["error"] = vision_error or "vision не вернул описание"
        else:
            item["description"] = text
        images.append(item)
    return images


class Tools:
    class Valves(BaseModel):
        sdms_base_url: str = Field(
            default="http://sdms.dns-shop.ru/services/hs/api",
            description="Base URL SDMS HTTP API without trailing slash",
        )
        sdms_web_url: str = Field(
            default="http://sdms.dns-shop.ru",
            description="Origin of SDMS web client (for file downloadUrl links)",
        )
        ssl_verify: bool = Field(
            default=True,
            description="Verify TLS certificates",
        )
        request_timeout_sec: int = Field(
            default=60,
            description="HTTP timeout seconds",
        )
        vision_model: str = Field(
            default="glm-5.3-flash",
            description="Vision-модель OmniRoute для sdms_describe_images. Нужна модель, которая принимает image. qwen3.8-flash-next картинку не видит.",
        )
        vision_base_url: str = Field(
            default="",
            description="База OmniRoute /v1. Пусто — OPENAI_API_BASE_URL контейнера",
        )
        vision_api_key: str = Field(
            default="",
            description="Ключ OmniRoute. Пусто — OPENAI_API_KEY контейнера",
            json_schema_extra={"input": {"type": "password"}},
        )

    class UserValves(BaseModel):
        sdms_token: str = Field(
            default="",
            description="Your SDMS API JWT (Мои настройки → Токен API)",
            json_schema_extra={"input": {"type": "password"}},
        )
        sdms_user_email: str = Field(
            default="",
            description=(
                "Your dns-shop.ru email in SDMS (e.g. Ivanov.II@dns-shop.ru). "
                "Stored once for comments and future tools (list_tasks, log_time, upload)."
            ),
        )

    def __init__(self) -> None:
        self.valves = self.Valves()
        self._user_id_cache: dict[str, str] = {}

    # ─── credentials ───────────────────────────────────────────────────

    def _uv(self, __user__: Optional[dict]) -> dict:
        if not __user__:
            return {}
        valves = __user__.get("valves")
        if valves is None:
            return {}
        if hasattr(valves, "model_dump"):
            return valves.model_dump()
        if isinstance(valves, dict):
            return valves
        try:
            return dict(valves)
        except Exception:
            out = {}
            for key in ("sdms_token", "sdms_user_email"):
                if hasattr(valves, key):
                    out[key] = getattr(valves, key)
            return out

    def _token(self, __user__: Optional[dict]) -> str:
        return (self._uv(__user__).get("sdms_token") or "").strip()

    def _email(self, __user__: Optional[dict]) -> str:
        return (self._uv(__user__).get("sdms_user_email") or "").strip()

    def _base(self) -> str:
        return (self.valves.sdms_base_url or "").rstrip("/")

    def _web(self) -> str:
        return (self.valves.sdms_web_url or "").rstrip("/")

    def _ssl_context(self):
        if self.valves.ssl_verify:
            return ssl.create_default_context()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _missing_creds(self, __user__: Optional[dict]) -> Optional[str]:
        if not self._token(__user__):
            return json.dumps(
                {
                    "error": "missing_token",
                    "message": (
                        "Заполни UserValves → sdms_token (JWT из SDMS → Мои настройки → Токен API)."
                    ),
                },
                ensure_ascii=False,
            )
        if not self._base():
            return json.dumps(
                {
                    "error": "missing_url",
                    "message": "Админ не задал Valves.sdms_base_url",
                },
                ensure_ascii=False,
            )
        return None

    def _request(
        self,
        method: str,
        path: str,
        __user__: Optional[dict],
        query: Optional[dict] = None,
        body: Optional[dict] = None,
    ) -> str:
        err = self._missing_creds(__user__)
        if err:
            return err

        url = self._base() + path
        if query:
            q = {k: v for k, v in query.items() if v is not None and v != ""}
            if q:
                url += "?" + urllib.parse.urlencode(q)

        headers = {
            "Authorization": f"Bearer {self._token(__user__)}",
            "Accept": "application/json",
            "User-Agent": "open-webui-sdms-tool/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(
                req,
                timeout=int(self.valves.request_timeout_sec),
                context=self._ssl_context(),
            ) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                    return json.dumps(parsed, ensure_ascii=False, indent=2)
                except Exception:
                    return json.dumps(
                        {"status": resp.status, "body": raw[:4000]},
                        ensure_ascii=False,
                    )
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            return json.dumps(
                {
                    "error": "http_error",
                    "status": e.code,
                    "reason": str(e.reason),
                    "body": err_body[:4000],
                },
                ensure_ascii=False,
                indent=2,
            )
        except Exception as e:
            return json.dumps(
                {"error": type(e).__name__, "message": str(e)},
                ensure_ascii=False,
            )

    def _parse(self, raw: str) -> dict:
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"data": data}
        except Exception:
            return {"error": "parse_error", "raw": raw[:1000]}

    def _resolve_user_id(self, __user__: Optional[dict]) -> Optional[str]:
        email = self._email(__user__)
        if not email:
            return None
        if email in self._user_id_cache:
            return self._user_id_cache[email]
        raw = self._request(
            "GET",
            f"/users/{urllib.parse.quote(email)}",
            __user__,
        )
        data = self._parse(raw)
        if data.get("error"):
            return None
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        uid = None
        if isinstance(payload, dict):
            uid = payload.get("id") or payload.get("guid")
        if isinstance(uid, str) and uid:
            self._user_id_cache[email] = uid
            return uid
        return None

    def _file_download_url(self, file_id: str) -> str:
        return f"{self._web()}/webclient/ru_RU/#download-{file_id}"

    def _list_object_files(self, object_type: str, object_id: str, __user__: dict) -> str:
        """Canonical file list: GET /files?objectType=&objectID= (replaces …/{id}/files)."""
        otype = (object_type or "").strip()
        oid = (object_id or "").strip()
        if not otype or not oid:
            return json.dumps(
                {
                    "error": "bad_args",
                    "message": "Нужны object_type и object_id (GUID)",
                },
                ensure_ascii=False,
            )
        raw = self._request(
            "GET",
            "/files",
            __user__,
            query={"objectType": otype, "objectID": oid},
        )
        return self._enrich_files(raw)

    def _enrich_files(self, raw: str) -> str:
        data = self._parse(raw)
        if data.get("error"):
            return raw
        files = data.get("data")
        if not isinstance(files, list):
            return raw
        enriched = []
        for f in files:
            if not isinstance(f, dict):
                enriched.append(f)
                continue
            item = dict(f)
            fid = item.get("id")
            # Prefer Minio/storage url from GET /files when present; keep web-client fallback.
            if item.get("url"):
                item["downloadUrl"] = item["url"]
            elif fid:
                item["downloadUrl"] = self._file_download_url(str(fid))
            enriched.append(item)
        data["data"] = enriched
        return json.dumps(data, ensure_ascii=False, indent=2)

    @staticmethod
    def _extract_ref(value: str) -> str:
        """Accept raw 32-hex ref or a pasted SDMS URL containing ?ref=."""
        text = (value or "").strip()
        if not text:
            return ""
        if "ref=" in text.lower() or text.lower().startswith("http"):
            try:
                parsed = urlparse(text)
                qs = parse_qs(parsed.query)
                for key, vals in qs.items():
                    if key.lower() == "ref" and vals:
                        text = vals[0]
                        break
            except Exception:
                pass
        return re.sub(r"[^0-9a-fA-F]", "", text)

    @staticmethod
    def _ref_to_guid(ref32: str) -> str:
        first_half = ref32[0:16]
        second_half = ref32[16:32]
        time_low = second_half[8:16]
        time_mid = second_half[4:8]
        time_hi = second_half[0:4]
        clock_seq = first_half[0:4]
        node = first_half[4:16]
        return f"{time_low}-{time_mid}-{time_hi}-{clock_seq}-{node}"

    # ─── tools (read-only) ─────────────────────────────────────────────

    def sdms_convert_ref(self, ref: str, __user__: dict = {}) -> str:
        """Convert a 1C web-client ref (32 hex from URL ?ref=...) or a full SDMS URL into a GUID for other tools. No network call. Prefer this when the user pastes a browser link."""
        cleaned = self._extract_ref(ref)
        if len(cleaned) != 32:
            return json.dumps(
                {
                    "error": "bad_ref",
                    "message": "Нужен ref из 32 hex-символов или URL с ?ref=…",
                    "got_hex_len": len(cleaned),
                },
                ensure_ascii=False,
            )
        guid = self._ref_to_guid(cleaned)
        return json.dumps({"ref": cleaned, "guid": guid}, ensure_ascii=False, indent=2)

    def sdms_get_task(self, id: str, __user__: dict = {}) -> str:
        """Get task card (subject, description HTML, status, performer, direction, base/ЗР, weblink). id = GUID, full number З0000…, or short number. For a browser URL first call sdms_convert_ref. Then read comments via sdms_list_comments and files via sdms_get_task_files. Follow other task/ЗР numbers found in description or comments the same way."""
        tid = (id or "").strip()
        if not tid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id (номер или GUID)"},
                ensure_ascii=False,
            )
        return self._request(
            "GET",
            f"/tasks/{urllib.parse.quote(tid)}/info",
            __user__,
        )

    def sdms_list_comments(
        self,
        object_id: str,
        object_type: str = "task",
        page: int = 1,
        filter: str = "",
        __user__: dict = {},
    ) -> str:
        """List comments for a task, devrequest or internaltask (ВЗ). object_id must be GUID (from get_*.guid or convert_ref). object_type: task | devrequest | internaltask. Optional filter=important|system|unread uses /comments/list_filter; empty filter lists all via /comments/list (page size 20). page hard-cap MAX_COMMENT_PAGE (skill: prefer page=1 only). Uses UserValves email to resolve SDMS user id when API needs it. If list is empty, comments may still exist in the web UI — note that quirk."""
        oid = (object_id or "").strip()
        if not oid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен object_id (GUID)"},
                ensure_ascii=False,
            )
        otype = (object_type or "task").strip()
        user_id = self._resolve_user_id(__user__)
        filt = (filter or "").strip().lower()
        if filt in ("important", "system", "unread"):
            query = {
                "objectType": otype,
                "objectID": oid,
                "filter": filt,
            }
            if user_id:
                query["user"] = user_id
            return self._request("GET", "/comments/list_filter", __user__, query=query)

        try:
            page_n = int(page or 1)
        except (TypeError, ValueError):
            page_n = 1
        if page_n > MAX_COMMENT_PAGE:
            return json.dumps(
                {
                    "error": "page_limit",
                    "message": (
                        f"page={page_n} превышает hard-cap {MAX_COMMENT_PAGE}. "
                        "Не листай все комментарии — возьми page=1 (или filter) и суммаризируй."
                    ),
                    "max_page": MAX_COMMENT_PAGE,
                },
                ensure_ascii=False,
                indent=2,
            )
        page_n = max(1, page_n)
        query = {
            "objectType": otype,
            "objectID": oid,
            "page": str(page_n),
        }
        if user_id:
            query["user"] = user_id
        return self._request("GET", "/comments/list", __user__, query=query)

    def sdms_get_task_files(self, id: str, __user__: dict = {}) -> str:
        """List attachments on a task via GET /files?objectType=task&objectID=…. Returns metadata + downloadUrl (Minio url when API gives it, else web-client link). Content bytes via Bearer are unreliable; prefer downloadUrl. id should be GUID (from get_task)."""
        tid = (id or "").strip()
        if not tid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id задачи (лучше GUID)"},
                ensure_ascii=False,
            )
        return self._list_object_files("task", tid, __user__)

    def sdms_get_devrequest(self, id: str, __user__: dict = {}) -> str:
        """Get development request (ЗР) card. id = GUID or number ЗР000…. Use when task.base points to a ЗР or the user gave a ЗР number/link."""
        rid = (id or "").strip()
        if not rid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id заявки"},
                ensure_ascii=False,
            )
        return self._request(
            "GET",
            f"/devrequests/{urllib.parse.quote(rid)}/info",
            __user__,
        )

    def sdms_get_devrequest_tasks(self, id: str, __user__: dict = {}) -> str:
        """List tasks attached to a development request (ЗР). Then open interesting ones with sdms_get_task. id = GUID or ЗР number."""
        rid = (id or "").strip()
        if not rid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id заявки"},
                ensure_ascii=False,
            )
        return self._request(
            "GET",
            f"/devrequests/{urllib.parse.quote(rid)}/tasks",
            __user__,
        )

    def sdms_get_devrequest_files(self, id: str, __user__: dict = {}) -> str:
        """List attachments on a ЗР via GET /files?objectType=devrequest&objectID=…. Old /devrequests/{id}/files is deprecated. Prefer GUID (from get_devrequest). Returns metadata + downloadUrl."""
        rid = (id or "").strip()
        if not rid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id заявки (лучше GUID)"},
                ensure_ascii=False,
            )
        return self._list_object_files("devrequest", rid, __user__)

    def sdms_internaltask_guid(self, number: str, __user__: dict = {}) -> str:
        """Resolve internal task (ВЗ) number to GUID. GET /internaltask/linkGUID?number=…"""
        num = (number or "").strip()
        if not num:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен номер ВЗ"},
                ensure_ascii=False,
            )
        return self._request(
            "GET",
            "/internaltask/linkGUID",
            __user__,
            query={"number": num},
        )

    def sdms_get_internaltask(self, id: str, __user__: dict = {}) -> str:
        """Get internal task (ВЗ) card: name, description, direction, base, etc. id = GUID or number. For browser URL first call sdms_convert_ref; for number-only you can also use sdms_internaltask_guid. Then list children via sdms_get_internaltask_children."""
        tid = (id or "").strip()
        if not tid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id ВЗ (номер или GUID)"},
                ensure_ascii=False,
            )
        return self._request(
            "GET",
            f"/internaltask/{urllib.parse.quote(tid)}/info",
            __user__,
        )

    def sdms_get_internaltask_children(
        self,
        id: str,
        type: str = "",
        __user__: dict = {},
    ) -> str:
        """List objects created from an internal task (ВЗ): ЗР (devrequest) and/or nested ВЗ (internaltask). GET /internaltask/{id}/child. Optional type=devrequest|internaltask; empty = both. Does NOT return ordinary tasks (З). Hard-cap MAX_CHILDREN items (skill: open ≤5 cards). Summarize the rest as a number table — do not get every child."""
        tid = (id or "").strip()
        if not tid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id ВЗ (GUID или номер)"},
                ensure_ascii=False,
            )
        query = {}
        t = (type or "").strip().lower()
        if t in ("devrequest", "internaltask"):
            query["type"] = t
        raw = self._request(
            "GET",
            f"/internaltask/{urllib.parse.quote(tid)}/child",
            __user__,
            query=query or None,
        )
        return self._cap_children_list(raw)

    def _cap_children_list(self, raw: str) -> str:
        """Truncate child lists so the model cannot fan-out get_* on huge ВЗ."""
        data = self._parse(raw)
        if data.get("error"):
            return raw
        items = None
        container = data
        if isinstance(data.get("data"), list):
            items = data["data"]
            key = "data"
        elif isinstance(data.get("data"), dict):
            inner = data["data"]
            for k in ("items", "children", "child", "list", "rows"):
                if isinstance(inner.get(k), list):
                    items = inner[k]
                    container = inner
                    key = k
                    break
        if items is None:
            for k in ("items", "children", "child", "list", "rows"):
                if isinstance(data.get(k), list):
                    items = data[k]
                    key = k
                    break
        if not isinstance(items, list):
            return raw
        total = len(items)
        if total <= MAX_CHILDREN:
            return raw
        container[key] = items[:MAX_CHILDREN]
        data["truncated"] = True
        data["returned"] = MAX_CHILDREN
        data["total"] = total
        data["message"] = (
            f"Список детей обрезан: {MAX_CHILDREN} из {total}. "
            "Не открывай все карточки — таблица номеров + get только по запросу пользователя (скилл ≤5)."
        )
        if container is not data and isinstance(data.get("data"), dict):
            data["data"] = container
        return json.dumps(data, ensure_ascii=False, indent=2)

    def sdms_get_internaltask_files(self, id: str, __user__: dict = {}) -> str:
        """List attachments on a ВЗ via GET /files?objectType=internaltask&objectID=…. Prefer GUID. Returns metadata + downloadUrl."""
        tid = (id or "").strip()
        if not tid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id ВЗ (лучше GUID)"},
                ensure_ascii=False,
            )
        return self._list_object_files("internaltask", tid, __user__)

    def _vision_settings(self) -> tuple[str, str, str]:
        model = (self.valves.vision_model or "glm-5.3-flash").strip()
        base = (self.valves.vision_base_url or os.environ.get("OPENAI_API_BASE_URL") or "").rstrip("/")
        key = (self.valves.vision_api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
        return model, base, key

    def _image_opener(self) -> urllib.request.OpenerDirector:
        sdms_host = (urlparse(self._web()).hostname or "").lower()

        class _Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                host = (urlparse(newurl).hostname or "").lower()
                if host != sdms_host and not _host_is_fetchable(host):
                    raise urllib.error.URLError(f"redirect to {host} blocked")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        return urllib.request.build_opener(
            _Redirect,
            urllib.request.HTTPSHandler(context=self._ssl_context()),
        )

    def _download_image(self, url: str) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
        if url.startswith("data:image/"):
            return decode_data_image(url)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None, None, "адрес картинки не http(s)"
        req = urllib.request.Request(url, headers={"User-Agent": "open-webui-sdms-tool/1.2"})
        try:
            with self._image_opener().open(req, timeout=20) as resp:
                chunks = []
                total = 0
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_IMAGE_BYTES:
                        return None, None, "больше 4 МБ"
                    chunks.append(block)
        except urllib.error.HTTPError as exc:
            return None, None, f"HTTP {exc.code}"
        except Exception as exc:
            return None, None, f"{type(exc).__name__}: {exc}"
        data = b"".join(chunks)
        mime = sniff_image(data)
        if mime is None:
            return None, None, "ответ не картинка"
        return data, mime, None

    def _describe_with_vision(
        self, data: bytes, mime: str
    ) -> tuple[Optional[str], Optional[str]]:
        model, base, key = self._vision_settings()
        if not base or not key:
            return None, "vision не настроен: нет адреса или ключа OmniRoute"
        endpoint = base + "/chat/completions"
        body = {
            "model": model,
            "temperature": 0,
            "max_tokens": 2000,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:"
                                + mime
                                + ";base64,"
                                + base64.b64encode(data).decode("ascii")
                            },
                        },
                    ],
                }
            ],
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                req,
                timeout=60,
                context=self._ssl_context(),
            ) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            return None, f"vision HTTP {exc.code}: {err_body}"
        except Exception as exc:
            return None, f"vision {type(exc).__name__}: {exc}"
        try:
            payload = json.loads(raw)
        except Exception:
            return None, "vision вернул не JSON"
        if not isinstance(payload, dict):
            return None, "vision вернул не JSON"
        return vision_text(payload)

    def sdms_describe_images(
        self, id: str, object_type: str = "devrequest", __user__: dict = {}
    ) -> str:
        """Describe screenshots on a ЗР or task. Downloads images from the description HTML and from image attachments that have an http(s) url, sends each to the vision model, and returns text. Does not replace sdms_get_devrequest. Call after reading the card when the user wants the content (разбор, письмо, критерии, скриншот). Do not call for status, hours, or sprint. id = number or GUID. object_type: devrequest | task. At most 4 images, 4 MB each. A failed image does not drop the others. If there are no images, say so and do not invent screenshot contents."""
        rid = (id or "").strip()
        otype = (object_type or "devrequest").strip().lower()
        if not rid:
            return json.dumps(
                {"error": "bad_args", "message": "Нужен id заявки или задачи"},
                ensure_ascii=False,
            )
        if otype not in ("devrequest", "task"):
            return json.dumps(
                {
                    "error": "bad_args",
                    "message": "object_type: devrequest или task",
                },
                ensure_ascii=False,
            )
        info_path = (
            f"/devrequests/{urllib.parse.quote(rid)}/info"
            if otype == "devrequest"
            else f"/tasks/{urllib.parse.quote(rid)}/info"
        )
        card_raw = self._request("GET", info_path, __user__)
        card = self._parse(card_raw)
        if card.get("error") or api_failed(card):
            return card_raw
        html, guid = card_html_and_guid(card)
        html_images, skipped = extract_html_images(html, self._web())
        file_images: list[dict] = []
        files_raw = self._list_object_files(otype, guid or rid, __user__)
        files_parsed = self._parse(files_raw)
        if files_parsed.get("error") or api_failed(files_parsed):
            detail = files_parsed.get("message") or files_parsed.get("error") or "список файлов не прочитан"
            skipped.append({"reason": "список файлов не прочитан", "detail": str(detail)})
        else:
            picked, file_skipped = select_file_images(file_items(files_parsed))
            file_images = picked
            skipped.extend(file_skipped)
        chosen, overflow = merge_image_refs(html_images, file_images)
        skipped.extend(overflow)
        if not chosen:
            return json.dumps(
                {
                    "images": [],
                    "skipped": skipped,
                    "message": "В описании и вложениях картинок нет",
                },
                ensure_ascii=False,
                indent=2,
            )
        model, base, key = self._vision_settings()
        if not base or not key:
            return json.dumps(
                {
                    "images": [
                        {
                            "source": ref["source"],
                            "name": ref["name"],
                            "error": "vision не настроен: нет адреса или ключа OmniRoute",
                        }
                        for ref in chosen
                    ],
                    "skipped": skipped,
                    "vision_model": model,
                },
                ensure_ascii=False,
                indent=2,
            )
        images = describe_refs(chosen, self._download_image, self._describe_with_vision)
        return json.dumps(
            {"images": images, "skipped": skipped, "vision_model": model},
            ensure_ascii=False,
            indent=2,
        )

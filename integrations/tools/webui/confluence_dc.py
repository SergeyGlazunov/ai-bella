"""
title: Confluence DC
author: system_analytics
version: 1.0.0
license: MIT
description: Confluence Data Center via personal PAT (UserValves). Search, pages, comments, attachments. Search hard-cap limit≤20 (skill ≤10). Writes run as the user who owns the PAT.
"""

from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        confluence_url: str = Field(
            default="https://confluence.dns-shop.ru",
            description="Base URL Confluence Server/DC without trailing slash",
        )
        ssl_verify: bool = Field(
            default=True,
            description="Verify TLS certificates when calling Confluence",
        )
        request_timeout_sec: int = Field(
            default=60,
            description="HTTP timeout seconds",
        )
        max_attachment_download_bytes: int = Field(
            default=2_000_000,
            description="Max bytes returned as base64 from confluence_download_attachment",
        )

    class UserValves(BaseModel):
        confluence_pat: str = Field(
            default="",
            description="Your Confluence Personal Access Token (Server/DC)",
            json_schema_extra={"input": {"type": "password"}},
        )

    def __init__(self) -> None:
        self.valves = self.Valves()

    # ─── internals ─────────────────────────────────────────────────────

    def _user_pat(self, __user__: Optional[dict]) -> str:
        if not __user__:
            return ""
        valves = __user__.get("valves")
        if valves is None:
            return ""
        if hasattr(valves, "confluence_pat"):
            return (valves.confluence_pat or "").strip()
        if isinstance(valves, dict):
            return (valves.get("confluence_pat") or "").strip()
        try:
            return (dict(valves).get("confluence_pat") or "").strip()
        except Exception:
            return ""

    def _base(self) -> str:
        return (self.valves.confluence_url or "").rstrip("/")

    def _ssl_context(self):
        if self.valves.ssl_verify:
            return ssl.create_default_context()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _request(
        self,
        method: str,
        path: str,
        __user__: Optional[dict],
        query: Optional[dict] = None,
        body: Optional[dict] = None,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        extra_headers: Optional[dict] = None,
    ) -> str:
        pat = self._user_pat(__user__)
        if not pat:
            return json.dumps(
                {
                    "error": "missing_pat",
                    "message": (
                        "Заполни UserValves → confluence_pat (свой Personal Access Token). "
                        "Без токена вызовы Confluence не выполняются."
                    ),
                },
                ensure_ascii=False,
            )
        base = self._base()
        if not base:
            return json.dumps(
                {
                    "error": "missing_url",
                    "message": "Админ не задал Valves.confluence_url",
                },
                ensure_ascii=False,
            )

        url = base + path
        if query:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None and v != ""}
            )

        headers = {
            "Authorization": f"Bearer {pat}",
            "Accept": "application/json",
            "User-Agent": "open-webui-confluence-tool/1.0",
        }
        data = None
        if raw_body is not None:
            data = raw_body
            if content_type:
                headers["Content-Type"] = content_type
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(
            url, data=data, headers=headers, method=method.upper()
        )
        try:
            with urllib.request.urlopen(
                req,
                timeout=int(self.valves.request_timeout_sec),
                context=self._ssl_context(),
            ) as resp:
                raw = resp.read()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype or raw[:1] in (b"{", b"["):
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                        return json.dumps(parsed, ensure_ascii=False, indent=2)
                    except Exception:
                        pass
                return json.dumps(
                    {
                        "status": resp.status,
                        "content_type": ctype,
                        "bytes": len(raw),
                        "body_preview": raw[:500].decode("utf-8", errors="replace"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            return json.dumps(
                {
                    "error": "http_error",
                    "status": e.code,
                    "reason": e.reason,
                    "body": err_body[:4000],
                },
                ensure_ascii=False,
                indent=2,
            )
        except Exception as e:
            return json.dumps(
                {"error": type(e).__name__, "message": str(e)},
                ensure_ascii=False,
                indent=2,
            )

    # ─── tools ─────────────────────────────────────────────────────────

    def confluence_search(
        self,
        query: str,
        limit: int = 10,
        cql: str = "",
        __user__: dict = {},
    ) -> str:
        """Search Confluence pages. Prefer cql when you know CQL; otherwise query is wrapped as text~\"...\". Skill: limit≤10; hard-cap 20."""
        try:
            lim = int(limit or 10)
        except (TypeError, ValueError):
            lim = 10
        limit = max(1, min(lim, 20))
        if cql and cql.strip():
            expr = cql.strip()
        else:
            q = (query or "").replace("\\", "\\\\").replace('"', '\\"')
            expr = f'text ~ "{q}" AND type = page'
        return self._request(
            "GET",
            "/rest/api/content/search",
            __user__,
            query={
                "cql": expr,
                "limit": str(limit),
                "expand": "space,history.lastUpdated,metadata.labels",
            },
        )

    def confluence_get_page(
        self,
        page_id: str = "",
        title: str = "",
        space_key: str = "",
        __user__: dict = {},
    ) -> str:
        """Get a page body (storage HTML), version and space. Pass page_id, or title+space_key."""
        if page_id and page_id.strip():
            return self._request(
                "GET",
                f"/rest/api/content/{urllib.parse.quote(page_id.strip())}",
                __user__,
                query={
                    "expand": "body.storage,version,space,ancestors,metadata.labels"
                },
            )
        if not title or not space_key:
            return json.dumps(
                {
                    "error": "bad_args",
                    "message": "Нужен page_id или пара title + space_key",
                },
                ensure_ascii=False,
            )
        cql = f'title = "{title.replace(chr(34), "")}" AND space = {space_key} AND type = page'
        listed = self._request(
            "GET",
            "/rest/api/content/search",
            __user__,
            query={"cql": cql, "limit": "1"},
        )
        try:
            data = json.loads(listed)
        except Exception:
            return listed
        results = data.get("results") or []
        if not results:
            return json.dumps(
                {"found": False, "message": "Страница не найдена"}, ensure_ascii=False
            )
        pid = results[0].get("id")
        return self.confluence_get_page(page_id=str(pid), __user__=__user__)

    def confluence_create_page(
        self,
        space_key: str,
        title: str,
        body_storage: str,
        parent_id: str = "",
        __user__: dict = {},
    ) -> str:
        """Create a page. body_storage is Confluence storage-format HTML/XML. Optional parent_id for child page. Uses caller's PAT."""
        payload = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {
                "storage": {
                    "value": body_storage,
                    "representation": "storage",
                }
            },
        }
        if parent_id and parent_id.strip():
            payload["ancestors"] = [{"id": parent_id.strip()}]
        return self._request("POST", "/rest/api/content", __user__, body=payload)

    def confluence_update_page(
        self,
        page_id: str,
        body_storage: str = "",
        title: str = "",
        version_number: int = 0,
        version_message: str = "",
        __user__: dict = {},
    ) -> str:
        """Update page. If version_number is 0, current version is fetched and incremented. Pass new body_storage and/or title."""
        pid = page_id.strip()
        cur_raw = self._request(
            "GET",
            f"/rest/api/content/{urllib.parse.quote(pid)}",
            __user__,
            query={"expand": "body.storage,version,space"},
        )
        try:
            cur = json.loads(cur_raw)
        except Exception:
            return cur_raw
        if cur.get("error"):
            return cur_raw
        if not version_number:
            version_number = int((cur.get("version") or {}).get("number") or 0) + 1
        new_title = title.strip() if title and title.strip() else cur.get("title")
        if body_storage and body_storage.strip():
            storage_value = body_storage
        else:
            storage_value = ((cur.get("body") or {}).get("storage") or {}).get(
                "value"
            ) or ""
        space_key = ((cur.get("space") or {}).get("key")) or ""
        payload = {
            "id": pid,
            "type": "page",
            "title": new_title,
            "space": {"key": space_key},
            "body": {
                "storage": {
                    "value": storage_value,
                    "representation": "storage",
                }
            },
            "version": {
                "number": int(version_number),
                "message": version_message or "Updated via Open WebUI Confluence tool",
            },
        }
        return self._request(
            "PUT",
            f"/rest/api/content/{urllib.parse.quote(pid)}",
            __user__,
            body=payload,
        )

    def confluence_add_comment(
        self,
        page_id: str,
        body_storage: str,
        __user__: dict = {},
    ) -> str:
        """Add a footer comment to a page. body_storage is storage-format HTML."""
        pid = page_id.strip()
        payload = {
            "type": "comment",
            "container": {"type": "page", "id": pid},
            "body": {
                "storage": {
                    "value": body_storage,
                    "representation": "storage",
                }
            },
        }
        return self._request(
            "POST",
            f"/rest/api/content/{urllib.parse.quote(pid)}/child/comment",
            __user__,
            body=payload,
        )

    def confluence_list_attachments(
        self,
        page_id: str,
        limit: int = 25,
        __user__: dict = {},
    ) -> str:
        """List attachments on a page (id, title, media type, download link, file size)."""
        limit = max(1, min(int(limit or 25), 50))
        return self._request(
            "GET",
            f"/rest/api/content/{urllib.parse.quote(page_id.strip())}/child/attachment",
            __user__,
            query={"limit": str(limit), "expand": "version,metadata.mediaType"},
        )

    def confluence_upload_attachment(
        self,
        page_id: str,
        filename: str,
        content_base64: str,
        comment: str = "",
        __user__: dict = {},
    ) -> str:
        """Upload or version an attachment. Pass filename and content_base64 (file bytes as base64). Host file paths are not used — WebUI runs in a container."""
        if not filename or not content_base64:
            return json.dumps(
                {
                    "error": "bad_args",
                    "message": "Нужны filename и content_base64",
                },
                ensure_ascii=False,
            )
        try:
            raw = base64.b64decode(content_base64, validate=False)
        except Exception as e:
            return json.dumps(
                {"error": "bad_base64", "message": str(e)},
                ensure_ascii=False,
            )

        boundary = "----WebUIConfluenceBoundary7MA4YWxk"
        disposition = (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        )
        parts = [
            f"--{boundary}\r\n".encode(),
            disposition.encode(),
            raw,
            b"\r\n",
        ]
        if comment:
            parts.extend(
                [
                    f"--{boundary}\r\n".encode(),
                    b'Content-Disposition: form-data; name="comment"\r\n\r\n',
                    comment.encode("utf-8"),
                    b"\r\n",
                ]
            )
        parts.append(f"--{boundary}--\r\n".encode())
        multipart = b"".join(parts)

        return self._request(
            "POST",
            f"/rest/api/content/{urllib.parse.quote(page_id.strip())}/child/attachment",
            __user__,
            raw_body=multipart,
            content_type=f"multipart/form-data; boundary={boundary}",
            extra_headers={"X-Atlassian-Token": "no-check"},
        )

    def confluence_download_attachment(
        self,
        attachment_id: str,
        __user__: dict = {},
        download: bool = True,
    ) -> str:
        """Get attachment metadata; if download=true and size <= max_attachment_download_bytes, also return content_base64."""
        meta_raw = self._request(
            "GET",
            f"/rest/api/content/{urllib.parse.quote(attachment_id.strip())}",
            __user__,
            query={"expand": "version,metadata,container"},
        )
        try:
            meta = json.loads(meta_raw)
        except Exception:
            return meta_raw
        if meta.get("error") or not download:
            return meta_raw

        download_path = ((meta.get("_links") or {}).get("download")) or ""
        if not download_path:
            meta["download_error"] = "no_download_link"
            return json.dumps(meta, ensure_ascii=False, indent=2)

        pat = self._user_pat(__user__)
        base = self._base()
        if download_path.startswith("http"):
            url = download_path
        else:
            url = base + download_path

        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {pat}",
                "User-Agent": "open-webui-confluence-tool/1.0",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(
                req,
                timeout=int(self.valves.request_timeout_sec),
                context=self._ssl_context(),
            ) as resp:
                data = resp.read()
        except Exception as e:
            meta["download_error"] = f"{type(e).__name__}: {e}"
            return json.dumps(meta, ensure_ascii=False, indent=2)

        max_b = int(self.valves.max_attachment_download_bytes)
        out = {
            "id": meta.get("id"),
            "title": meta.get("title"),
            "bytes": len(data),
            "download_link": url,
        }
        if len(data) > max_b:
            out["content_base64"] = None
            out["message"] = (
                f"Файл больше лимита ({max_b} байт). Скачай по download_link под своим PAT."
            )
        else:
            out["content_base64"] = base64.b64encode(data).decode("ascii")
        return json.dumps(out, ensure_ascii=False, indent=2)

"""Спільний «розв'язувач» файлів для MCP-інструментів + інструменти квитків.

Кожен елемент `files` (схема S.file_item()) задає РІВНО ОДНЕ джерело:
- {upload_id}            — файл, завантажений з коду за квитком m1_upload_url
                           (найнадійніше для бінарних/великих файлів);
- {name, text}           — UTF-8 текст (без base64);
- {url, name?}           — публічний http(s) URL, сервер завантажує сам
                           (SSRF-захист і ліміт розміру — links.fetch_bytes);
- {name, content_base64} — старий спосіб, лише для дрібних файлів.

Результат — список для httpx `files=`: [(field, (name, bytes, mime)), ...].
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import mimetypes
from urllib.parse import unquote, urlsplit

from app.mcp.registry import S, ToolError, obj, tool

MAX_TOTAL_DEFAULT = 60 * 1024 * 1024
MAX_URL_FILE = 25 * 1024 * 1024
_SOURCES = ("upload_id", "text", "url", "content_base64")

UPLOAD_HINT = (
    "For anything bigger than a few KB or any binary file (pdf, images, zip, "
    "docx...) DO NOT inline base64 by hand: call m1_upload_url, upload the file "
    "from code (curl / python) to the returned upload_url, then pass "
    "{\"upload_id\": \"up_...\"}. Text files -> {\"name\", \"text\"}; files on "
    "the web -> {\"url\"}.")


def _guess(name: str, fallback: str = "application/octet-stream") -> str:
    return mimetypes.guess_type(name)[0] or fallback


def _name_from_url(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    return unquote(path.rsplit("/", 1)[-1])


async def resolve_files(ctx, items: list[dict] | None, field_name: str = "files",
                        max_total: int = MAX_TOTAL_DEFAULT,
                        max_files: int | None = None,
                        ) -> list[tuple[str, tuple[str, bytes, str]]]:
    """Елементи `files` → список для httpx `files=` з перевіркою джерела,
    власника upload_id і сумарного ліміту `max_total`."""
    from app.routers import uploads as up  # лінивий імпорт
    from app.services import links

    items = list(items or [])
    if max_files is not None and len(items) > max_files:
        raise ToolError(f"Too many files: at most {max_files}")
    out: list[tuple[str, tuple[str, bytes, str]]] = []
    total = 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise ToolError(f"files[{i}] must be an object")
        given = [k for k in _SOURCES if it.get(k) not in (None, "")]
        label = str(it.get("name") or f"files[{i}]")[:200]
        if not given:
            raise ToolError(f"{label}: give one source - upload_id, text, url or "
                            f"content_base64. {UPLOAD_HINT}")
        if len(given) > 1:
            raise ToolError(f"{label}: give only ONE of upload_id / text / url / "
                            f"content_base64 (got {', '.join(given)})")
        src = given[0]
        name = up.safe_name(str(it.get("name") or ""), default="")
        mime = str(it.get("mime") or "").strip()[:120]

        if src == "upload_id":
            uid = str(it["upload_id"]).strip()
            found = await asyncio.to_thread(up.get_staged, ctx.user_id, uid)
            if found is None:
                raise ToolError(f"upload_id {uid[:40]} not found or expired (uploads "
                                "live 2 hours; see m1_uploads_list or get a new "
                                "m1_upload_url)")
            meta, path = found
            if total + int(meta.get("size") or 0) > max_total:
                raise ToolError(f"Files are too large in total (limit {max_total} bytes)")
            data = await asyncio.to_thread(path.read_bytes)
            name = name or str(meta.get("name") or "file")
            mime = mime or str(meta.get("mime") or "") or _guess(name)

        elif src == "text":
            if not isinstance(it["text"], str):
                raise ToolError(f"{label}: text must be a string")
            data = it["text"].encode("utf-8")
            name = name or f"file{i + 1}.txt"
            if not mime:
                mime = _guess(name, "text/plain")
                if mime.startswith("text/"):
                    mime += "; charset=utf-8"

        elif src == "url":
            url = str(it["url"]).strip()
            limit = min(MAX_URL_FILE, max(0, max_total - total))
            try:
                data, ctype = await links.fetch_bytes(url, max_bytes=max(1, limit))
            except links.FetchTooLarge:
                raise ToolError(f"{label}: file at url is too large "
                                f"(limit {limit} bytes)") from None
            except links.UnsafeUrl as exc:
                raise ToolError(f"{label}: url is not allowed ({exc}); only public "
                                "http(s) addresses on ports 80/443") from None
            except Exception as exc:  # noqa: BLE001 — мережа / HTTP-помилка
                raise ToolError(f"{label}: could not download url: "
                                f"{type(exc).__name__}") from None
            name = name or up.safe_name(_name_from_url(url), default="download")
            mime = mime or _guess(name, ctype or "application/octet-stream")

        else:  # content_base64
            raw = str(it["content_base64"])
            try:
                data = base64.b64decode("".join(raw.split()), validate=True)
            except (binascii.Error, ValueError):
                raise ToolError(f"{label}: content_base64 is not valid base64. "
                                f"{UPLOAD_HINT}") from None
            name = name or f"file{i + 1}"
            mime = mime or _guess(name)

        if not data:
            raise ToolError(f"{name or label}: file is empty")
        total += len(data)
        if total > max_total:
            raise ToolError(f"Files are too large in total (limit {max_total} bytes)")
        out.append((field_name, (name[:200] or f"file{i + 1}", data, mime)))
    return out


# ------------------------------------------------------------------ інструменти


@tool("m1_upload_url", group="files", title="Посилання для завантаження файлів",
      read_only=False,
      description="""
Get a short-lived upload URL (valid 30 minutes, reusable for up to 20 files
/ 60 MB; do not request a new one per file) to upload files FROM CODE
(curl / python) instead of pasting bytes into tool arguments. This is the
reliable way for any binary file or anything over a few KB.
Flow: 1) call this tool; 2) run the returned example (curl -F "file=@x.pdf"
<upload_url>, or a raw body with ?name=x.pdf) in your code/shell
environment; 3) the response JSON data.items[] gives upload_id for each
file; 4) pass {"upload_id": "up_..."} in `files` of m1_file_upload,
m1_homework_submit, m1_link_upload_file or plugin upload tools.
Limits: 25 MB per file, 60 MB and 20 files per URL; uploaded files are kept
2 hours (m1_uploads_list). The URL itself is the credential: no auth header,
do not show it to anyone else.""",
      schema=obj({"note": S.str("Optional note for yourself (what will be uploaded).",
                                maxLength=200)}))
async def upload_url(ctx, args):
    return await ctx.post("/api/uploads/tickets",
                          {"note": str(args.get("note") or "")[:200]})


@tool("m1_uploads_list", group="files", title="Завантажені тимчасові файли",
      description="""
List files uploaded via m1_upload_url that are still kept (2 hours after
upload), newest first: upload_id, name, size, mime, sha256, created_at,
expires_at. Pass {"upload_id": ...} in `files` of upload tools to use one.""")
async def uploads_list(ctx, args):
    return await ctx.get("/api/uploads")

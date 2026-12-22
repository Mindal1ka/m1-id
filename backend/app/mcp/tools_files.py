"""MCP-інструменти групи «files»: файли нотаток і короткі посилання M1 Provider.

/api/files (app/routers/notefiles.py) — файли зберігаються на fs itstep;
наш API віддає лише метадані з прямим `url`. Вміст для моделі завантажуємо
через `links.fetch_bytes` (SSRF-захист, ліміт розміру) — лише для власного
файла, знайденого через /api/files/{token}.

/api/links (app/routers/links.py) — посилання на здані ДЗ. Публічні
/api/v1/files/{slug} відкривати не даємо: відкриття рахується як перегляд
(статистика + Telegram-сповіщення власнику). Виняток — /media/{i}: він не
реєструє відкриття, тож через нього показуємо зображення галереї.

Файли для аплоаду розв'язує app/mcp/uploads.py (`resolve_files`): upload_id
(квиток m1_upload_url, аплоад з коду) / text / url / content_base64. Імпорт
модуля нижче також реєструє інструменти m1_upload_url і m1_uploads_list.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from app.mcp import uploads as _uploads  # noqa: F401 — реєструє m1_upload_url/m1_uploads_list
from app.mcp.registry import S, ToolError, ToolResult, clean, obj, tool
from app.mcp.uploads import UPLOAD_HINT, resolve_files

_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{16}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
MAX_BLOB = 20 * 1024 * 1024
MAX_TEXT = 200 * 1024
_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}

_TOKEN = S.str("File token (16 chars) from m1_files_list.",
               pattern=r"^[A-Za-z0-9]{16}$")
_SLUG = S.str("Link slug from m1_links_list.", pattern=r"^[A-Za-z0-9]{1,16}$")


def _token(args: dict) -> str:
    t = str(args.get("token") or "")
    if not _TOKEN_RE.match(t):
        raise ToolError("token must be 16 letters/digits from m1_files_list")
    return t


def _slug(args: dict) -> str:
    s = str(args.get("slug") or "")
    if not _SLUG_RE.match(s):
        raise ToolError("slug must be letters/digits from m1_links_list")
    return quote(s, safe="")


def _sniff_image(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def _as_result(data: bytes, mime: str, name: str, uri: str) -> ToolResult:
    """Байти → image / text / blob (з лімітом) для моделі."""
    caption = f"{name} ({mime}, {len(data)} bytes)"
    img = _sniff_image(data)
    if img:
        return ToolResult.image(data, img, caption)
    if len(data) <= MAX_TEXT and b"\x00" not in data[:4096]:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None:
            return ToolResult.text(f"{caption}\n\n{text}")
    if len(data) > MAX_BLOB:
        raise ToolError(f"{name} is {len(data)} bytes — too large to return via MCP "
                        f"(limit {MAX_BLOB} bytes)")
    return ToolResult.blob(data, mime or "application/octet-stream", uri, caption)


async def _upload_items(ctx, args: dict, key: str) -> list:
    """S.files() або text_content+text_name → список для httpx `files=`."""
    items = list(args.get("files") or [])
    if args.get("text_content") is not None:
        name = (args.get("text_name") or "note.txt").strip() or "note.txt"
        items.append({"name": name, "text": args["text_content"]})
    if not items:
        raise ToolError(f"Provide `files` or `text_content`. {UPLOAD_HINT}")
    return await resolve_files(ctx, items, key)


_TEXT_PROPS = {
    "text_content": S.str("Convenience: upload this UTF-8 text as a file "
                          "(instead of / in addition to `files`).", maxLength=5_000_000),
    "text_name": S.str("File name for text_content (default note.txt).", maxLength=200),
}


# ------------------------------------------------------------------ файли


@tool("m1_files_list", group="files", title="Файли",
      description="""
List the user's uploaded files (newest first). Each item: token (16 chars;
in notes a file is referenced as `file:<token>`), name, description,
orig_name, size (bytes), content_type, kind (file | zip), parts (file names
inside a zip), url (direct fs.itstep.org link), created_at/updated_at,
notes [{id, title}] where the file is referenced. `q` filters by
name/description/orig_name substring (applied locally).""",
      schema=obj({"q": S.str("Case-insensitive substring filter.", maxLength=100)}))
async def files_list(ctx, args):
    data = await ctx.get("/api/files")
    items = list((data or {}).get("items") or [])
    q = (args.get("q") or "").strip().lower()
    if q:
        items = [f for f in items if any(q in (f.get(k) or "").lower()
                                         for k in ("name", "description", "orig_name"))]
    return {"items": items, "total": len(items)}


@tool("m1_file_get", group="files", title="Файл: відомості",
      description="""
Metadata of one file by token (same fields as m1_files_list, including
the notes that reference it). Use m1_file_download for the content.""",
      schema=obj({"token": _TOKEN}, ["token"]))
async def file_get(ctx, args):
    return await ctx.get(f"/api/files/{_token(args)}")


@tool("m1_file_download", group="files", title="Файл: вміст",
      description="""
Download the content of one of the user's files. Images (png/jpeg/webp/gif)
are returned as an image; UTF-8 text up to 200 KB as text; anything else
(pdf, zip, docx…) as a base64 resource blob, max 20 MB (larger → error,
give the user the `url` from m1_file_get instead).""",
      schema=obj({"token": _TOKEN}, ["token"]))
async def file_download(ctx, args):
    from app.services import links  # лінивий імпорт: важкий модуль

    meta = await ctx.get(f"/api/files/{_token(args)}")
    url = (meta or {}).get("url") or ""
    if not url:
        raise ToolError("File has no stored URL")
    try:
        data, ctype = await links.fetch_bytes(url, max_bytes=MAX_BLOB)
    except links.FetchTooLarge:
        raise ToolError(f"File is larger than {MAX_BLOB} bytes — give the user "
                        f"its url instead: {url}")
    except links.UnsafeUrl as exc:
        raise ToolError(f"File URL is not fetchable ({exc})")
    except Exception as exc:  # noqa: BLE001 — мережа / fs itstep
        raise ToolError(f"Could not download the file from fs.itstep.org: {exc}")
    mime = meta.get("content_type") or ctype or "application/octet-stream"
    name = meta.get("orig_name") or meta.get("name") or "file"
    return _as_result(data, mime, name, url)


@tool("m1_file_upload", group="files", title="Завантажити файл",
      read_only=False,
      description="""
Upload a file to the user's Files (stored on fs.itstep.org via the MyStat
account; ≤25 MB each, ≤60 MB total, ≤50 files, ≤500 files per user,
30 uploads / 10 min). Several files are packed into ONE zip. Returns the
file record (token, url…). To attach it to a note, add `file:<token>` to the
note body with m1_note_update. Requires a linked MyStat account.
How to pass files: """ + UPLOAD_HINT,
      schema=obj({
          "files": S.files(),
          **_TEXT_PROPS,
          "name": S.str("Display name (for a zip: archive name).", maxLength=200),
          "description": S.str("Optional description.", maxLength=2000),
          "account_id": S.account(),
      }))
async def file_upload(ctx, args):
    files = await _upload_items(ctx, args, "files")
    params = clean({"__account": args.get("account_id")})
    return await ctx.post("/api/files", params=params or None,
                          data={"name": args.get("name") or "",
                                "description": args.get("description") or ""},
                          files=files)


@tool("m1_file_update", group="files", title="Змінити файл",
      read_only=False, idempotent=True,
      description="""
Rename a file and/or change its description. Only passed properties
change; an empty name resets it to the original file name. The file
content and token stay the same.""",
      schema=obj({
          "token": _TOKEN,
          "name": S.str("New display name.", maxLength=200),
          "description": S.str("New description ('' clears it).", maxLength=2000),
      }, ["token"]))
async def file_update(ctx, args):
    tok = _token(args)
    cur = await ctx.get(f"/api/files/{tok}")
    return await ctx.put(f"/api/files/{tok}", {
        "name": args["name"] if args.get("name") is not None else cur.get("name", ""),
        "description": (args["description"] if args.get("description") is not None
                        else cur.get("description", "")),
    })


@tool("m1_file_delete", group="files", title="Видалити файл",
      read_only=False, destructive=True,
      description="""
Delete a file record from M1 ID (irreversible). Notes that reference
`file:<token>` will show it as deleted. The copy on fs.itstep.org is
currently NOT removed (remote_deleted=false). Confirm with the user first.""",
      schema=obj({"token": _TOKEN, "account_id": S.account()}, ["token"]))
async def file_delete(ctx, args):
    params = clean({"__account": args.get("account_id")})
    return await ctx.delete(f"/api/files/{_token(args)}", params=params or None)


# ------------------------------------------------------------------ посилання M1 Provider


@tool("m1_links_list", group="files", title="Короткі посилання",
      description="""
List M1 Provider short links created when submitting homework (newest
first) for one MyStat account. Each item: slug, url (public short link the
teacher opens), kind (url = redirect | file = fs file / gallery),
target_url, homework_id, hw_title, hw_subject, media (gallery manifest
[{name, ext, zip?}] or null), gallery, active (false = revoked), opens
(view count), last_opened_at (Kyiv time ISO), created_at.""",
      schema=obj({
          "homework_id": S.int("Only links of this homework.", minimum=1),
          "account_id": S.account(),
      }))
async def links_list(ctx, args):
    return await ctx.get("/api/links", params=clean({
        "homework_id": args.get("homework_id"),
        "__account": args.get("account_id")}))


@tool("m1_link_update", group="files", title="Змінити ціль посилання",
      read_only=False, destructive=True, idempotent=True,
      description="""
Point a short link to a new public http(s) URL (max 2048 chars; private/
local addresses are rejected). The teacher opening the link from the
submitted homework will see the new target immediately (no MyStat call).
The previous target is kept in the link history (m1_link_history /
m1_link_restore). Visible to the teacher - confirm with the user first.
Returns the updated link with `history`.""",
      schema=obj({
          "slug": _SLUG,
          "target_url": S.str("New public http(s) URL.", minLength=1, maxLength=2048),
      }, ["slug", "target_url"]))
async def link_update(ctx, args):
    return await ctx.patch(f"/api/links/{_slug(args)}",
                           {"target_url": args["target_url"]})


@tool("m1_link_upload_file", group="files", title="Замінити ціль посилання файлом",
      read_only=False, destructive=True,
      description="""
Replace a short link's target with an uploaded file (≤25 MB; stored on
fs.itstep.org via the MyStat account; link kind becomes `file`). Pass
exactly one file in `files` or use text_content; the original file name is
kept. Prefer m1_link_replace (several files -> zip, gallery toggle).
Visible to the teacher; the previous target stays in the link history.
Returns the updated link with `history`.
How to pass the file: """ + UPLOAD_HINT,
      schema=obj({
          "slug": _SLUG,
          "files": {**S.files(), "maxItems": 1},
          **_TEXT_PROPS,
          "account_id": S.account(),
      }, ["slug"]))
async def link_upload_file(ctx, args):
    files = await _upload_items(ctx, args, "file")
    if len(files) != 1:
        raise ToolError("Exactly one file is allowed for a link")
    params = clean({"__account": args.get("account_id")})
    return await ctx.post(f"/api/links/{_slug(args)}/file",
                          params=params or None, files=files)


@tool("m1_link_revoke", group="files", title="Вилучити посилання",
      read_only=False, destructive=True,
      description="""
Revoke a short link (active=false): anyone opening it, including the
teacher, gets "link revoked" (HTTP 410). There is no un-revoke via the API.
Confirm with the user first.""",
      schema=obj({"slug": _SLUG}, ["slug"]))
async def link_revoke(ctx, args):
    return await ctx.delete(f"/api/links/{_slug(args)}")


@tool("m1_link_media", group="files", title="Медіа з посилання",
      description="""
Fetch one gallery item of a short link (index into its `media` list from
m1_links_list, 0-based) via the public gallery endpoint. Images come back
as an image, videos (mp4/webm) as a blob ≤20 MB. Does NOT count as an open
and does not notify anyone. Fails for links without a gallery.""",
      schema=obj({
          "slug": _SLUG,
          "index": S.int("0-based index in the link's media list.", minimum=0, maximum=199),
      }, ["slug", "index"]))
async def link_media(ctx, args):
    slug = _slug(args)
    idx = int(args["index"])
    try:
        data, mime, _name = await ctx.binary(f"/api/v1/files/{slug}/media/{idx}")
    except ToolError as exc:
        code = str(exc).split(" (", 1)[0]
        raise ToolError(f"Media item is unavailable ({code}): no such link, "
                        "not a gallery link, bad index, or fetch failed") from None
    if mime.startswith("text/html"):
        raise ToolError("Media item is unavailable (not a gallery link, bad index, "
                        "or the file could not be fetched)")
    return _as_result(data, mime, f"{args['slug']} #{idx}",
                      f"m1-link://{args['slug']}/media/{idx}")


# ------------------------------------------------------------------ редагування здачі


@tool("m1_link_get", group="files", title="Посилання ДЗ: поточна здача",
      description="""
What is currently submitted through M1 Provider for a homework (or one link
by slug): the link (slug, url, kind, target_url, gallery, opens...) plus
current_label (file name / URL), gallery_possible, updated_at and `history`
(versions newest first: version, kind, target_url, label, size, gallery,
source = submit|file|url|restore|note, created_at, current; kind may be url|file|note). Give homework_id OR
slug. `link` is null when the homework was submitted directly (itstep) or
the link was revoked - then use m1_homework_submission_replace instead.""",
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "slug": _SLUG,
          "account_id": S.account(),
      }))
async def link_get(ctx, args):
    if args.get("slug"):
        return {"link": await ctx.get(f"/api/links/{_slug(args)}")}
    if not args.get("homework_id"):
        raise ToolError("Give homework_id or slug")
    return await ctx.get(f"/api/links/by-homework/{int(args['homework_id'])}",
                         params=clean({"__account": args.get("account_id")}) or None)


@tool("m1_link_replace", group="files", title="Змінити здачу (M1 Provider)",
      read_only=False, destructive=True,
      description="""
Change what a homework submitted via M1 Provider contains AFTER submission,
without touching MyStat: the SAME short link the teacher opens now points to
the new content. Give EITHER `files` (several files are packed into one .zip
named Surname_Name, a single file is uploaded as is; 25 MB per file, 60 MB
total, 50 files) OR `url` (public http/https). `gallery`: true = open media
(png/jpg/webp/mp4/webm, zip of photos) as a gallery page in the browser,
false = plain download/redirect, omit = keep the current setting. The old
content stays in the link history (m1_link_history / m1_link_restore).
Works for any homework status while the link is active; if the homework is
already checked (status 1) warn the user that the teacher has already graded
it. Visible to the teacher - confirm the exact new content with the user
first. Find the slug with m1_link_get(homework_id). Returns the link with
`history` (and gallery_unsupported=true if gallery was asked for but the
files are not media).
How to pass files: """ + UPLOAD_HINT,
      schema=obj({
          "slug": _SLUG,
          "files": S.files(),
          **_TEXT_PROPS,
          "url": S.str("New public http(s) URL instead of files.", maxLength=2048),
          "gallery": S.bool("Open media as a gallery page (omit = keep current)."),
          "rename": S.bool("Rename files to Surname_Name (default true)."),
          "account_id": S.account(),
      }, ["slug"]))
async def link_replace(ctx, args):
    slug = _slug(args)
    url = str(args.get("url") or "").strip()
    has_files = bool(args.get("files")) or args.get("text_content") is not None
    if url and has_files:
        raise ToolError("Give either files/text_content or url, not both")
    if not url and not has_files:
        raise ToolError(f"Give files, text_content or url. {UPLOAD_HINT}")
    params = clean({"__account": args.get("account_id")}) or None
    form: dict[str, str] = {}
    if args.get("gallery") is not None:
        form["gallery"] = "true" if args["gallery"] else "false"
    if args.get("rename") is not None:
        form["rename"] = "true" if args["rename"] else "false"
    if url:
        form["url"] = url
        return await ctx.post(f"/api/links/{slug}/replace", params=params, data=form)
    files = await _upload_items(ctx, args, "files")
    if len(files) > 50:
        raise ToolError("Too many files: at most 50")
    return await ctx.post(f"/api/links/{slug}/replace", params=params,
                          data=form or None, files=files)


@tool("m1_link_gallery", group="files", title="Галерея посилання",
      read_only=False, idempotent=True,
      description="""
Turn the "open in browser" gallery of a file link on or off (no new history
version). On works only for media files (png/jpg/webp/mp4/webm or a zip of
photos), otherwise link_gallery_unsupported. Visible to the teacher.""",
      schema=obj({"slug": _SLUG,
                  "enabled": S.bool("true = gallery page, false = download/redirect.")},
                 ["slug", "enabled"]))
async def link_gallery(ctx, args):
    return await ctx.patch(f"/api/links/{_slug(args)}/gallery",
                           {"enabled": bool(args["enabled"])})


@tool("m1_link_history", group="files", title="Історія версій посилання",
      description="""
Versions of a short link's content, newest first (max 20): version, kind
(url|file|note), target_url, label (file name / URL / note title), size, gallery, source
(submit = original submission, file, url, restore), restored_from,
created_at (Kyiv time), current (true for the live one).""",
      schema=obj({"slug": _SLUG}, ["slug"]))
async def link_history(ctx, args):
    return await ctx.get(f"/api/links/{_slug(args)}/history")


@tool("m1_link_restore", group="files", title="Повернути версію посилання",
      read_only=False, destructive=True,
      description="""
Make an older version (from m1_link_history) the live content of the link
again. The teacher immediately sees it; nothing is lost - the restore is
recorded as a new version. Confirm with the user first.""",
      schema=obj({"slug": _SLUG,
                  "version": S.int("Version number from m1_link_history.", minimum=1)},
                 ["slug", "version"]))
async def link_restore(ctx, args):
    return await ctx.post(f"/api/links/{_slug(args)}/restore/{int(args['version'])}")

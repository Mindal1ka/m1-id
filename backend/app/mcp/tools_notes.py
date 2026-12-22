"""MCP-інструменти груп «notes» (нотатки M1 ID) і «vault» (сховище паролів).

Обгортки над /api/notes і /api/vault (app/routers/notes.py). Оновлення
зроблені «частковими»: інструмент спершу читає запис, накладає лише передані
поля й відправляє повний PUT (сам API замінює запис цілком).
"""
from __future__ import annotations

from app.mcp.registry import S, ToolError, obj, tool

# ------------------------------------------------------------------ нотатки

_NOTE_ID = S.int("Note id from m1_notes_list.", minimum=1)
_TITLE = S.str("Note title (plain text).", maxLength=200)
_BODY = S.str(
    "Note body in Markdown (max 50 000 chars). Attached files are referenced "
    "as `file:<token>` (tokens from m1_files_list).", maxLength=50_000)
_PINNED = S.bool("Pinned notes are shown first.")


@tool("m1_notes_list", group="notes", title="Нотатки",
      description="""
List the user's M1 ID notes, pinned first, then most recently updated.
Each item: id, title, preview (first ~160 chars without Markdown), pinned,
created_at/updated_at (ISO, server time). Bodies are NOT included — use
m1_note_get for the full Markdown. `q` does a case-insensitive substring
search in title and body; `pinned_only` and `limit` are applied on top.""",
      schema=obj({
          "q": S.str("Search text (substring of title or body).", maxLength=100),
          "pinned_only": S.bool("Return only pinned notes."),
          "limit": S.int("Max items to return (default: all, up to 2000).",
                         minimum=1, maximum=2000),
      }))
async def notes_list(ctx, args):
    q = (args.get("q") or "").strip()
    data = await ctx.get("/api/notes", params={"q": q} if q else None)
    items = list((data or {}).get("items") or [])
    if args.get("pinned_only"):
        items = [n for n in items if n.get("pinned")]
    total = len(items)
    if args.get("limit"):
        items = items[: int(args["limit"])]
    return {"items": items, "total": total}


@tool("m1_note_get", group="notes", title="Нотатка",
      description="""
Return one note with its full Markdown `body` plus id, title, preview,
pinned, created_at, updated_at.""",
      schema=obj({"note_id": _NOTE_ID}, ["note_id"]))
async def note_get(ctx, args):
    return await ctx.get(f"/api/notes/{int(args['note_id'])}")


@tool("m1_note_create", group="notes", title="Створити нотатку",
      read_only=False,
      description="""
Create a new note (limit 2000 notes per user). Returns the created note
with its id and full body.""",
      schema=obj({"title": _TITLE, "body": _BODY, "pinned": _PINNED}))
async def note_create(ctx, args):
    if not (args.get("title") or "").strip() and not (args.get("body") or "").strip():
        raise ToolError("Provide at least a title or a body")
    return await ctx.post("/api/notes", {
        "title": args.get("title") or "",
        "body": args.get("body") or "",
        "pinned": bool(args.get("pinned", False)),
    })


@tool("m1_note_update", group="notes", title="Змінити нотатку",
      read_only=False, idempotent=True,
      description="""
Update a note. Only the fields you pass are changed (title, body, pinned);
`body` replaces the whole Markdown text, so to append, read it with
m1_note_get first. Returns the updated note.""",
      schema=obj({"note_id": _NOTE_ID, "title": _TITLE, "body": _BODY,
                  "pinned": _PINNED}, ["note_id"]))
async def note_update(ctx, args):
    nid = int(args["note_id"])
    cur = await ctx.get(f"/api/notes/{nid}")
    payload = {
        "title": args["title"] if args.get("title") is not None else cur.get("title", ""),
        "body": args["body"] if args.get("body") is not None else cur.get("body", ""),
        "pinned": (bool(args["pinned"]) if args.get("pinned") is not None
                   else bool(cur.get("pinned"))),
    }
    return await ctx.put(f"/api/notes/{nid}", payload)


@tool("m1_note_delete", group="notes", title="Видалити нотатку",
      read_only=False, destructive=True,
      description="""
Permanently delete a note (no trash/undo). Files referenced in it are not
deleted. Confirm with the user first.""",
      schema=obj({"note_id": _NOTE_ID}, ["note_id"]))
async def note_delete(ctx, args):
    return await ctx.delete(f"/api/notes/{int(args['note_id'])}")


# ------------------------------------------------------------------ паролі

_ENTRY_ID = S.int("Vault entry id from m1_vault_list.", minimum=1)
_FIELD_KINDS = ["login", "password", "email", "phone", "url", "text", "secret"]
_FIELDS = S.arr(
    obj({
        "id": S.str("Existing field id (keep it when editing a field); omit "
                    "for a new field.", maxLength=32),
        "kind": S.enum(_FIELD_KINDS, "Field type. password/secret are masked "
                       "in lists; others are shown in plain text."),
        "label": S.str("Field label, e.g. 'Login', 'PIN'.", maxLength=60),
        "value": S.str("Field value.", maxLength=4000),
    }, ["kind", "value"]),
    "Entry fields in display order (max 40). Replaces ALL existing fields.",
    maxItems=40)
_VTITLE = S.str("Entry title / site name (stored unencrypted, searchable).",
                maxLength=200)
_GROUP = S.str("Group/folder name (stored unencrypted), '' for none.", maxLength=60)


@tool("m1_vault_list", group="vault", title="Паролі: список",
      description="""
List password-vault entries (pinned first, then by title). Each item: id,
title, group, pinned, updated_at, broken (true = cannot decrypt) and fields
[{id, kind, label, value, has_value}]. Values of password/secret fields are
MASKED here (value "" with has_value=true); other kinds are shown. Use
m1_vault_get to reveal secrets. `q` filters by title/group substring and
`group` by exact group name (applied locally).""",
      schema=obj({
          "q": S.str("Case-insensitive substring of title or group.", maxLength=100),
          "group": S.str("Exact group name.", maxLength=60),
      }))
async def vault_list(ctx, args):
    data = await ctx.get("/api/vault")
    items = list((data or {}).get("items") or [])
    q = (args.get("q") or "").strip().lower()
    if q:
        items = [e for e in items
                 if q in (e.get("title") or "").lower() or q in (e.get("group") or "").lower()]
    if args.get("group") is not None:
        g = args["group"].strip()
        items = [e for e in items if (e.get("group") or "") == g]
    return {"items": items, "total": len(items)}


@tool("m1_vault_get", group="vault", title="Паролі: запис (з паролями)",
      description="""
Return one vault entry with ALL field values REVEALED, including passwords
and secrets in plain text. Only call when the user explicitly needs the
secret; never repeat secrets unnecessarily. Shape as in m1_vault_list.""",
      schema=obj({"entry_id": _ENTRY_ID}, ["entry_id"]))
async def vault_get(ctx, args):
    return await ctx.get(f"/api/vault/{int(args['entry_id'])}")


def _fields_payload(fields: list[dict]) -> list[dict]:
    return [{"id": f.get("id") or "", "kind": f.get("kind") or "text",
             "label": f.get("label") or "", "value": f.get("value") or ""}
            for f in fields]


@tool("m1_vault_create", group="vault", title="Паролі: створити",
      read_only=False,
      description="""
Create a vault entry (limit 1000). Fields are encrypted at rest; title and
group are not. Returns the created entry with values revealed.""",
      schema=obj({"title": _VTITLE, "group": _GROUP, "pinned": S.bool("Pin to top."),
                  "fields": _FIELDS}, ["title"]))
async def vault_create(ctx, args):
    return await ctx.post("/api/vault", {
        "title": args.get("title") or "",
        "group": args.get("group") or "",
        "pinned": bool(args.get("pinned", False)),
        "fields": _fields_payload(args.get("fields") or []),
    })


@tool("m1_vault_update", group="vault", title="Паролі: змінити",
      read_only=False, idempotent=True,
      description="""
Update a vault entry. Only passed properties change. `fields`, if passed,
REPLACES the whole field list — to change one value, first m1_vault_get,
then send all fields back (keeping their ids) with the edit. Returns the
updated entry with values revealed.""",
      schema=obj({"entry_id": _ENTRY_ID, "title": _VTITLE, "group": _GROUP,
                  "pinned": S.bool("Pin to top."), "fields": _FIELDS}, ["entry_id"]))
async def vault_update(ctx, args):
    eid = int(args["entry_id"])
    cur = await ctx.get(f"/api/vault/{eid}")
    if args.get("fields") is not None:
        fields = _fields_payload(args["fields"])
    else:
        if cur.get("broken"):
            raise ToolError("Entry fields cannot be decrypted; pass `fields` "
                            "explicitly to overwrite them")
        fields = _fields_payload(cur.get("fields") or [])
    payload = {
        "title": args["title"] if args.get("title") is not None else cur.get("title", ""),
        "group": args["group"] if args.get("group") is not None else cur.get("group", ""),
        "pinned": (bool(args["pinned"]) if args.get("pinned") is not None
                   else bool(cur.get("pinned"))),
        "fields": fields,
    }
    return await ctx.put(f"/api/vault/{eid}", payload)


@tool("m1_vault_delete", group="vault", title="Паролі: видалити",
      read_only=False, destructive=True,
      description="""
Permanently delete a vault entry and all its stored credentials (no undo).
Confirm with the user first.""",
      schema=obj({"entry_id": _ENTRY_ID}, ["entry_id"]))
async def vault_delete(ctx, args):
    return await ctx.delete(f"/api/vault/{int(args['entry_id'])}")

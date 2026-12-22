"""Здача нотатки як домашнього завдання.

Два шляхи (обирає студент у модалці здачі або MCP `m1_homework_submit`):

1. Напряму в MyStat (provider=itstep): нотатка → чистий текст
   (`plain_text`) і лягає в answerText. Markdown прибирається з розумом:
   заголовки, списки, чекбокси й таблиці лишаються читабельними,
   посилання — «текст (url)». Прикріплені файли `file:<token>` НЕ
   перезаливаються (MyStat приймає лише один файл): у кінці тексту
   з'являється список «Вкладення» з їхніми прямими fs-посиланнями.
   Підходить і для есе (есе = лише текст).

2. Через M1 Provider (provider=m1): створюється коротке посилання
   kind="note", яке зберігає ЗНІМОК нотатки на момент здачі (назва,
   Markdown, безпечний HTML, вкладення). Вчитель бачить гарну сторінку
   (m1_pages.note_page). Пізніші правки нотатки вчитель НЕ бачить, доки
   студент сам не натисне «Оновити з нотатки» (`update_link_from_note`):
   це нова версія в історії посилання (source="note"), її можна
   повернути, як і будь-яку іншу. Для есе цей шлях заборонений.

Безпека: `file:<token>` чужих або неіснуючих файлів вилучаються зі
знімка/тексту повністю (вчитель не побачить ні чипа, ні токена).
Ліміт: тіло нотатки ≤ 1 МБ (UTF-8).
"""
from __future__ import annotations

import asyncio
import json
import re

from app.core.responses import ApiError
from app.services import links

MAX_NOTE_BYTES = 1024 * 1024
TITLE_MAX = 200

_FILE_REF = re.compile(r"(^|[^A-Za-z0-9])file:([A-Za-z0-9]{16})(?![A-Za-z0-9])")
_FENCE = re.compile(r"^\s*(```|~~~)")


# ================================================================ нотатка

def load_note(user_id: int, note_id: int):
    """Нотатка власника; чужа і неіснуюча однаково → 404 note_not_found."""
    from app.db.notes_db import Note, new_notes_session

    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        raise ApiError(422, "note_not_found", "note_id", "bad_note_id")
    db = new_notes_session()
    try:
        n = db.get(Note, nid)
        if n is None or int(n.user_id or 0) != int(user_id):
            raise ApiError(404, "note_not_found", "note_id", "note_not_found")
        db.expunge(n)
        return n
    finally:
        db.close()


def tokens_in(md: str) -> list[str]:
    """Унікальні file:<token> у порядку появи."""
    seen: dict[str, None] = {}
    for m in _FILE_REF.finditer(md or ""):
        seen.setdefault(m.group(2), None)
    return list(seen)


def resolve_attachments(user_id: int, tokens: list[str]) -> dict[str, dict]:
    """token → {token, name, url, size, content_type} лише для файлів
    ВЛАСНИКА з непорожнім fs-посиланням. Решта токенів відкидається."""
    if not tokens:
        return {}
    from app.db.notes_db import NoteFile, new_notes_session

    db = new_notes_session()
    try:
        rows = (db.query(NoteFile)
                .filter(NoteFile.user_id == int(user_id),
                        NoteFile.token.in_(list(tokens)))
                .all())
        out: dict[str, dict] = {}
        for r in rows:
            url = (r.url or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                continue
            out[r.token] = {
                "token": r.token,
                "name": (r.name or r.orig_name or "файл")[:200],
                "url": url,
                "size": int(r.size or 0) or None,
                "content_type": r.content_type or "",
            }
        return out
    finally:
        db.close()


def drop_foreign_refs(md: str, allowed: set[str] | dict) -> str:
    """Прибрати file:<token>, яких немає серед дозволених (чужі/видалені)."""
    def _sub(m: re.Match) -> str:
        return m.group(0) if m.group(2) in allowed else m.group(1)
    return _FILE_REF.sub(_sub, md or "")


def prepare(user_id: int, note_id: int) -> dict:
    """Нотатка → {note_id, title, md, attachments[], dropped, size,
    note_updated_at}. Перевіряє власника, ліміт 1 МБ і що є що здавати."""
    n = load_note(user_id, note_id)
    body = n.body or ""
    size = len(body.encode("utf-8"))
    if size > MAX_NOTE_BYTES:
        raise ApiError(413, "note_too_large", "note_id", "note_body_exceeds_1mb")
    title = (n.title or "").strip()[:TITLE_MAX]
    if not body.strip() and not title:
        raise ApiError(422, "note_empty", "note_id", "note_is_empty")
    toks = tokens_in(body)
    found = resolve_attachments(user_id, toks)
    md = drop_foreign_refs(body, found)
    attachments = [found[t] for t in toks if t in found]
    upd = None
    if getattr(n, "updated_at", None):
        try:
            upd = n.updated_at.isoformat(timespec="seconds")
        except Exception:
            upd = None
    return {"note_id": n.id, "title": title, "md": md,
            "attachments": attachments,
            "dropped": len(toks) - len(attachments),
            "size": size, "note_updated_at": upd}


# ================================================================ чистий текст

# URL: один рівень збалансованих дужок + необов'язковий заголовок "…"
_URL_PART = r"((?:[^()\s]|\([^()\s]*\))+)(?:\s+\"[^\"\n]*\")?"
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(" + _URL_PART + r"\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(" + _URL_PART + r"\)")


def _inline_plain(src: str, names: dict[str, str]) -> str:
    """Інлайн-Markdown → текст: без **, *, ~~, `; посилання «текст (url)»."""
    stash: list[str] = []

    def put(s: str) -> str:
        stash.append(s)
        return f"\x01{len(stash) - 1}\x01"

    t = (src or "").replace("\x01", "")
    t = re.sub(r"\\([\\`*_~\[\]#>+\-.!|()])", lambda m: put(m.group(1)), t)
    t = re.sub(r"`([^`]+)`", lambda m: put(m.group(1)), t)
    t = _FILE_REF.sub(
        lambda m: m.group(1) + (put(f"[файл: {names[m.group(2)]}]")
                                if m.group(2) in names else ""), t)

    def _url_ok(u: str) -> bool:
        return u.lower().startswith(("http://", "https://", "mailto:"))

    def _img(m: re.Match) -> str:
        alt, url = m.group(1).strip(), m.group(2)
        if not _url_ok(url):
            return alt
        return put(f"{alt} ({url})" if alt else url)

    t = re.sub(_IMG_RE, _img, t)

    def _link(m: re.Match) -> str:
        text, url = m.group(1).strip(), m.group(2)
        if not _url_ok(url):
            return text
        plain = re.sub(r"[*_~`]", "", text)
        return put(url if (not plain or plain == url) else f"{plain} ({url})")

    t = re.sub(_LINK_RE, _link, t)
    # акценти: прибираємо маркери, текст лишаємо (тіло не перетинає маркер —
    # без квадратичного перебору на непарних маркерах)
    t = re.sub(r"\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*", r"\1", t)
    t = re.sub(r"(?<![\w_])__(?=\S)([^_\n]+?)(?<=\S)__(?![\w_])", r"\1", t)
    t = re.sub(r"(^|[^*\w])\*([^*\s](?:[^*]*[^*\s])?)\*(?!\*)", r"\1\2", t)
    t = re.sub(r"~~(?=\S)([^~\n]+?)(?<=\S)~~", r"\1", t)
    for _ in range(4):
        if "\x01" not in t:
            break
        t = re.sub(r"\x01(\d+)\x01",
                   lambda m: stash[int(m.group(1))]
                   if int(m.group(1)) < len(stash) else "", t)
    return t.replace("\x01", "")


_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def markdown_to_plain(md: str, names: dict[str, str] | None = None) -> str:
    """Markdown нотатки → читабельний чистий текст для answerText MyStat."""
    names = names or {}
    lines = (md or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    inl = lambda s: _inline_plain(s, names)  # noqa: E731
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE.match(line)
        if fence:
            marker = fence.group(1)
            i += 1
            buf = []
            while i < len(lines) and not lines[i].lstrip().startswith(marker):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append("")
            out.extend(buf)
            out.append("")
            continue
        if not line.strip():
            out.append("")
            i += 1
            continue
        # лінійний розбір заголовка (див. m1_pages.markdown_to_safe_html)
        h = re.match(r"^(#{1,6})(?:[ \t]+(.*))?$", line)
        if h:
            raw = (h.group(2) or "").rstrip()
            bare = raw.rstrip("#")
            if bare != raw and (not bare or bare[-1] in " \t"):
                raw = bare.rstrip()
            text = inl(raw).strip()
            out.append("")
            out.append(text)
            if len(h.group(1)) <= 2 and text:
                out.append(("=" if len(h.group(1)) == 1 else "-")
                           * min(max(len(text), 3), 60))
            out.append("")
            i += 1
            continue
        if re.match(r"^\s*([-*_])(\s*\1){2,}\s*$", line):
            out.append("")
            out.append("—" * 12)
            out.append("")
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) \
                and "-" in lines[i + 1]:
            out.append(" | ".join(inl(c) for c in _cells(line)))
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                out.append(" | ".join(inl(c) for c in _cells(lines[i])))
                i += 1
            continue
        q = re.match(r"^\s{0,3}>\s?(.*)$", line)
        if q:
            out.append("│ " + inl(q.group(1)))
            i += 1
            continue
        li = re.match(r"^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$", line)
        if li:
            indent = " " * min(len(li.group(1).replace("\t", "    ")), 12)
            mark, rest = li.group(2), li.group(3)
            task = re.match(r"^\[( |x|X)\]\s+(.*)$", rest)
            if task:
                box = "☐" if task.group(1) == " " else "☑"
                out.append(f"{indent}{box} {inl(task.group(2))}")
            elif mark[0].isdigit():
                out.append(f"{indent}{mark[:-1]}. {inl(rest)}")
            else:
                out.append(f"{indent}• {inl(rest)}")
            i += 1
            continue
        out.append(inl(line.rstrip()))
        i += 1
    # хвостові пробіли — построково (regex «[ \t]+\n» квадратичний на довгих пробілах)
    text = "\n".join(x.rstrip(" \t") for x in "\n".join(out).split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n")


def plain_text(prepared: dict, comment: str = "") -> str:
    """Готовий answerText: [коментар] + назва + текст + «Вкладення» з fs-URL."""
    names = {a["token"]: a["name"] for a in prepared.get("attachments") or []}
    parts: list[str] = []
    c = (comment or "").strip()
    if c:
        parts.append(c)
    title = (prepared.get("title") or "").strip()
    if title:
        parts.append(title)
    body = markdown_to_plain(prepared.get("md") or "", names)
    if body.strip():
        parts.append(body)
    atts = prepared.get("attachments") or []
    if atts:
        rows = [f"{k}. {a['name']} — {a['url']}" for k, a in enumerate(atts, 1)]
        parts.append("Вкладення:\n" + "\n".join(rows))
    return "\n\n".join(parts).strip()


# ================================================================ знімок

def build_snapshot(user_id: int, note_id: int) -> dict:
    """Знімок для M1 Provider: prepare() + безпечний HTML."""
    from app.services import m1_pages

    p = prepare(user_id, note_id)
    by_tok = {a["token"]: a for a in p["attachments"]}

    def _resolve(token: str) -> dict | None:
        a = by_tok.get(token)
        return ({"name": a["name"], "size": a["size"], "url": a["url"]}
                if a else None)

    p["html"] = m1_pages.markdown_to_safe_html(p["md"], resolve_file=_resolve)
    return p


def client_filename(snapshot: dict) -> str:
    """Підпис «файлу» в MyStat (clientFilename) для здачі нотаткою."""
    bad = '\\/:*?"<>|,\r\n\t'
    t = "".join(ch for ch in (snapshot.get("title") or "") if ch not in bad)
    return (t.strip(" .")[:120] or "Нотатка")


def _new_snapshot_row(slug: str, user_id: int, snap: dict) -> links.NoteSnapshot:
    return links.NoteSnapshot(
        slug=slug, user_id=int(user_id), note_id=int(snap["note_id"]),
        title=(snap.get("title") or "")[:255], body_md=snap.get("md") or "",
        body_html=snap.get("html") or "",
        attachments_json=json.dumps(snap.get("attachments") or [],
                                    ensure_ascii=False),
        note_updated_at=(snap.get("note_updated_at") or "")[:40],
        size=int(snap.get("size") or 0), created_at=links.utcnow())


def create_note_link(*, account, homework_id: int, hw_title: str = "",
                     hw_subject: str = "", hw_due: str = "",
                     snapshot: dict) -> links.M1Link:
    """Нове посилання kind="note" + знімок + версія v1 (source="submit")."""
    from app.services import submission_edit as se

    links.ensure_note_schema()
    se.ensure_schema()
    row = links.create_link(
        user_id=account.user_id, account_id=account.id,
        account_seq=account.user_seq, homework_id=homework_id,
        hw_title=hw_title, hw_subject=hw_subject, hw_due=hw_due,
        kind="note", target_url="")
    db = links.new_session()
    try:
        r = db.get(links.M1Link, row.slug)
        s = _new_snapshot_row(r.slug, r.user_id, snapshot)
        db.add(s)
        db.flush()
        r.target_url = links.note_target(s.id)
        r.media_json = ""
        se._record(db, r, source="submit", label=s.title or "Нотатка",
                   size=s.size or 0)
        db.commit()
        db.refresh(r)
        db.expunge(r)
        return r
    finally:
        db.close()


def prune_note_snapshots(db, slug: str, keep_target: str) -> None:
    """Знімки slug, на які вже не вказує ні посилання, ні жодна версія
    історії (обрізаної до HISTORY_MAX), — видаляємо. Викликати після
    будь-якого _record (обрізання історії) та при деактивації посилання."""
    from app.services.submission_edit import LinkVersion

    keep = {links.note_snapshot_id(keep_target)}
    for (t,) in db.query(LinkVersion.target_url).filter(LinkVersion.slug == slug):
        keep.add(links.note_snapshot_id(t))
    keep.discard(None)
    (db.query(links.NoteSnapshot)
     .filter(links.NoteSnapshot.slug == slug,
             ~links.NoteSnapshot.id.in_(list(keep) or [-1]))
     .delete(synchronize_session=False))


async def update_link_from_note(user_id: int, slug: str,
                                note_id: int | None = None) -> dict:
    """«Оновити з нотатки» / «Замінити нотаткою»: новий знімок як нова
    версія того самого посилання. note_id=None — та сама нотатка, що в
    поточному знімку. Якщо нічого не змінилось — версія не створюється
    (у відповіді unchanged=true)."""
    from app.services import submission_edit as se

    se.ensure_schema()
    links.ensure_note_schema()
    row0 = await asyncio.to_thread(se.check_owned_active, user_id, slug)
    if note_id is None:
        cur = links.load_note_snapshot(row0) if row0.kind == "note" else None
        if cur is None or not cur.note_id:
            raise ApiError(422, "link_note_required", "note_id",
                           "pass_note_id_link_is_not_a_note")
        note_id = cur.note_id
    snap = await asyncio.to_thread(build_snapshot, user_id, int(note_id))
    async with se._lock_for(slug):
        db = links.new_session()
        try:
            row = se._load_owned(db, slug, user_id)
            if row.kind == "note":
                cur = links.load_note_snapshot(row)
                if cur is not None and cur.note_id == snap["note_id"] \
                        and (cur.title or "") == (snap["title"] or "")[:255] \
                        and (cur.body_md or "") == snap["md"] \
                        and links.note_attachments(cur) == snap["attachments"]:
                    out = se.edit_view(db, row)
                    out["unchanged"] = True
                    return out
            se._seed_original(db, row)
            s = _new_snapshot_row(row.slug, row.user_id, snap)
            db.add(s)
            db.flush()
            row.kind = "note"
            row.target_url = links.note_target(s.id)
            row.media_json = ""
            se._record(db, row, source="note", label=s.title or "Нотатка",
                       size=s.size or 0)
            db.flush()
            prune_note_snapshots(db, slug, row.target_url)
            db.commit()
            se._purge_media_cache(slug)
            out = se.edit_view(db, row)
            out["unchanged"] = False
            return out
        finally:
            db.close()


def preview(user_id: int, note_id: int) -> dict:
    """Що побачить вчитель: чистий текст (itstep) + вкладення (для модалки)."""
    p = prepare(user_id, note_id)
    return {
        "note_id": p["note_id"],
        "title": p["title"],
        "text": plain_text(p),
        "attachments": [{"name": a["name"], "size": a["size"], "url": a["url"]}
                        for a in p["attachments"]],
        "dropped": p["dropped"],
        "size": p["size"],
        "note_updated_at": p["note_updated_at"],
    }


def note_view(link_row) -> dict | None:
    """Короткий опис знімка посилання (для відповідей API/MCP)."""
    try:
        return links.note_info(link_row)
    except Exception:
        return None

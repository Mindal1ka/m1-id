"""MCP-інструменти групи «study»: головна, ДЗ, розклад, оцінки, активність,
прогрес, рейтинг, новини, довідка і перегляд файлів ДЗ.

Тонкі обгортки над /api/app/* (routers/app_api.py, services/app_data.py) та
/api/app/files/view (routers/fileview.py). Номер акаунта MyStat іде в
query-параметр `__account`.
"""
from __future__ import annotations

import html
import re
from typing import Any

from app.mcp.registry import S, ToolError, ToolResult, clean, obj, tool
from app.mcp.uploads import UPLOAD_HINT, resolve_files

# Ліміти для бінарних відповідей (див. спільні правила MCP)
_TEXT_MAX = 200 * 1024
_BLOB_MAX = 20 * 1024 * 1024
# розширення, які для octet-stream пробуємо показати текстом
_TEXT_EXT = {"txt", "md", "csv", "json", "xml", "html", "htm", "css", "js", "ts",
             "py", "java", "c", "cpp", "h", "cs", "php", "sql", "yml", "yaml",
             "ini", "log", "svg"}

_HW_STATUS_DOC = (
    "Homework status codes: 3 = pending (to do; MyStat's overdue 6 and "
    "retake 5 are folded into 3 — see overdue_days / is_retake), "
    "2 = submitted, awaiting teacher check, 1 = done (checked, has mark).")
_HW_KIND_DOC = (
    "kind: independent_work (ospr 0), practice_work (ospr 1), "
    "essay (is_autotest = 2: answer is TEXT ONLY, no files, no retake), "
    "test (other non-zero is_autotest; auto-checked).")

_HW_COINS_DOC = (
    "Coins: submitting homework does NOT earn coins in MyStat - there is no "
    "per-homework reward. late_penalty = coins DEDUCTED from the student's "
    "balance to submit work whose deadline passed more than 182 days ago "
    "(0 = free; this is the usual case); retake_cost = coins deducted for a "
    "retake request of already checked work. Coins/crystals are awarded by "
    "the school for marks/attendance etc. - see m1_activity.")

_FORCE = S.bool("true = bypass the server cache and refetch from MyStat "
                "(slower; use only when fresh data is needed).")


def _acc(args: dict) -> dict:
    """account_id → query-параметр __account (None не передається)."""
    return {"__account": args.get("account_id")}


def _q(args: dict, *keys: str) -> dict:
    out = _acc(args)
    out.update(clean(args, *keys))
    return out


def _binary_result(data: bytes, mime: str, name: str, uri: str) -> ToolResult:
    """Байти файла → зображення / текст / blob (з лімітом розміру)."""
    size = len(data)
    label = name or "file"
    caption = f"{label} ({mime}, {size} bytes)"
    if mime.startswith("image/") and mime != "image/svg+xml" and size <= _BLOB_MAX:
        return ToolResult.image(data, mime, caption)
    ext = label.rsplit(".", 1)[-1].lower() if "." in label else ""
    texty = (mime.startswith("text/") or mime in ("application/json", "application/xml")
             or (mime == "application/octet-stream" and ext in _TEXT_EXT))
    if size <= _TEXT_MAX and texty and not data.startswith((b"%PDF", b"PK\x03\x04")):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and "\x00" not in text:
            return ToolResult.text(f"{caption}\n\n{text}")
    if size > _BLOB_MAX:
        raise ToolError(f"{label} is too large for MCP ({size} bytes, limit {_BLOB_MAX})")
    return ToolResult.blob(data, mime, uri, caption)


_TAG_BREAK = re.compile(r"(?i)<\s*(br|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>")
_TAG_LI = re.compile(r"(?i)<\s*li\b[^>]*>")
_TAG_ANY = re.compile(r"<[^>]+>")
_TAG_IMG_SRC = re.compile(r"(?i)<img\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"][^>]*>")


def _html_to_text(raw: str) -> str:
    """Грубе HTML → текст для моделі (без base64-картинок і розмітки)."""
    if not raw:
        return ""
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", raw)
    s = _TAG_IMG_SRC.sub(
        lambda m: "" if m.group(1).startswith("data:") else f" [image: {m.group(1)}] ", s)
    s = _TAG_BREAK.sub("\n", s)
    s = _TAG_LI.sub("\n• ", s)
    s = _TAG_ANY.sub("", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


# ------------------------------------------------------------------ головна


@tool("m1_dashboard", group="study", title="Головна",
      description="""
Everything for the home screen in one call: user (fio, group_name,
branch_name, logbook_id), balances (coins/cristals/achivements + unread
counters), homework_counts {pending, checking, done}, nearest_deadlines
(pending homework sorted by due date), today_lessons, week_lessons_total,
marks_summary {overall_avg, recent}. meta = cache fetched_at per section (ISO).
Good first call for "what's up today / what do I need to do".""",
      schema=obj({"force": _FORCE, "account_id": S.account()}))
async def dashboard(ctx, args):
    return await ctx.get("/api/app/dashboard", params=_q(args, "force"))


# ------------------------------------------------------------------ домашні завдання


@tool("m1_homework_list", group="study", title="Домашні завдання",
      description=f"""
List the student's homework (all statuses). Each item: id, subject, title
(may contain HTML), teacher, assigned, due (YYYY-MM-DD...), status,
status_label, mark, attachment (teacher file exists), answer (student answered),
kind, is_test, is_essay, is_retake, overdue_days, late_penalty, retake_cost.
{_HW_STATUS_DOC}
{_HW_KIND_DOC}
{_HW_COINS_DOC}
MyStat returns the whole list at once; filters and offset/limit below are
applied by this tool. Also returns counts {{pending, checking, done}} (all
items), subjects, total, matched. Use m1_homework_get for details/files.""",
      schema=obj({
          "status": S.arr(S.enum([3, 2, 1], "3 pending, 2 checking, 1 done."),
                          "Keep only these status codes.", minItems=1, maxItems=3),
          "kind": S.arr(S.enum(["independent_work", "practice_work", "essay", "test"],
                               "Homework type."),
                        "Keep only these types.", minItems=1, maxItems=4),
          "subject": S.str("Case-insensitive substring of the subject name.",
                           minLength=1, maxLength=200),
          "overdue_only": S.bool("true = only pending homework past its due date."),
          "offset": S.int("Skip this many matched items (default 0).", minimum=0),
          "limit": S.int("Max items to return (default 50).", minimum=1, maximum=500),
          "force": _FORCE,
          "account_id": S.account(),
      }))
async def homework_list(ctx, args):
    data = await ctx.get("/api/app/homework", params=_q(args, "force"))
    items: list[dict[str, Any]] = list((data or {}).get("items") or [])
    if args.get("status"):
        st = set(args["status"])
        items = [h for h in items if h.get("status") in st]
    if args.get("kind"):
        kinds = set(args["kind"])
        items = [h for h in items if h.get("kind") in kinds]
    if args.get("subject"):
        needle = str(args["subject"]).casefold()
        items = [h for h in items if needle in str(h.get("subject") or "").casefold()]
    if args.get("overdue_only"):
        items = [h for h in items if h.get("status") == 3 and (h.get("overdue_days") or 0) > 0]
    offset = int(args.get("offset") or 0)
    limit = int(args.get("limit") or 50)
    page = items[offset:offset + limit]
    return {
        "items": page,
        "matched": len(items),
        "offset": offset,
        "returned": len(page),
        "has_more": offset + len(page) < len(items),
        "counts": (data or {}).get("counts"),
        "subjects": (data or {}).get("subjects"),
        "total": (data or {}).get("total"),
    }


@tool("m1_homework_get", group="study", title="Картка ДЗ",
      description=f"""
Full homework card (live from MyStat): subject, title, teacher, status,
status_label, assigned, due (the deadline MyStat shows), description (teacher's text),
attachment (teacher file URL; open with m1_file_view), mark, answer_text,
answer_files (URLs of the latest submission), submitted_at, submission_id
(only when submitted), is_retake (returned for redo), can_retake,
is_academic_holiday, late_penalty, retake_cost, kind, is_test, is_essay, autotest_status/result,
teacher_comment, history (communication: type, text, date, file).
{_HW_STATUS_DOC}
{_HW_KIND_DOC}
{_HW_COINS_DOC}""",
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "account_id": S.account(),
      }, ["homework_id"]))
async def homework_get(ctx, args):
    return await ctx.get(f"/api/app/homework/{int(args['homework_id'])}",
                         params=_acc(args))


@tool("m1_homework_submit", group="study", title="Здати ДЗ",
      read_only=False, destructive=True,
      description=f"""
Submit homework to the teacher (visible to them; status becomes 2 =
checking). Provide answer_text and/or files and/or link. MyStat accepts ONE
file per submission: several files (or one non-png/jpg) are packed into one
.zip; files are renamed to "Surname_Name" unless rename=false. Limits: 25 MB
per file / per resulting archive, 60 MB total, 50 files.
Essay (is_essay / kind=essay): send answer_text only, no files/link.
Allowed for status 3 (pending/overdue/returned). Status 2 (awaiting check)
cannot be submitted again; during academic leave nothing can be submitted.
Status 1 (checked) can only be RETAKEN with retake=true (costs retake_cost = 2
coins, not for essays) - ask the user explicitly first. Submitting does not earn
coins; it COSTS late_penalty coins only when the deadline passed >182 days ago
(check late_penalty in m1_homework_get first). Confirm with the user first.
Returns submission_id, status, files (uploaded links), archived, archived_name,
m1_link (when provider=m1).
SUBMIT A NOTE: pass note_id (from m1_notes_list) INSTEAD of files/link
(answer_text then is an optional comment). provider decides how:
  - provider=itstep: the note becomes clean plain text in the answer
    (Markdown stripped, lists/headings readable, links as "text (url)");
    files attached in the note (file:<token>) are NOT re-uploaded - they are
    listed as direct links at the end of the text. Works for essays.
  - provider=m1: an M1 short link with a SNAPSHOT of the note (title,
    formatted text, attachments) - the teacher sees a rendered note page.
    Later note edits are NOT visible until they are pushed with
    m1_homework_note_update. NOT allowed for essays
    (hw_essay_note_m1) - use provider=itstep for essays.
  References to files the user does not own are dropped. Note body <= 1 MB.
  Result also has note {{note_id, title, attachments, dropped, mode}}.
How to pass files: """ + UPLOAD_HINT,
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "answer_text": S.str("Answer text / comment for the teacher. For an essay this "
                               "IS the answer (MyStat itself has no length limit; the "
                               "M1 ID backend caps a form field at 1 MB of UTF-8, i.e. "
                               "~500k Cyrillic chars).",
                               maxLength=500000),
          "files": S.files(),
          "link": S.str("External http(s) URL sent instead of / in addition to a "
                        "file; MyStat shows it as the solution file.",
                        maxLength=2000),
          "zip_mode": S.enum(["auto", "always", "off"],
                             "auto (default): zip only when needed; always: zip even "
                             "one image; off: never zip (several files then fail)."),
          "zip_name": S.str("Archive/file base name without extension; supports "
                            "{surname}, {name}, {n}. Default Surname_Name.",
                            maxLength=200),
          "compress_level": S.int("Zip compression 0 (store) .. 9 (max). Default 6.",
                                  minimum=0, maximum=9),
          "rename": S.bool("Rename files to Surname_Name (default true)."),
          "provider": S.enum(["itstep", "m1"],
                             "itstep (default): direct itstep file link; m1: M1 ID short "
                             "link /api/v1/files/<slug> pointing to the same file/URL."),
          "open_in_browser": S.bool("provider=m1 with media files only: open a gallery "
                                    "page instead of a download redirect."),
          "retake": S.bool("Resubmit already CHECKED work (status 1); costs 2 coins. "
                           "Only after explicit user consent."),
          "note_id": S.int("Submit this note (id from m1_notes_list) as the work. "
                           "Not combinable with files/link. provider=itstep -> "
                           "plain text answer (+ attachment links), works for "
                           "essays; provider=m1 -> note snapshot page via short "
                           "link, not for essays.", minimum=1),
          "account_id": S.account(),
      }, ["homework_id"]))
async def homework_submit(ctx, args):
    files = await resolve_files(ctx, args.get("files"), "files", max_files=50)
    text = str(args.get("answer_text") or "")
    link = str(args.get("link") or "").strip()
    note_id = args.get("note_id")
    if note_id is not None and (files or link):
        raise ToolError("note_id cannot be combined with files or link")
    if not files and not text.strip() and not link and note_id is None:
        raise ToolError("Nothing to submit: give answer_text, files, link or note_id")
    form: dict[str, str] = {"comment": text}
    if note_id is not None:
        form["note_id"] = str(int(note_id))
    for key in ("zip_mode", "zip_name", "provider"):
        if args.get(key) is not None:
            form[key] = str(args[key])
    if link:
        form["link"] = link
    if args.get("compress_level") is not None:
        form["compress_level"] = str(int(args["compress_level"]))
    for key in ("rename", "open_in_browser", "retake"):
        if args.get(key) is not None:
            form[key] = "true" if args[key] else "false"
    return await ctx.post(f"/api/app/homework/{int(args['homework_id'])}/submit",
                          params=_acc(args), data=form, files=files or None)


@tool("m1_homework_submission_delete", group="study", title="Видалити здану роботу",
      read_only=False, destructive=True,
      description="""
Delete the student's submitted answer of a homework while it is still
status 2 (awaiting check); the homework returns to pending (if the deadline
already passed it becomes overdue). Refused (hw_nothing_to_delete) for any
other status and during academic leave (hw_academic_holiday). Irreversible — confirm with
the user first. Returns {deleted, submission_id}.""",
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "account_id": S.account(),
      }, ["homework_id"]))
async def homework_submission_delete(ctx, args):
    return await ctx.delete(f"/api/app/homework/{int(args['homework_id'])}/submission",
                            params=_acc(args))


@tool("m1_homework_submission_replace", group="study", title="Замінити здану роботу",
      read_only=False, destructive=True,
      description="""
Replace a homework submission that is still status 2 (awaiting check) in
ONE action: the current submission is deleted and the new content
(answer_text and/or files and/or link) is submitted. Everything is
validated BEFORE deleting. If MyStat rejects the new submission after the
delete, the error is hw_replace_resubmit_required: the work was REMOVED from
review and must be submitted again (m1_homework_submit with the same
content) - tell the user immediately.
If the homework was submitted via M1 Provider (m1_link_get returns a link),
prefer m1_link_replace: it changes the content without any MyStat call.
Refused for status 1 (checked: hw_replace_checked - that is a paid retake via
m1_homework_submit retake=true), for not submitted work
(hw_replace_not_submitted) and during academic leave. Essay: text only.
Same file rules/limits as m1_homework_submit. Visible to the teacher and
resets the submission date - confirm with the user first.
How to pass files: """ + UPLOAD_HINT,
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "answer_text": S.str("New answer text / comment for the teacher.",
                               maxLength=500000),
          "files": S.files(),
          "link": S.str("External http(s) URL as the solution file.", maxLength=2000),
          "zip_mode": S.enum(["auto", "always", "off"],
                             "auto (default) / always / off - as in m1_homework_submit."),
          "zip_name": S.str("Archive/file base name; supports {surname}, {name}, {n}.",
                            maxLength=200),
          "rename": S.bool("Rename files to Surname_Name (default true)."),
          "provider": S.enum(["itstep", "m1"],
                             "itstep (default) or m1 (new M1 Provider short link)."),
          "open_in_browser": S.bool("provider=m1 with media files: gallery page."),
          "account_id": S.account(),
      }, ["homework_id"]))
async def homework_submission_replace(ctx, args):
    files = await resolve_files(ctx, args.get("files"), "files", max_files=50)
    text = str(args.get("answer_text") or "")
    link = str(args.get("link") or "").strip()
    if not files and not text.strip() and not link:
        raise ToolError("Nothing to submit: give answer_text, files or link")
    form: dict[str, str] = {"comment": text}
    for key in ("zip_mode", "zip_name", "provider"):
        if args.get(key) is not None:
            form[key] = str(args[key])
    if link:
        form["link"] = link
    for key in ("rename", "open_in_browser"):
        if args.get(key) is not None:
            form[key] = "true" if args[key] else "false"
    return await ctx.post(f"/api/app/homework/{int(args['homework_id'])}/replace",
                          params=_acc(args), data=form, files=files or None)


@tool("m1_homework_note_update", group="study", title="Оновити здачу з нотатки",
      read_only=False, destructive=True,
      description="""
Push a note into an M1 Provider submission: the homework's short link gets a
NEW snapshot of the note (title, formatted text, attachments) as a new version
in its history (restorable via m1_link_restore). Without note_id it refreshes
the SAME note that is currently submitted ("update from note"); with note_id
the content is replaced by that note (works for links that held a file/URL
too). No MyStat call - the teacher sees the new version at the same link.
Returns the link view with history and unchanged=true when the note did not
change (no version created). Give slug OR homework_id (active M1 link
required; see m1_link_get). Visible to the teacher - confirm with the user.""",
      schema=obj({
          "homework_id": S.int("Homework id from m1_homework_list.", minimum=1),
          "slug": S.str("Short link slug (instead of homework_id).", maxLength=16),
          "note_id": S.int("Note id from m1_notes_list; omit to refresh the "
                           "currently submitted note.", minimum=1),
          "account_id": S.account(),
      }))
async def homework_note_update(ctx, args):
    slug = str(args.get("slug") or "").strip()
    if not slug:
        if not args.get("homework_id"):
            raise ToolError("Give slug or homework_id")
        res = await ctx.get(f"/api/links/by-homework/{int(args['homework_id'])}",
                            params=_acc(args))
        link = (res or {}).get("link") if isinstance(res, dict) else None
        if not link:
            raise ToolError("This homework has no active M1 Provider link "
                            "(submitted directly or revoked)")
        slug = str(link.get("slug") or "")
    if not re.fullmatch(r"[A-Za-z0-9]{1,16}", slug):
        raise ToolError("Bad slug")
    body: dict[str, Any] = {}
    if args.get("note_id") is not None:
        body["note_id"] = int(args["note_id"])
    return await ctx.post(f"/api/links/{slug}/note", json=body)


# ------------------------------------------------------------------ розклад / оцінки


@tool("m1_schedule", group="study", title="Розклад",
      description="""
Lesson schedule for a week (Mon–Sun containing `date`) or a calendar month.
Returns kind, range, total_lessons, days[{date, weekday (Пн..Нд), lessons[{
lesson_no, start, end (HH:MM, Kyiv time), subject, theme, teacher, room, mark,
not_allowed, attendance, was, mark_type, homeworks[{id, mark, status}],
video, exam}]}]. mark_type ids: 0 testing, 1 coursework, 2 exam,
3 independent, 4 practical, 5 classwork, 6 control, 7 thematic.
Default: current week (Kyiv date).""",
      schema=obj({
          "kind": S.enum(["week", "month"], "week (default) or month."),
          "date": S.str("week: any day YYYY-MM-DD; month: YYYY-MM. Default today.",
                        pattern=r"^\d{4}-\d{2}(-\d{2})?$"),
          "force": _FORCE,
          "account_id": S.account(),
      }))
async def schedule(ctx, args):
    kind = args.get("kind") or "week"
    date = args.get("date")
    if date:
        if kind == "week" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ToolError("For kind=week date must be YYYY-MM-DD")
        if kind == "month":
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                date = date[:7]
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", date):
                raise ToolError("For kind=month date must be YYYY-MM")
    params = _q(args, "force")
    params["kind"] = kind
    if date:
        params["date"] = date
    return await ctx.get("/api/app/schedule", params=params)


@tool("m1_marks", group="study", title="Оцінки",
      description="""
Student marks. Returns overall_avg, total_marks, subjects[{subject, avg,
count, best, worst}], recent (8 latest) and items[{date, mark, subject, theme,
teacher, comment, type_work}] newest first. period=year (default) = the WHOLE
history; month = current month only. type_work ids: 0 testing, 1 coursework,
2 exam, 3 independent, 4 practical, 5 classwork, 6 control, 7 thematic.
`subject`/`limit` filter the items list locally (summary stays complete).""",
      schema=obj({
          "period": S.enum(["year", "month"], "year (all history, default) or month."),
          "subject": S.str("Case-insensitive substring of subject for items.",
                           minLength=1, maxLength=200),
          "limit": S.int("Max items to return (newest first).", minimum=1, maximum=2000),
          "force": _FORCE,
          "account_id": S.account(),
      }))
async def marks(ctx, args):
    data = await ctx.get("/api/app/marks", params=_q(args, "period", "force"))
    if not isinstance(data, dict):
        return data
    items = list(data.get("items") or [])
    if args.get("subject"):
        needle = str(args["subject"]).casefold()
        items = [m for m in items if needle in str(m.get("subject") or "").casefold()]
    matched = len(items)
    if args.get("limit"):
        items = items[:int(args["limit"])]
    data = dict(data)
    # фото викладачів — лише URL-шум для моделі
    data["items"] = [{k: v for k, v in m.items() if k != "photo"} for m in items]
    data["recent"] = [{k: v for k, v in m.items() if k != "photo"}
                      for m in (data.get("recent") or [])]
    data["items_matched"] = matched
    return data


@tool("m1_activity", group="study", title="Стрічка активності",
      description="""
Feed of rewards/activity (marks, attendance, achievements) newest first,
paginated: items[{id, date YYYY-MM-DD, title, subtitle, mark, icon,
awards[{alias (coins|cristals|...), value}]}], page, per_page, total_pages,
total_count, has_more.""",
      schema=obj({
          "page": S.int("Page number, from 1 (default 1).", minimum=1),
          "per_page": S.int("Items per page 1..50 (default 20).", minimum=1, maximum=50),
          "account_id": S.account(),
      }))
async def activity(ctx, args):
    return await ctx.get("/api/app/activity", params=_q(args, "page", "per_page"))


@tool("m1_progress", group="study", title="Прогрес",
      description="""
Average-grade progress charts by month: charts[{chart_type, average,
prev_average, points[{month YYYY-MM, points, prev}]}] (points=null = month
not reached yet), total_average, prev_total_average (previous period).""",
      schema=obj({"force": _FORCE, "account_id": S.account()}))
async def progress(ctx, args):
    return await ctx.get("/api/app/progress", params=_q(args, "force"))


@tool("m1_leaderboard", group="study", title="Рейтинг",
      description="""
Leaderboard. points{<scope>: {total, position, week_diff, month_diff}};
scopes[{key: group|stream, label, periods[{key, label}]}] — periods differ
by branch (academy: month/all_time; school: month/semester/year);
sections[scope][period] = {top (places 1-3), nearby (rows around the
student), new_students (no position)}, rows {id, fio, amount, position,
is_new}. Blocks are not contiguous (top 1-3 then e.g. 11-14).""",
      schema=obj({"force": _FORCE, "account_id": S.account()}))
async def leaderboard(ctx, args):
    data = await ctx.get("/api/app/leaderboard", params=_q(args, "force"))
    # фото учнів — URL-шум; прибираємо
    if isinstance(data, dict) and isinstance(data.get("sections"), dict):
        for periods in data["sections"].values():
            if not isinstance(periods, dict):
                continue
            for blocks in periods.values():
                if not isinstance(blocks, dict):
                    continue
                for key, rows in blocks.items():
                    if isinstance(rows, list):
                        blocks[key] = [{k: v for k, v in r.items() if k != "photo"}
                                       if isinstance(r, dict) else r for r in rows]
    return data


# ------------------------------------------------------------------ новини


@tool("m1_news_list", group="study", title="Новини",
      description="""
School/academy news feed, newest first: items[{id, type ('digest' = PDF
digest in `file`), file, title, preview, image (URL), is_viewed, published_at
YYYY-MM-DD, author, mark}], unread. Opening an item marks it viewed.
Use m1_news_get for the full text.""",
      schema=obj({"force": _FORCE, "account_id": S.account()}))
async def news_list(ctx, args):
    return await ctx.get("/api/app/news", params=_q(args, "force"))


@tool("m1_news_get", group="study", title="Новина",
      description="""
Full news item (live from MyStat): id, title, text (converted from HTML to
plain text; raw_html=true returns the original HTML instead), type, file
(PDF URL of a digest - the text may then be empty; open it with m1_file_view),
preview, image, published_at, author, mark, avg_mark.""",
      schema=obj({
          "news_id": S.int("News id from m1_news_list.", minimum=1),
          "raw_html": S.bool("true = return text as original HTML (default false)."),
          "account_id": S.account(),
      }, ["news_id"]))
async def news_get(ctx, args):
    data = await ctx.get(f"/api/app/news/{int(args['news_id'])}", params=_acc(args))
    if isinstance(data, dict) and not args.get("raw_html"):
        data = dict(data)
        data["text"] = _html_to_text(str(data.get("text") or ""))
    return data


# ------------------------------------------------------------------ файли


@tool("m1_reference_document", group="study", title="Довідка з місця навчання",
      description="""
Download the official enrollment certificate ("довідка", usually PDF)
generated by MyStat for the student. Returned as a file resource (or text if
it is text). Fails with reference_unavailable when MyStat does not offer the
certificate to this student (get-reference-status = false).""",
      schema=obj({
          "account_id": S.account(),
      }))
async def reference_document(ctx, args):
    params = _acc(args)
    params["type"] = 1
    data, mime, name = await ctx.binary("/api/app/reference-data",
                                        {k: v for k, v in params.items() if v is not None})
    return _binary_result(data, mime, name or "dovidka.pdf",
                          f"m1://reference-data/{params['type']}")


@tool("m1_file_view", group="study", title="Файл ДЗ",
      description="""
Download a homework file by URL: teacher attachment or student answer file
(`attachment` / `answer_files` / history `file` from m1_homework_get).
Only https://*.itstep.org/api/v1/files/... and M1 ID short links
(/api/v1/files/<slug>) are allowed. Images are returned as images, small
UTF-8 text files as text, others (pdf, docx, zip...) as a binary resource
(max 20 MB).""",
      schema=obj({
          "url": S.str("File URL (https://fsN.itstep.org/api/v1/files/...).",
                       minLength=8, maxLength=2000),
      }, ["url"]))
async def file_view(ctx, args):
    url = str(args["url"]).strip()
    data, mime, name = await ctx.binary("/api/app/files/view", {"url": url})
    if name:
        from urllib.parse import unquote
        name = unquote(name)
    return _binary_result(data, mime, name, url)

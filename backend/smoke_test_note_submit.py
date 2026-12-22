"""Smoke-test «Здати нотатку як ДЗ» (app/services/note_submit.py):

  • чистий текст із Markdown (заголовки, списки, чекбокси, таблиці,
    посилання «текст (url)», код, цитати, екранування);
  • пряма здача (itstep): answerText = коментар + нотатка + «Вкладення»
    з fs-URL, без перезаливу файлів; есе — можна (лише текст);
  • M1 Provider: посилання kind=note зі ЗНІМКОМ, публічна сторінка
    (екранування XSS, чужі file:-токени відкинуто, вкладення власника є),
    лічильник відкриттів і TG-сповіщення працюють, /download теж сторінка;
  • обмеження: есе через M1 → 422, нотатка + файли/посилання → 422, чужа
    нотатка → 404, тіло > 1 МБ → 413, порожня → 422;
  • «Оновити з нотатки» через історію версій (unchanged, restore, заміна
    іншою нотаткою, перехід URL ↔ нотатка), прибирання старих знімків;
  • відмова MyStat → посилання деактивоване; «Замінити роботу» нотаткою.

mapi і fs itstep підмінені (httpx.MockTransport / monkeypatch) — тест
офлайновий, реальний MyStat не викликається.

Запуск:  python smoke_test_note_submit.py   (з папки backend, venv активний)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

_tmp = tempfile.mkdtemp(prefix="m1id_notesub_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "notesub-secret-key-0123456789abcdef-0123"
os.environ["M1ID_TOKEN_ENC_KEY"] = "notesub-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.security import encrypt_secret  # noqa: E402
from app.db import notes_db  # noqa: E402
from app.db.base import SessionLocal, init_db  # noqa: E402
from app.db.models import MystatAccount, Snapshot, User  # noqa: E402
from app.db.notes_db import Note, NoteFile, init_notes_db  # noqa: E402
from app.services import links  # noqa: E402
from app.services import mystat_client as ms  # noqa: E402
from app.services import note_submit as ns  # noqa: E402
from app.services import ratelimit as _rl  # noqa: E402
from app.services import submission_edit as se  # noqa: E402

FAILS: list[str] = []
PASSED = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASSED
    print(("  ok   " if cond else "  FAIL ") + name
          + (f"  [{extra}]" if extra and not cond else ""))
    if cond:
        PASSED += 1
    else:
        FAILS.append(name)


def err_code(r) -> str:
    try:
        return (r.json().get("error") or [{}])[0].get("code") or ""
    except Exception:
        return ""


def add_account(uid: int, seq: int = 1) -> int:
    db = SessionLocal()
    if db.get(User, uid) is None:
        db.add(User(id=uid, username=f"u{uid}", username_lower=f"u{uid}",
                    email=f"u{uid}@example.com", password_hash="x"))
        db.commit()
    acc = MystatAccount(user_id=uid, user_seq=seq, label=f"acc{seq}",
                        branch_alias="pl", id_user_storage="1",
                        access_token_enc=encrypt_secret("MTOKEN"), language="uk",
                        fio="Іваненко Петро")
    db.add(acc)
    db.commit()
    aid = acc.id
    db.close()
    return aid


def add_file(uid: int, token: str, name: str, url: str, size: int = 2048) -> None:
    db = notes_db.new_notes_session()
    db.add(NoteFile(user_id=uid, token=token, name=name, orig_name=name,
                    size=size, content_type="application/pdf", url=url))
    db.commit()
    db.close()


def add_note(uid: int, title: str, body: str) -> int:
    db = notes_db.new_notes_session()
    n = Note(user_id=uid, title=title, body=body)
    db.add(n)
    db.commit()
    nid = n.id
    db.close()
    return nid


def set_note(nid: int, *, title: str | None = None, body: str | None = None) -> None:
    db = notes_db.new_notes_session()
    n = db.get(Note, nid)
    if title is not None:
        n.title = title
    if body is not None:
        n.body = body
    db.commit()
    db.close()


init_db()
init_notes_db()
links.init_links_db()
se.ensure_schema()

U1, U2 = 401, 402
ACC1 = add_account(U1)
ACC2 = add_account(U2)

TOK_OWN = "AAAAAAAAAAAAAAA1"
TOK_OWN2 = "AAAAAAAAAAAAAAA2"
TOK_FOREIGN = "BBBBBBBBBBBBBBB1"
TOK_GHOST = "CCCCCCCCCCCCCCC1"
URL_OWN = "https://fs9.itstep.org/api/v1/files/OWN1"
URL_OWN2 = "https://fs9.itstep.org/api/v1/files/OWN2"
URL_FOREIGN = "https://fs9.itstep.org/api/v1/files/FOREIGN"
add_file(U1, TOK_OWN, "Звіт.pdf", URL_OWN)
add_file(U1, TOK_OWN2, "схема.png", URL_OWN2, 500)
add_file(U2, TOK_FOREIGN, "чужий.pdf", URL_FOREIGN)

BODY = f"""# Лабораторна №3

Вступ із **жирним**, *курсивом*, ~~закресленим~~ і `кодом`.

## Хід роботи

- перший пункт
- [посилання](https://example.org/doc) і https://example.org/raw
  - вкладений
1. крок один
2. крок два
- [ ] не зроблено
- [x] зроблено

> цитата <b>не HTML</b>

| A | B |
|---|:-:|
| 1 | 2 |

```python
print("<script>")
```

---

Файл: file:{TOK_OWN} і ще file:{TOK_OWN2}, чужий file:{TOK_FOREIGN} та file:{TOK_GHOST}.
<script>alert(1)</script> [зло](javascript:alert(1)) ![img](https://img.example/x.png)
Екранування: \\*не курсив\\*
"""
TITLE = 'Мій <звіт> & "лаба"'
N1 = add_note(U1, TITLE, BODY)
N_FOREIGN = add_note(U2, "чужа", "секрет")
N_EMPTY = add_note(U1, "", "   ")
N_BIG = add_note(U1, "велика", "я" * (600 * 1024))  # ~1.2 МБ UTF-8
N2 = add_note(U1, "Друга нотатка", "Інший текст")

def seed_hw_snapshot() -> None:
    """snapshot «homework» — метадані ДЗ для картки на сторінці вчителя
    (здача інвалідує кеш, тож перед кожною M1-здачею кладемо знову)."""
    _db = SessionLocal()
    _db.query(Snapshot).filter(Snapshot.account_id == ACC1,
                               Snapshot.section == "homework").delete()
    _db.add(Snapshot(account_id=ACC1, section="homework", payload=json.dumps([
        {"status": 3, "data": [{"id": 500, "theme": "Цикли <for>",
                                "name_spec": "Python", "overdue_time": "2026-12-01"}]}])))
    _db.commit()
    _db.close()

# ------------------------------------------------------------------ 0) юніт
print("0) Markdown → чистий текст")
prep = ns.prepare(U1, N1)
check("prepare: вкладення лише власника, у порядку появи",
      [a["token"] for a in prep["attachments"]] == [TOK_OWN, TOK_OWN2])
check("prepare: 2 токени відкинуто (чужий + неіснуючий)", prep["dropped"] == 2)
check("prepare: чужого/неіснуючого токена немає в Markdown знімка",
      TOK_FOREIGN not in prep["md"] and TOK_GHOST not in prep["md"])
txt = ns.plain_text(prep, "Коментар для викладача")
lines = txt.split("\n")
check("коментар — першим абзацом, далі назва", lines[0] == "Коментар для викладача"
      and lines[2] == TITLE, str(lines[:3]))
check("заголовок h1 підкреслено =", "Лабораторна №3\n==============" in txt)
check("h2 підкреслено -", "Хід роботи\n----------" in txt)
check("акценти без маркерів", "Вступ із жирним, курсивом, закресленим і кодом." in txt)
check("пункти списку • і вкладеність", "• перший пункт" in txt and "  • вкладений" in txt)
check("посилання «текст (url)» + голий URL",
      "• посилання (https://example.org/doc) і https://example.org/raw" in txt)
check("нумерований список", "1. крок один" in txt and "2. крок два" in txt)
check("чекбокси ☐/☑", "☐ не зроблено" in txt and "☑ зроблено" in txt)
check("цитата │", "│ цитата <b>не HTML</b>" in txt)
check("таблиця без роздільника", "A | B" in txt and "1 | 2" in txt and "---|" not in txt)
check("код як є", 'print("<script>")' in txt)
check("лінія —", "—" * 12 in txt)
check("файли в тексті за іменем, чужий прибрано",
      "[файл: Звіт.pdf]" in txt and "[файл: схема.png]" in txt
      and "чужий" in txt and TOK_FOREIGN not in txt and URL_FOREIGN not in txt)
check("javascript:-посилання → лише текст", "зло" in txt and "javascript:" not in txt)
check("зображення → alt (url)", "img (https://img.example/x.png)" in txt)
check("екранування \\* → *", "*не курсив*" in txt)
check("блок «Вкладення» в кінці з fs-URL",
      txt.endswith(f"Вкладення:\n1. Звіт.pdf — {URL_OWN}\n2. схема.png — {URL_OWN2}"),
      txt[-160:])
check("без потрійних порожніх рядків", "\n\n\n" not in txt)

snap = ns.build_snapshot(U1, N1)
check("знімок: HTML без сирого <script>", "<script>" not in snap["html"]
      and "&lt;script&gt;" in snap["html"])
check("знімок: javascript: відкинуто", "javascript:" not in snap["html"])
check("знімок: чип файла з fs-URL", URL_OWN in snap["html"] and "fchip" in snap["html"])

from app.main import app  # noqa: E402
from app.deps import get_current_user  # noqa: E402

_s = SessionLocal()
USER1 = _s.get(User, U1)
USER2 = _s.get(User, U2)
_s.close()
CUR = {"user": USER1}
app.dependency_overrides[get_current_user] = lambda: CUR["user"]

# ------------------------------------------------------------------ моки mapi
S = {"status": 3, "autotest": 0, "create_status": 201, "stud_id": 77}
CALLS: list[str] = []
CREATED: list[dict] = []


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if request.method == "GET" and "/homework/" in path and path.rsplit("/", 1)[-1].isdigit():
        CALLS.append("card")
        return httpx.Response(200, json={"0": {
            "id": 500, "status": S["status"], "is_academic_holiday": 0,
            "is_autotest": S["autotest"], "homework_stud": {"id": S["stud_id"]}}})
    if request.method == "DELETE" and "/homework/delete/" in path:
        CALLS.append("delete")
        S["status"] = 3
        return httpx.Response(200, json=True)
    if path.endswith("/user/file-token") or request.url.host.startswith("fs"):
        CALLS.append("fs")  # здача нотаткою НІКОЛИ не перезаливає файли
        return httpx.Response(500, json={})
    if path.endswith("/homework/create"):
        CALLS.append("create")
        CREATED.append(json.loads(request.content or b"{}"))
        if S["create_status"] in (200, 201):
            S["status"] = 2
            return httpx.Response(201, json={"id": 901, "status": 2})
        return httpx.Response(S["create_status"], json=[{"message": "no"}])
    return httpx.Response(404, json={})


ms.set_transport(sync=httpx.MockTransport(handler), async_=httpx.MockTransport(handler))

NOTIFIED: list[str] = []


async def fake_notify(row) -> None:
    NOTIFIED.append(row.slug)
    links._mark_notified(row.slug)
    with links._notify_lock:
        links._notify_inflight.discard(row.slug)


links._send_notify = fake_notify


def submit(**form):
    _rl._buckets.clear()
    files = form.pop("files", None)
    return CUR_CLIENT.post("/api/app/homework/500/submit?__account=1",
                           data=form, files=files)


def open_page(slug: str, suffix: str = ""):
    _rl._buckets.clear()
    return CUR_CLIENT.get(f"/api/v1/files/{slug}{suffix}")


def wait_notify(n: int) -> None:
    for _ in range(40):
        if len(NOTIFIED) >= n:
            return
        time.sleep(0.05)


with TestClient(app) as c:
    CUR_CLIENT = c

    print("1) попередній перегляд")
    r = c.get(f"/api/links/notes/{N1}/preview")
    d = r.json().get("data") or {}
    check("preview 200", r.status_code == 200, r.text[:200])
    check("preview: текст, 2 вкладення, dropped=2",
          d.get("title") == TITLE and len(d.get("attachments") or []) == 2
          and d.get("dropped") == 2 and "Вкладення:" in d.get("text", ""))
    r = c.get(f"/api/links/notes/{N_FOREIGN}/preview")
    check("preview чужої нотатки → 404 note_not_found",
          r.status_code == 404 and err_code(r) == "note_not_found")

    print("2) пряма здача нотатки (itstep)")
    CALLS.clear()
    r = submit(note_id=str(N1), provider="itstep", comment="Привіт")
    d = r.json().get("data") or {}
    check("itstep 200", r.status_code == 200, r.text[:300])
    body = CREATED[-1] if CREATED else {}
    check("answerText = коментар + нотатка + вкладення",
          body.get("answerText", "").startswith("Привіт\n\n" + TITLE)
          and URL_OWN in body.get("answerText", ""))
    check("filename/clientFilename = null (файлів немає)",
          body.get("filename") is None and body.get("clientFilename") is None)
    check("жодного звернення до fs (без перезаливу)", "fs" not in CALLS, str(CALLS))
    check("відповідь містить note.mode=itstep",
          (d.get("note") or {}).get("mode") == "itstep" and d.get("m1_link") is None)

    print("3) M1 Provider: посилання зі знімком")
    S.update(status=3)
    seed_hw_snapshot()
    CALLS.clear()
    r = submit(note_id=str(N1), provider="m1", comment="див. посилання")
    d = r.json().get("data") or {}
    check("m1 200", r.status_code == 200, r.text[:300])
    lk = d.get("m1_link") or {}
    SLUG = lk.get("slug", "")
    body = CREATED[-1]
    check("filename = коротке посилання, clientFilename = назва нотатки",
          body.get("filename") == lk.get("url")
          and body.get("filename", "").endswith(f"/api/v1/files/{SLUG}")
          and body.get("clientFilename") == "Мій звіт & лаба")
    check("answerText = лише коментар", body.get("answerText") == "див. посилання")
    check("kind=note, target_url назовні порожній, note-інфо",
          lk.get("kind") == "note" and lk.get("target_url") == ""
          and (lk.get("note") or {}).get("note_id") == N1
          and (lk.get("note") or {}).get("attachments") == 2)
    check("без звернень до fs", "fs" not in CALLS)
    ldb = links.new_session()
    row = ldb.get(links.M1Link, SLUG)
    ldb.close()
    check("у БД target_url = note:<id знімка>",
          links.note_snapshot_id(row.target_url) is not None)
    hist = c.get(f"/api/links/{SLUG}/history").json()["data"]["items"]
    check("історія: v1 source=submit, label = назва",
          len(hist) == 1 and hist[0]["source"] == "submit" and hist[0]["label"] == TITLE
          and hist[0]["kind"] == "note")

    print("4) сторінка для вчителя")
    NOTIFIED.clear()
    r = open_page(SLUG)
    page = r.text
    check("200 text/html", r.status_code == 200
          and r.headers.get("content-type", "").startswith("text/html"))
    check("CSP і noindex", "default-src 'none'" in r.headers.get("content-security-policy", "")
          and "noindex" in r.headers.get("x-robots-tag", ""))
    check("назва екранована", "Мій &lt;звіт&gt; &amp; &quot;лаба&quot;" in page
          and "<звіт>" not in page)
    check("контекст ДЗ екранований", "Цикли &lt;for&gt;" in page and "Python" in page
          and "Цикли <for>" not in page and "01.12.2026" in page)
    check("жодного сирого <script> з нотатки",
          "<script>alert" not in page and "<b>не HTML</b>" not in page)
    check("javascript: не потрапив", "javascript:" not in page)
    check("вкладення власника з fs-URL", URL_OWN in page and URL_OWN2 in page
          and "Звіт.pdf" in page)
    check("чужий файл відсутній", URL_FOREIGN not in page and TOK_FOREIGN not in page
          and "чужий.pdf" not in page)
    check("форматування: заголовок, таблиця, чекбокс",
          "<h1>" in page and "<table>" in page and 'type="checkbox"' in page)
    ldb = links.new_session()
    opens1 = ldb.get(links.M1Link, SLUG).opens
    ldb.close()
    check("лічильник відкриттів +1", opens1 == 1)
    wait_notify(1)
    check("TG-сповіщення про відкриття надіслано", NOTIFIED == [SLUG], str(NOTIFIED))
    r = open_page(SLUG, "/download")
    check("/download для нотатки → та сама сторінка 200",
          r.status_code == 200 and "Звіт.pdf" in r.text)
    ldb = links.new_session()
    check("лічильник +1 ще раз", ldb.get(links.M1Link, SLUG).opens == 2)
    ldb.close()
    time.sleep(0.1)
    check("тротлінг TG: повторне відкриття не спамить", len(NOTIFIED) == 1)
    r = open_page(SLUG, "/media/0")
    check("/media для нотатки → 404", r.status_code == 404)

    print("5) знімок, а не жива нотатка + «Оновити з нотатки»")
    set_note(N1, body=BODY.replace("Лабораторна №3", "Лабораторна №3 (виправлено)"))
    r = open_page(SLUG)
    check("після правки нотатки вчитель бачить СТАРИЙ знімок",
          "(виправлено)" not in r.text)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={})
    d = r.json().get("data") or {}
    check("оновлення 200, unchanged=false", r.status_code == 200
          and d.get("unchanged") is False, r.text[:300])
    check("історія: v2 note (current) + v1 submit",
          [(h["version"], h["source"], h["current"]) for h in d.get("history", [])]
          == [(2, "note", True), (1, "submit", False)])
    r = open_page(SLUG)
    check("сторінка показує нову версію", "(виправлено)" in r.text)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={})
    check("повтор без змін → unchanged=true, без нової версії",
          r.json()["data"].get("unchanged") is True
          and len(r.json()["data"]["history"]) == 2)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/restore/1")
    check("restore v1 → 200", r.status_code == 200, r.text[:200])
    r = open_page(SLUG)
    check("після restore — знову початковий знімок", "(виправлено)" not in r.text
          and "Лабораторна №3" in r.text)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={"note_id": N2})
    d = r.json().get("data") or {}
    check("заміна іншою нотаткою", r.status_code == 200
          and (d.get("note") or {}).get("note_id") == N2 and d.get("current_label") == "Друга нотатка")
    r = open_page(SLUG)
    check("сторінка — друга нотатка", "Інший текст" in r.text)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={"note_id": N_FOREIGN})
    check("чужа нотатка → 404", r.status_code == 404 and err_code(r) == "note_not_found")

    print("6) перехід URL ↔ нотатка")
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/replace", data={"url": "https://example.org/x"})
    check("заміна на URL 200, kind=url", r.status_code == 200
          and r.json()["data"]["kind"] == "url" and r.json()["data"].get("note") is None)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={})
    check("«Оновити з нотатки» для URL-посилання без note_id → 422",
          r.status_code == 422 and err_code(r) == "link_note_required")
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={"note_id": N1})
    check("URL → нотатка з note_id", r.status_code == 200
          and r.json()["data"]["kind"] == "note")
    _rl._buckets.clear()
    r = c.patch(f"/api/links/{SLUG}/gallery", json={"enabled": True})
    check("галерея для нотатки → 422", r.status_code == 422)

    print("7) прибирання знімків")
    for i in range(se.HISTORY_MAX + 3):
        set_note(N1, body=f"версія {i}")
        _rl._buckets.clear()
        c.post(f"/api/links/{SLUG}/note", json={})
    ldb = links.new_session()
    n_snap = ldb.query(links.NoteSnapshot).filter(links.NoteSnapshot.slug == SLUG).count()
    ldb.close()
    check(f"знімків ≤ {se.HISTORY_MAX}", n_snap <= se.HISTORY_MAX, str(n_snap))
    r = open_page(SLUG)
    check("поточна версія на сторінці", f"версія {se.HISTORY_MAX + 2}" in r.text)
    set_note(N1, body=BODY)

    print("8) чужий користувач")
    CUR["user"] = USER2
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={"note_id": N_FOREIGN})
    check("не власник посилання → 403", r.status_code == 403)
    CUR["user"] = USER1

    print("9) обмеження здачі")
    S.update(status=3)
    CALLS.clear()
    r = submit(note_id=str(N1), provider="m1",
               files=[("files", ("a.txt", b"x", "text/plain"))])
    check("нотатка + файл → 422 hw_note_exclusive, без MyStat",
          r.status_code == 422 and err_code(r) == "hw_note_exclusive" and not CALLS)
    r = submit(note_id=str(N1), provider="itstep", link="https://example.org")
    check("нотатка + link → 422 hw_note_exclusive", err_code(r) == "hw_note_exclusive")
    r = submit(note_id=str(N_FOREIGN), provider="itstep")
    check("чужа нотатка → 404", r.status_code == 404 and err_code(r) == "note_not_found")
    r = submit(note_id=str(N_EMPTY), provider="itstep")
    check("порожня нотатка → 422 note_empty", err_code(r) == "note_empty")
    r = submit(note_id=str(N_BIG), provider="m1")
    check("нотатка > 1 МБ → 413 note_too_large",
          r.status_code == 413 and err_code(r) == "note_too_large")
    check("жодної здачі в MyStat для відхилених", "create" not in CALLS)

    print("10) есе")
    S.update(status=3, autotest=2)
    CALLS.clear()
    r = submit(note_id=str(N1), provider="m1")
    check("есе через M1 → 422 hw_essay_note_m1", r.status_code == 422
          and err_code(r) == "hw_essay_note_m1" and "create" not in CALLS)
    r = submit(note_id=str(N1), provider="itstep")
    check("есе напряму текстом → 200", r.status_code == 200, r.text[:200])
    check("есе: вкладення лише посиланнями в тексті",
          URL_OWN in CREATED[-1]["answerText"] and CREATED[-1]["filename"] is None)
    S.update(autotest=0)

    print("11) MyStat відхилив здачу → посилання деактивоване")
    S.update(status=3, create_status=422)
    r = submit(note_id=str(N1), provider="m1")
    check("422 hw_submit_rejected", err_code(r) == "hw_submit_rejected")
    ldb = links.new_session()
    last = (ldb.query(links.M1Link).filter(links.M1Link.kind == "note")
            .order_by(links.M1Link.created_at.desc()).first())
    ldb.close()
    check("нове note-посилання неактивне", last is not None and last.slug != SLUG
          and last.active is False)
    r = open_page(last.slug)
    check("його сторінка → 410", r.status_code == 410)
    S.update(create_status=201)

    print("12) «Замінити роботу» нотаткою (itstep)")
    S.update(status=2)
    CALLS.clear()
    _rl._buckets.clear()
    r = c.post("/api/app/homework/500/replace?__account=1",
               data={"note_id": str(N2), "comment": "нова версія"})
    check("replace 200", r.status_code == 200, r.text[:300])
    check("delete → create з текстом нотатки",
          "delete" in CALLS and CREATED[-1]["answerText"] == "нова версія\n\nДруга нотатка\n\nІнший текст")
    S.update(status=2)
    _rl._buckets.clear()
    r = c.post("/api/app/homework/500/replace?__account=1",
               data={"note_id": str(N2), "provider": "m1"})
    check("replace нотаткою через m1 → 422 hw_note_replace_m1",
          r.status_code == 422 and err_code(r) == "hw_note_replace_m1")

    print("13) вилучене посилання")
    c.delete(f"/api/links/{SLUG}")
    r = open_page(SLUG)
    check("вилучене → 410 без вмісту нотатки", r.status_code == 410
          and "Звіт.pdf" not in r.text)
    _rl._buckets.clear()
    r = c.post(f"/api/links/{SLUG}/note", json={})
    check("оновлення вилученого → 409 link_inactive", err_code(r) == "link_inactive")

print()
print(f"passed: {PASSED}, failed: {len(FAILS)}")
if FAILS:
    print("FAILED:", *FAILS, sep="\n  - ")
    sys.exit(1)
print("smoke_test_note_submit: OK")

"""Smoke-test «редагування здачі після здачі» (app/services/submission_edit.py):

  • M1 Provider: заміна вмісту посилання файлами (zip) / URL, галерея,
    історія версій + відновлення, обрізання історії до 20, ліміти,
    власність (403 для чужого), вилучене посилання (409), скидання кешу
    медіа, автододавання нових fs-файлів у «M1 Файли», старі ендпоінти
    PATCH /{slug} і POST /{slug}/file теж пишуть історію;
  • itstep «Замінити роботу» (status 2): щасливий шлях, збій здачі ПІСЛЯ
    видалення → hw_replace_resubmit_required, затримка статусу MyStat
    (повтор), заборони для status 1 / 3 / академвідпустки / есе з файлами
    і валідація вмісту ДО будь-якого запиту в MyStat.

mapi і fs itstep підмінені (httpx.MockTransport / monkeypatch) — тест
офлайновий, реальний MyStat не викликається.

Запуск:  python smoke_test_edit_submission.py   (з папки backend, venv активний)
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import zipfile

_tmp = tempfile.mkdtemp(prefix="m1id_editsub_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "editsub-secret-key-0123456789abcdef-0123"
os.environ["M1ID_TOKEN_ENC_KEY"] = "editsub-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.security import encrypt_secret  # noqa: E402
from app.db import notes_db  # noqa: E402
from app.db.base import SessionLocal, init_db  # noqa: E402
from app.db.models import MystatAccount, User  # noqa: E402
from app.db.notes_db import NoteFile, init_notes_db  # noqa: E402
from app.services import links  # noqa: E402
from app.services import ratelimit as _rl  # noqa: E402
from app.services import mystat_client as ms  # noqa: E402
from app.services import submission_edit as se  # noqa: E402

FAILS: list[str] = []
PASSED = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASSED
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if cond:
        PASSED += 1
    else:
        FAILS.append(name)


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


def files_of(uid: int) -> list[NoteFile]:
    db = notes_db.new_notes_session()
    try:
        return (db.query(NoteFile).filter(NoteFile.user_id == uid)
                .order_by(NoteFile.id).all())
    finally:
        db.close()


def err_code(r) -> str:
    try:
        return (r.json().get("error") or [{}])[0].get("code") or ""
    except Exception:
        return ""


init_db()
init_notes_db()
links.init_links_db()
se.ensure_schema()

U1, U2 = 301, 302
ACC1 = add_account(U1)
ACC2 = add_account(U2)

# ------------------------------------------------------------------ моки fs / DNS
UPLOADS: list[tuple[str, bytes, str]] = []


async def fake_upload(account, filename, data, ctype):
    UPLOADS.append((filename, data, ctype or ""))
    return f"https://fs9.itstep.org/api/v1/files/R{len(UPLOADS)}"


async def fake_public(url: str) -> None:
    host = links.check_url_syntax(url)
    if host in ("localhost", "127.0.0.1") or host.startswith("10."):
        raise links.UnsafeUrl("private_address")


links.upload_fs_file = fake_upload
links.assert_public_url = fake_public

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
FS0 = "https://fs9.itstep.org/api/v1/files/ORIG"

from app.main import app  # noqa: E402
from app.deps import get_current_user  # noqa: E402

_s = SessionLocal()
USER1 = _s.get(User, U1)
USER2 = _s.get(User, U2)
_s.close()
CUR = {"user": USER1}
app.dependency_overrides[get_current_user] = lambda: CUR["user"]

with TestClient(app) as c:
    print("1) посилання ДЗ + початковий стан")
    row = links.create_link(user_id=U1, account_id=ACC1, homework_id=100,
                            hw_title="Цикли", hw_subject="Python", kind="file",
                            target_url=FS0)
    SLUG = row.slug
    r = c.get("/api/links/by-homework/100?__account=1")
    lk = r.json()["data"]["link"] if r.status_code == 200 else None
    check("by-homework 200 і повертає посилання", lk is not None and lk["slug"] == SLUG)
    check("без редагувань історія порожня, current_label з URL",
          lk and lk["history"] == [] and lk["current_label"] == "ORIG")
    r = c.get("/api/links/by-homework/999?__account=1")
    check("ДЗ без посилання → link=null", r.status_code == 200
          and r.json()["data"]["link"] is None)
    r = c.get(f"/api/links/{SLUG}/history")
    check("history без редагувань → віртуальна v1 (current)",
          r.status_code == 200 and len(r.json()["data"]["items"]) == 1
          and r.json()["data"]["items"][0]["current"] is True)

    print("2) заміна кількома файлами → zip, M1 Файли, історія")
    links._store(f"{SLUG}:0", b"old", "image/png")
    links._store(f"{SLUG}:zip", b"oldzip", "application/zip")
    before_files = len(files_of(U1))
    r = c.post(f"/api/links/{SLUG}/replace",
               files=[("files", ("a.py", b"print(1)", "text/x-python")),
                      ("files", ("b.py", b"print(2)", "text/x-python")),
                      ("files", ("readme.txt", b"hi", "text/plain"))])
    d = r.json().get("data") or {}
    check("replace files 200", r.status_code == 200, r.text[:200])
    check("ціль — новий fs-файл, kind=file",
          d.get("kind") == "file" and d.get("target_url", "").endswith("/R1"))
    name, data, ctype = UPLOADS[-1]
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        inner = sorted(zf.namelist())
    check("залито один zip «Прізвище_Ім'я.zip»",
          name == "Іваненко_Петро.zip" and ctype == "application/zip")
    check("всередині перейменовані файли з лічильником",
          inner == ["Іваненко_Петро.txt", "Іваненко_Петро_1.py", "Іваненко_Петро_2.py"],
          str(inner))
    check("історія: v2 (file, current) + v1 (submit)",
          [(h["version"], h["source"], h["current"]) for h in d.get("history", [])]
          == [(2, "file", True), (1, "submit", False)])
    check("v1 зберігає початкову ціль", d["history"][1]["target_url"] == FS0)
    check("кеш медіа посилання скинуто",
          links._cached(f"{SLUG}:0") is None and links._cached(f"{SLUG}:zip") is None)
    fl = files_of(U1)
    check("новий fs-файл доданий у M1 Файли (zip з частинами)",
          len(fl) == before_files + 1 and fl[-1].url.endswith("/R1")
          and fl[-1].kind == "zip" and len(json.loads(fl[-1].parts_json)) == 3)
    check("той самий slug (вчитель бачить нове одразу)", d.get("slug") == SLUG
          and d.get("url", "").endswith(f"/api/v1/files/{SLUG}"))

    print("3) один png + галерея; перемикач галереї")
    r = c.post(f"/api/links/{SLUG}/replace", data={"gallery": "true"},
               files=[("files", ("photo.PNG", PNG, "image/png"))])
    d = r.json().get("data") or {}
    check("один файл не пакується, перейменовано",
          UPLOADS[-1][0] == "Іваненко_Петро.png")
    check("галерея увімкнена", d.get("gallery") is True and d.get("media")
          and d["media"][0]["ext"] == "png")
    r = c.patch(f"/api/links/{SLUG}/gallery", json={"enabled": False})
    check("галерея вимкнена", r.status_code == 200 and r.json()["data"]["gallery"] is False)
    r = c.patch(f"/api/links/{SLUG}/gallery", json={"enabled": True})
    check("галерея знову увімкнена з маніфесту версії (без завантаження)",
          r.status_code == 200 and r.json()["data"]["gallery"] is True)
    n_hist = len(r.json()["data"]["history"])
    check("перемикач не створює версій", n_hist == 3)
    r = c.post(f"/api/links/{SLUG}/replace", data={"gallery": "true"},
               files=[("files", ("doc.pdf", b"%PDF-1.4", "application/pdf"))])
    check("галерея для pdf неможлива → gallery_unsupported",
          r.status_code == 200 and r.json()["data"]["gallery_unsupported"] is True
          and r.json()["data"]["gallery"] is False)

    print("4) заміна URL")
    r = c.post(f"/api/links/{SLUG}/replace", data={"url": "https://github.com/x/y"})
    d = r.json().get("data") or {}
    check("url → kind=url, ціль оновлена", r.status_code == 200 and d.get("kind") == "url"
          and d.get("target_url") == "https://github.com/x/y")
    r = c.post(f"/api/links/{SLUG}/replace", data={"url": "http://127.0.0.1/admin"})
    check("приватна адреса → 422 link_invalid",
          r.status_code == 422 and err_code(r) == "link_invalid")
    r = c.post(f"/api/links/{SLUG}/replace", data={"url": "https://a.org"},
               files=[("files", ("a.txt", b"x", "text/plain"))])
    check("файли і url разом → 422", r.status_code == 422
          and err_code(r) == "link_replace_one_source")
    r = c.post(f"/api/links/{SLUG}/replace")
    check("нічого не передано → 422", r.status_code == 422)
    r = c.patch(f"/api/links/{SLUG}/gallery", json={"enabled": True})
    check("галерея для url → 422 link_gallery_unsupported",
          r.status_code == 422 and err_code(r) == "link_gallery_unsupported")

    print("5) історія + відновлення")
    r = c.get(f"/api/links/{SLUG}/history")
    items = r.json()["data"]["items"]
    check("5 версій, новіші першими, поточна — перша",
          [h["version"] for h in items] == [5, 4, 3, 2, 1] and items[0]["current"]
          and not any(h["current"] for h in items[1:]))
    v2_target = next(h for h in items if h["version"] == 2)["target_url"]
    r = c.post(f"/api/links/{SLUG}/restore/2")
    d = r.json().get("data") or {}
    check("restore v2 → ціль v2, kind=file",
          r.status_code == 200 and d.get("target_url") == v2_target and d.get("kind") == "file")
    check("restore записано новою версією 6 (restored_from=2)",
          d["history"][0]["version"] == 6 and d["history"][0]["source"] == "restore"
          and d["history"][0]["restored_from"] == 2)
    r = c.post(f"/api/links/{SLUG}/restore/6")
    check("restore поточної версії — без нової версії",
          r.status_code == 200 and r.json()["data"]["history"][0]["version"] == 6)
    r = c.post(f"/api/links/{SLUG}/restore/3")
    check("restore v3 відновлює галерею v3",
          r.status_code == 200 and r.json()["data"]["gallery"] is True)
    r = c.post(f"/api/links/{SLUG}/restore/99")
    check("неіснуюча версія → 404", r.status_code == 404
          and err_code(r) == "link_version_not_found")

    print("6) старі ендпоінти теж пишуть історію")
    r = c.patch(f"/api/links/{SLUG}", json={"target_url": "https://docs.example.com/d"})
    check("PATCH /{slug} 200 + нова версія url",
          r.status_code == 200 and r.json()["data"]["history"][0]["source"] == "url")
    r = c.post(f"/api/links/{SLUG}/file",
               files={"file": ("report.pdf", b"%PDF-1.4 x", "application/pdf")})
    check("POST /{slug}/file зберігає оригінальне ім'я",
          r.status_code == 200 and UPLOADS[-1][0] == "report.pdf"
          and r.json()["data"]["current_label"] == "report.pdf")

    print("7) власність")
    CUR["user"] = USER2
    for meth, path, kw in [
        ("post", f"/api/links/{SLUG}/replace", {"data": {"url": "https://a.org"}}),
        ("post", f"/api/links/{SLUG}/replace",
         {"files": [("files", ("a.txt", b"x", "text/plain"))]}),
        ("get", f"/api/links/{SLUG}/history", {}),
        ("get", f"/api/links/{SLUG}", {}),
        ("post", f"/api/links/{SLUG}/restore/1", {}),
        ("patch", f"/api/links/{SLUG}/gallery", {"json": {"enabled": False}}),
        ("patch", f"/api/links/{SLUG}", {"json": {"target_url": "https://a.org"}}),
    ]:
        n_up = len(UPLOADS)
        r = getattr(c, meth)(path, **kw)
        check(f"чужий {meth.upper()} {path.split(SLUG)[-1] or '/'} → 403",
              r.status_code == 403 and len(UPLOADS) == n_up, str(r.status_code))
    r = c.get("/api/links/by-homework/100?__account=1")
    check("by-homework чужого ДЗ → null", r.status_code == 200
          and r.json()["data"]["link"] is None)
    CUR["user"] = USER1

    print("8) ліміти")
    many = [("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(51)]
    r = c.post(f"/api/links/{SLUG}/replace", files=many)
    check("51 файл → 422 hw_too_many_files", r.status_code == 422
          and err_code(r) == "hw_too_many_files")
    big = b"\0" * (25 * 1024 * 1024 + 1)
    r = c.post(f"/api/links/{SLUG}/replace", files=[("files", ("big.bin", big, "x/y"))])
    check(">25 МБ → 422 hw_file_too_large", r.status_code == 422
          and err_code(r) == "hw_file_too_large")
    del big
    try:
        se.validate_files([("a", b"\0" * (20 * 1024 * 1024), "")] * 4)
        check("сума >60 МБ → hw_payload_too_large", False)
    except Exception as exc:
        check("сума >60 МБ → hw_payload_too_large",
              getattr(exc, "code", "") == "hw_payload_too_large")

    print("9) обрізання історії до 20")
    for i in range(25):
        _rl._buckets.clear()  # ліміт 30/10 хв тут не перевіряємо
        c.post(f"/api/links/{SLUG}/replace", data={"url": f"https://example.org/{i}"})
    items = c.get(f"/api/links/{SLUG}/history").json()["data"]["items"]
    check(f"в історії рівно {se.HISTORY_MAX} версій", len(items) == se.HISTORY_MAX)
    check("поточна — остання заміна", items[0]["target_url"] == "https://example.org/24")

    print("10) вилучене посилання")
    _rl._buckets.clear()
    c.delete(f"/api/links/{SLUG}")
    r = c.post(f"/api/links/{SLUG}/replace", data={"url": "https://a.org"})
    check("заміна вилученого → 409 link_inactive", r.status_code == 409
          and err_code(r) == "link_inactive")
    r = c.get("/api/links/by-homework/100?__account=1")
    check("by-homework ігнорує вилучене", r.json()["data"]["link"] is None)

    # ------------------------------------------------------------ itstep: заміна
    print("11) itstep «Замінити роботу»")
    S = {"status": 2, "stud_id": 77, "holiday": 0, "autotest": 0,
         "create_status": 201, "lag": 0}
    CALLS: list[str] = []
    CREATED: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and "/homework/" in path and path.rsplit("/", 1)[-1].isdigit():
            CALLS.append("card")
            st = S["status"]
            if S["lag"] > 0 and st == 3:
                S["lag"] -= 1
                st = 2
            return httpx.Response(200, json={"0": {
                "id": 500, "status": st, "is_academic_holiday": S["holiday"],
                "is_autotest": S["autotest"],
                "homework_stud": {"id": S["stud_id"]}}})
        if request.method == "DELETE" and "/homework/delete/" in path:
            CALLS.append("delete")
            S["status"] = 3
            return httpx.Response(200, json=True)
        if path.endswith("/user/file-token"):
            CALLS.append("file-token")
            return httpx.Response(200, json={
                "url": "https://fs9.itstep.org/upload", "token": "FJWT",
                "directories": {"homeworkDirId": "HWDIR"}})
        if request.url.host == "fs9.itstep.org" and path == "/upload":
            CALLS.append("upload")
            return httpx.Response(200, json=[
                {"link": "https://fs9.itstep.org/api/v1/files/NEW1",
                 "client_name": "Іваненко_Петро.png"}])
        if path.endswith("/homework/create"):
            CALLS.append("create")
            CREATED.append(json.loads(request.content or b"{}"))
            if S["create_status"] in (200, 201):
                S["status"] = 2
                return httpx.Response(201, json={"id": 901, "status": 2})
            return httpx.Response(S["create_status"], json=[{"message": "no"}])
        return httpx.Response(404, json={})

    ms.set_transport(sync=httpx.MockTransport(handler),
                     async_=httpx.MockTransport(handler))
    se.RESUBMIT_RETRY_DELAYS = (0.01, 0.01)

    def replace(**form_files):
        _rl._buckets.clear()  # ліміт 10/10 хв — окремо нижче
        files = form_files.pop("files", None)
        return c.post("/api/app/homework/500/replace?__account=1",
                      data=form_files, files=files)

    CALLS.clear()
    r = replace(comment="нова версія", files=[("files", ("p.png", PNG, "image/png"))])
    d = r.json().get("data") or {}
    check("щасливий шлях 200, replaced=true", r.status_code == 200 and d.get("replaced") is True,
          r.text[:300])
    check("порядок: картка → delete → картка → upload → create",
          CALLS.count("delete") == 1 and CALLS.count("create") == 1
          and CALLS.index("delete") < CALLS.index("create"), str(CALLS))
    check("нова здача: текст і fs-посилання",
          CREATED[-1]["answerText"] == "нова версія"
          and CREATED[-1]["filename"] == "https://fs9.itstep.org/api/v1/files/NEW1")
    check("previous_submission_id = 77", d.get("previous_submission_id") == 77)

    print("12) MyStat не прийняв нову здачу після видалення")
    CALLS.clear()
    S.update(status=2, create_status=422)
    r = replace(comment="текст")
    check("→ 409 hw_replace_resubmit_required", r.status_code == 409
          and err_code(r) == "hw_replace_resubmit_required", r.text[:300])
    check("видалення відбулось (робота знята з перевірки)", "delete" in CALLS)
    check("причина в повідомленні", "hw_submit_rejected"
          in (r.json()["error"][0].get("message") or ""))
    CALLS.clear()
    S.update(status=2, create_status=500)
    r = replace(comment="текст")
    check("5xx при create → 502 hw_replace_resubmit_required",
          r.status_code == 502 and err_code(r) == "hw_replace_resubmit_required")

    print("13) затримка статусу MyStat після видалення → повтор")
    CALLS.clear()
    S.update(status=2, create_status=201, lag=1)
    r = replace(comment="з повтором")
    check("повтор після hw_under_review → 200", r.status_code == 200, r.text[:300])
    check("картку перечитано ще раз", CALLS.count("card") >= 3, str(CALLS))

    print("14) заборони і валідація ДО видалення")
    for st, code in ((1, "hw_replace_checked"), (3, "hw_replace_not_submitted")):
        CALLS.clear()
        S.update(status=st)
        r = replace(comment="x")
        check(f"status {st} → 409 {code}, без delete",
              r.status_code == 409 and err_code(r) == code and "delete" not in CALLS)
    CALLS.clear()
    S.update(status=2, holiday=1)
    r = replace(comment="x")
    check("академвідпустка → 409, без delete", r.status_code == 409
          and err_code(r) == "hw_academic_holiday" and "delete" not in CALLS)
    S.update(holiday=0, autotest=2)
    CALLS.clear()
    r = replace(comment="x", files=[("files", ("a.txt", b"x", "text/plain"))])
    check("есе з файлом → 422, без delete", r.status_code == 422
          and err_code(r) == "hw_essay_text_only" and "delete" not in CALLS)
    S.update(autotest=0)
    CALLS.clear()
    r = replace(comment="   ")
    check("порожній вміст → 422 без жодного запиту в MyStat",
          r.status_code == 422 and err_code(r) == "hw_file_required" and CALLS == [])
    r = replace(link="ftp://x")
    check("невалідне посилання → 422 без запитів", r.status_code == 422
          and err_code(r) == "hw_link_invalid" and CALLS == [])
    many = [("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(51)]
    r = replace(files=many)
    check("51 файл → 422 без запитів", r.status_code == 422 and CALLS == [])
    r = replace(zip_mode="off", files=[("files", ("a.txt", b"x", "text/plain")),
                                       ("files", ("b.txt", b"y", "text/plain"))])
    check("zip_mode=off з кількома файлами → 422 без запитів",
          r.status_code == 422 and err_code(r) == "hw_zip_required" and CALLS == [])
    # архів, що після пакування > 25 МБ (нестискувані дані) → відмова до delete
    rnd = os.urandom(14 * 1024 * 1024)
    rnd2 = os.urandom(14 * 1024 * 1024)
    r = replace(files=[("files", ("a.bin", rnd, "x/y")), ("files", ("b.bin", rnd2, "x/y"))])
    check("архів >25 МБ → 422 до видалення", r.status_code == 422
          and err_code(r) == "hw_file_too_large" and CALLS == [])
    # ОДИН нестискуваний не-зображення ~25 МБ: submit_homework його зіпує,
    # zip-оверхед виводить за ліміт → має впасти ДО DELETE (і з zip_mode=off)
    _rl._buckets.clear()
    one = os.urandom(25 * 1024 * 1024 - 500)
    for zm in ("auto", "off"):
        r = replace(zip_mode=zm, files=[("files", ("a.pdf", one, "application/pdf"))])
        check(f"один pdf ~25 МБ (zip_mode={zm}) → 422 до видалення",
              r.status_code == 422 and err_code(r) == "hw_file_too_large"
              and CALLS == [], r.text[:200])

    print("15) rate limit «Замінити роботу»")
    _rl._buckets.clear()
    S.update(status=3)
    codes = [c.post("/api/app/homework/500/replace?__account=1",
                    data={"comment": "x"}).status_code for _ in range(11)]
    check("11-й запит за 10 хв → 429", codes[-1] == 429 and 429 not in codes[:10],
          str(codes))

app.dependency_overrides.clear()

print()
print(f"passed: {PASSED}, failed: {len(FAILS)}")
if FAILS:
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("ALL OK")

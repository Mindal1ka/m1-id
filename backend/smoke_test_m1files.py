"""Smoke-test мосту «M1 Provider → M1 Файли» (app/services/m1_files_bridge.py):
одноразова міграція наявних M1-посилань, маркер (повторний запуск — no-op),
без дублікатів за (user_id, url), ізоляція користувачів, ліміт файлів,
автододавання при здачі ДЗ через M1 Provider і при заміні цілі посилання
файлом, fail-soft при збої notes.db. mapi та fs itstep підмінені — тест
офлайновий.

Запуск:  python smoke_test_m1files.py   (з папки backend, venv активний)
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import zipfile
from datetime import datetime

_tmp = tempfile.mkdtemp(prefix="m1id_m1files_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "m1files-secret-key-0123456789abcdef-0123"
os.environ["M1ID_TOKEN_ENC_KEY"] = "m1files-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"

import httpx  # noqa: E402

from app.core.security import encrypt_secret  # noqa: E402
from app.db import notes_db  # noqa: E402
from app.db.base import SessionLocal, init_db  # noqa: E402
from app.db.models import MystatAccount, User  # noqa: E402
from app.db.notes_db import NoteFile, NoteMeta, init_notes_db  # noqa: E402
from app.services import app_data, links  # noqa: E402
from app.services import m1_files_bridge as bridge  # noqa: E402
from app.services import mystat_client as ms  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool) -> None:
    print(("  ok   " if cond else "  FAIL ") + name)
    if not cond:
        FAILS.append(name)


def files_of(uid: int) -> list[NoteFile]:
    db = notes_db.new_notes_session()
    try:
        return (db.query(NoteFile).filter(NoteFile.user_id == uid)
                .order_by(NoteFile.id).all())
    finally:
        db.close()


def add_link(**kw) -> links.M1Link:
    return links.create_link(**kw)


def add_user(uid: int) -> None:
    db = SessionLocal()
    db.add(User(id=uid, username=f"u{uid}", username_lower=f"u{uid}",
                email=f"u{uid}@example.com", password_hash="x"))
    db.commit()
    db.close()


def add_account(uid: int, seq: int = 1) -> int:
    add_user(uid)
    db = SessionLocal()
    acc = MystatAccount(user_id=uid, user_seq=seq, label=f"acc{seq}",
                        branch_alias="pl", id_user_storage="1",
                        access_token_enc=encrypt_secret("MTOKEN"), language="uk",
                        fio="Іваненко Петро")
    db.add(acc)
    db.commit()
    aid = acc.id
    db.close()
    return aid


init_db()
init_notes_db()
links.init_links_db()
# якщо lifespan уже колись відпрацював на цій БД — маркер прибираємо
_d = notes_db.new_notes_session()
_d.query(NoteMeta).delete()
_d.commit()
_d.close()

U1, U2 = 101, 202
ACC1 = add_account(U1, 1)
ACC2 = add_account(U2, 1)

print("1) міграція наявних M1-посилань")
FS = "https://fs1.itstep.org/api/v1/files/"
_old = add_link(user_id=U1, account_id=ACC1, homework_id=1, hw_title="Цикли",
                hw_subject="Python", kind="file", target_url=FS + "A1")
OLD_DT = datetime(2023, 9, 1, 10, 0, 0)
_l = links.new_session()
_l.get(links.M1Link, _old.slug).created_at = OLD_DT
_l.commit()
_l.close()
# той самий fs-файл у двох посиланнях (перездача) → один запис
add_link(user_id=U1, account_id=ACC1, homework_id=1, hw_title="Цикли",
         hw_subject="Python", kind="file", target_url=FS + "A1")
add_link(user_id=U1, account_id=ACC1, homework_id=2, hw_title="Фото",
         hw_subject="Дизайн", kind="file", target_url=FS + "A2",
         media=[{"name": "Іваненко_Петро.png", "ext": "png", "zip": "arc.zip"},
                {"name": "Іваненко_Петро_2.png", "ext": "png", "zip": "arc.zip"}])
_inactive = add_link(user_id=U1, account_id=ACC1, homework_id=3, kind="file",
                     hw_title="Старе", target_url=FS + "A3")
_l = links.new_session()
_l.get(links.M1Link, _inactive.slug).active = False
_l.commit()
_l.close()
# не fs і не файл → не мігруються
add_link(user_id=U1, account_id=ACC1, homework_id=4, kind="url",
         target_url="https://github.com/x/y")
add_link(user_id=U1, account_id=ACC1, homework_id=5, kind="file",
         target_url="https://evil.example.com/file")
add_link(user_id=U2, account_id=ACC2, homework_id=6, hw_title="Масиви",
         hw_subject="C++", kind="file", target_url=FS + "B1")

created = bridge.migrate_links_sync()
check("створено 3 записи (2 для U1, 1 для U2)", len(created) == 3)
f1 = files_of(U1)
f2 = files_of(U2)
check("U1 має 2 файли", len(f1) == 2)
check("U2 має 1 файл", len(f2) == 1)
urls1 = {f.url for f in f1}
check("лише активні fs-посилання U1 (A1, A2; неактивне A3 — ні)",
      urls1 == {FS + "A1", FS + "A2"})
a1 = next(f for f in f1 if f.url == FS + "A1")
check("ім'я-заглушка «предмет — тема»", a1.name == "Python — Цикли")
check("опис українською з коротким посиланням",
      a1.description.startswith("Здача ДЗ через M1 Provider: Python — Цикли")
      and "/api/v1/files/" in a1.description)
check("токен 16 [A-Za-z0-9]", len(a1.token) == 16 and a1.token.isalnum())
check("account_id збережено", a1.account_id == ACC1)
_ca = a1.created_at.replace(tzinfo=None) if a1.created_at else None
check("created_at = дата створення M1-посилання (а не момент міграції)",
      _ca == OLD_DT)
a2 = next(f for f in f1 if f.url == FS + "A2")
check("zip з маніфесту: kind=zip, ім'я архіву, частини",
      a2.kind == "zip" and a2.name == "arc.zip"
      and json.loads(a2.parts_json) == ["Іваненко_Петро.png", "Іваненко_Петро_2.png"])
check("ізоляція: у U2 лише B1", [f.url for f in f2] == [FS + "B1"])
_m = notes_db.new_notes_session()
check("маркер записано", _m.get(NoteMeta, bridge.MIGRATION_KEY) is not None)
_m.close()

print("2) повторний запуск — no-op")
add_link(user_id=U1, account_id=ACC1, homework_id=7, kind="file",
         target_url=FS + "A9")
check("друга міграція нічого не створює", bridge.migrate_links_sync() == [])
check("у U1 як і було 2 файли", len(files_of(U1)) == 2)

print("3) фонове доповнення метаданих з fs")
INFO_CALLS: list[str] = []


async def fake_info(account, link):
    INFO_CALLS.append(link)
    if link.endswith("A1"):
        return {"client_name": "Іваненко_Петро.py", "ext": "py",
                "type": "text/x-python", "size": 1234}
    return None


links.fs_file_info = fake_info
n = asyncio.run(bridge.enrich_rows(created))
a1 = next(f for f in files_of(U1) if f.url == FS + "A1")
check("enrich опитав fs для кожного запису", len(INFO_CALLS) == 3)
check("enrich оновив A1: ім'я/розмір/тип",
      a1.name == "Іваненко_Петро.py" and a1.orig_name == "Іваненко_Петро.py"
      and a1.size == 1234 and a1.content_type == "text/x-python")
check("enrich: кількість оновлених = 1", n == 1)
# account_id чужого акаунта (напр. перевикористаний id) → fs не опитуємо
_foreign = bridge.add_note_file(user_id=U1, url=FS + "F1", account_id=ACC2)
_calls_before = len(INFO_CALLS)
asyncio.run(bridge.enrich_rows([_foreign.id]))
check("enrich не бере токен акаунта іншого користувача",
      len(INFO_CALLS) == _calls_before)
_d = notes_db.new_notes_session()
_d.query(NoteFile).filter(NoteFile.id == _foreign.id).delete()
_d.commit()
_d.close()


async def _run_startup():
    await bridge.startup_migrate()
    await asyncio.sleep(0)


asyncio.run(_run_startup())
check("startup_migrate після маркера — без нових записів", len(files_of(U1)) == 2)

print("4) add_note_file / add_from_link: ідемпотентність, ліміт")
r1 = bridge.add_note_file(user_id=U1, url=FS + "N1", name="n1")
r2 = bridge.add_note_file(user_id=U1, url=FS + "N1", name="інша назва")
check("той самий url → той самий запис", r1 is not None and r2 is not None
      and r1.id == r2.id and r2.name == "n1")
r3 = bridge.add_note_file(user_id=U2, url=FS + "N1", name="n1")
check("той самий url іншого юзера → окремий запис", r3 is not None and r3.id != r1.id)
_orig_max = bridge._max_user_files
bridge._max_user_files = lambda: len(files_of(U2))
check("ліміт файлів → тихо None",
      bridge.add_note_file(user_id=U2, url=FS + "N2") is None)
bridge._max_user_files = _orig_max
check("url-посилання (kind=url) не додається",
      bridge.add_from_link(links.create_link(user_id=U1, kind="url",
                                             target_url="https://x.org/y")) is None)

print("5) fail-soft при збої notes.db")
_orig_sess = bridge.new_notes_session


def _boom():
    raise RuntimeError("notes.db недоступна")


bridge.new_notes_session = _boom
check("add_note_file не кидає", bridge.add_note_file(user_id=U1, url=FS + "X") is None)
_lnk = links.create_link(user_id=U1, account_id=ACC1, kind="file", target_url=FS + "X")
check("add_from_link не кидає", bridge.add_from_link(_lnk) is None)
check("migrate_links_sync не кидає", bridge.migrate_links_sync() == [])
try:
    asyncio.run(bridge.startup_migrate())
    check("startup_migrate не кидає", True)
except Exception:
    check("startup_migrate не кидає", False)
bridge.new_notes_session = _orig_sess

print("6) здача ДЗ через M1 Provider → M1 Файли")
UPLOAD_NAMES: list[str] = []


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/user/file-token"):
        return httpx.Response(200, json={
            "url": "https://fs9.itstep.org/upload", "token": "FJWT",
            "directories": {"homeworkDirId": "HWDIR"}})
    if request.url.host == "fs9.itstep.org" and path == "/upload":
        n = len(UPLOAD_NAMES) + 1
        UPLOAD_NAMES.append(f"S{n}")
        body = request.content
        cname = "Іваненко_Петро.zip" if b".zip" in body else "photo.png"
        return httpx.Response(200, json=[
            {"link": f"https://fs9.itstep.org/api/v1/files/S{n}",
             "client_name": cname}])
    if path.endswith("/homework/create"):
        return httpx.Response(201, json={"id": 555, "status": 2})
    return httpx.Response(404, json={})


ms.set_transport(sync=httpx.MockTransport(handler),
                 async_=httpx.MockTransport(handler))


async def fake_card(db, account, homework_id):
    return {"status": 3}


app_data.homework_card = fake_card


def submit(provider: str, files: list[tuple[str, bytes, str]]) -> dict:
    db = SessionLocal()
    try:
        acc = db.get(MystatAccount, ACC2)
        return asyncio.run(app_data.submit_homework(
            db, acc, 9001, "", files, provider=provider))
    finally:
        db.close()


before = len(files_of(U2))
out = submit("m1", [("a.py", b"print(1)", "text/x-python"),
                    ("b.txt", b"hello", "text/plain")])
check("здача m1 прийнята і має коротке посилання",
      out.get("submission_id") == 555 and out.get("m1_link") is not None)
fl = files_of(U2)
check("у M1 Файли додано рівно один запис", len(fl) == before + 1)
new = fl[-1]
check("у записі пряме fs-посилання, а не коротке",
      new.url == "https://fs9.itstep.org/api/v1/files/S1")
check("ім'я архіву й kind=zip", new.name == "Іваненко_Петро.zip" and new.kind == "zip")
check("частини — імена всередині zip",
      sorted(json.loads(new.parts_json)) == ["Іваненко_Петро.py", "Іваненко_Петро.txt"])
check("розмір = розмір архіву", new.size > 0)
check("опис — M1 Provider", new.description.startswith("Здача ДЗ через M1 Provider"))

before = len(files_of(U2))
submit("itstep", [("p.png", b"\x89PNG\r\n\x1a\nxxxx", "image/png")])
check("здача через itstep нічого не додає", len(files_of(U2)) == before)

before = len(files_of(U2))
submit("m1", [("p.png", b"\x89PNG\r\n\x1a\nxxxx", "image/png")])
fl = files_of(U2)
check("один png через m1 → kind=file", len(fl) == before + 1 and fl[-1].kind == "file"
      and fl[-1].content_type == "image/png")

print("7) заміна цілі посилання файлом (POST /api/links/{slug}/file)")
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.deps import get_current_user  # noqa: E402


async def fake_upload(account, filename, data, ctype):
    return "https://fs9.itstep.org/api/v1/files/LNK1"


links.upload_fs_file = fake_upload
# посилання створене іншим акаунтом U2; заливає активний (перший) — ACC2
_db = SessionLocal()
_acc_b = MystatAccount(user_id=U2, user_seq=2, label="acc2", branch_alias="pl",
                       id_user_storage="2", access_token_enc=encrypt_secret("T2"),
                       language="uk", fio="Іваненко Петро")
_db.add(_acc_b)
_db.commit()
ACC2B = _acc_b.id
_db.close()
_ldb_link = links.create_link(user_id=U2, account_id=ACC2B, kind="url",
                              target_url="https://github.com/a/b")
_s = SessionLocal()
_fake_user = _s.get(User, U2)
_s.close()
app.dependency_overrides[get_current_user] = lambda: _fake_user
with TestClient(app) as c:
    before = len(files_of(U2))
    r = c.post(f"/api/links/{_ldb_link.slug}/file",
               files={"file": ("report.pdf", b"%PDF-1.4 x", "application/pdf")})
    check("upload_link_file 200", r.status_code == 200)
    fl = files_of(U2)
    check("новий fs-файл посилання доданий у M1 Файли",
          len(fl) == before + 1 and fl[-1].url.endswith("/LNK1")
          and fl[-1].name == "report.pdf" and fl[-1].kind == "file")
    check("account_id = акаунт, що реально залив fs-файл",
          fl[-1].account_id == ACC2 and ACC2B != ACC2)
app.dependency_overrides.clear()

print()
if FAILS:
    print(f"FAILED: {len(FAILS)}")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("ALL OK")

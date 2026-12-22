"""Smoke-test аплоаду з коду: квитки /api/uploads, тимчасові файли (staging),
ліміти, прострочення, ізоляція користувачів, resolve_files (text / base64 /
upload_id / url) і MCP end-to-end (m1_upload_url → аплоад → m1_file_upload).
fs itstep підмінений — тест офлайновий.

Запуск:  python smoke_test_uploads.py   (з папки backend, venv активний)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

_tmp = tempfile.mkdtemp(prefix="m1id_uploads_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "uploads-secret-key-0123456789abcdef-01234"
os.environ["M1ID_TOKEN_ENC_KEY"] = "uploads-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"
os.environ.setdefault("M1ID_MYSTAT_API_BASE", "http://127.0.0.1:9")  # без мережі

from fastapi.testclient import TestClient  # noqa: E402

from app.db.base import SessionLocal  # noqa: E402
from app.db.models import MystatAccount, UploadTicket, utcnow  # noqa: E402
from app.main import app  # noqa: E402
from app.mcp.internal import ToolContext  # noqa: E402
from app.mcp.registry import TOOLS, ToolError  # noqa: E402
from app.routers import uploads as up  # noqa: E402
from app.services import links  # noqa: E402

# Роутер підключає main.py; до того — підключаємо самі (тест працює в обох станах)
if not any(getattr(r, "path", "") == "/api/uploads/tickets" for r in app.routes):
    app.include_router(up.router)

FAILS: list[str] = []
COUNT = {"ok": 0}


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({extra})" if extra and not cond else ""))
    if cond:
        COUNT["ok"] += 1
    else:
        FAILS.append(name)


# ---- підміна fs itstep
FS: list[dict] = []


async def fake_upload(account, filename, data, content_type):
    FS.append({"name": filename, "data": data, "ct": content_type})
    return f"https://fs1.itstep.org/api/v1/files/KEY{len(FS):03d}"


links.upload_fs_file = fake_upload


def register(c: TestClient, tag: str):
    u = uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={
        "username": f"{tag}_{u}", "password": "SuperSecret1!",
        "email": f"{u}@example.com"})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    return {"Authorization": f"Bearer {d['access_token']}"}, d["user"]["id"]


def add_account(uid: int, seq: int) -> None:
    db = SessionLocal()
    db.add(MystatAccount(user_id=uid, user_seq=seq, label=f"acc{seq}",
                         branch_alias="pl", id_user_storage="1",
                         access_token_enc="x", language="uk"))
    db.commit()
    db.close()


def ticket(c, headers) -> tuple[str, dict]:
    r = c.post("/api/uploads/tickets", headers=headers, json={"note": "test"})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    return urlsplit(d["upload_url"]).path, d


def staged_files(uid: int) -> list[str]:
    d = up.staging_root() / str(uid)
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


_id = 0


def rpc(c, path, method, params=None):
    global _id
    _id += 1
    return c.post(path, json={"jsonrpc": "2.0", "id": _id, "method": method,
                              "params": params or {}},
                  headers={"Accept": "application/json, text/event-stream",
                           "MCP-Protocol-Version": "2025-06-18"})


def call(c, path, name, args=None):
    r = rpc(c, path, "tools/call", {"name": name, "arguments": args or {}})
    return r.json().get("result") if r.status_code == 200 else None


async def raw_asgi(path: str, query: bytes, body: bytes,
                   headers: list[tuple[bytes, bytes]] | None = None) -> tuple[int, dict]:
    """Прямий ASGI-виклик із СИРИМИ байтами в query string/заголовках
    (httpx/TestClient самі percent-encode URL, а curl — ні)."""
    import json as _j
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": query,
        "headers": [(b"host", b"testserver"),
                    (b"content-length", str(len(body)).encode())] + list(headers or []),
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    sent = {"done": False}
    out = {"status": 0, "body": b""}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    await app(scope, receive, send)
    return out["status"], _j.loads(out["body"] or b"{}")


PDF = b"%PDF-1.4\n" + bytes(range(256)) * 40  # бінарні байти, включно з \x00


with TestClient(app) as c:
    A, ua = register(c, "ua")
    B, ub = register(c, "ub")
    add_account(ua, 1)

    # ---- квиток
    check("без авторизації квиток не видається",
          c.post("/api/uploads/tickets").status_code == 401)
    tpath, tk = ticket(c, A)
    secret = tpath.rsplit("/", 1)[-1]
    check("upload_url абсолютний, на публічному домені",
          tk["upload_url"].startswith(links.public_base_url() + "/api/uploads/t/m1up_"))
    check("секрет >= 32 символів", len(secret) - len("m1up_") >= 32)
    check("ліміти у відповіді", tk["max_file_bytes"] == 25 * 1024 * 1024
          and tk["max_total_bytes"] == 60 * 1024 * 1024 and tk["max_files"] == 20)
    check("приклади curl і python", "curl" in tk["examples"]["curl_multipart"]
          and tk["upload_url"] in tk["examples"]["python_requests"])
    check("термін ~30 хв", 1700 < tk["expires_in"] <= 1800)
    db = SessionLocal()
    rows = db.query(UploadTicket).filter(UploadTicket.user_id == ua).all()
    check("у БД лише sha256 секрету",
          len(rows) == 1 and rows[0].token_hash == hashlib.sha256(secret.encode()).hexdigest()
          and all(secret not in str(v) for v in vars(rows[0]).values()))
    db.close()

    # ---- raw-аплоад
    r = c.post(tpath, params={"name": "../../Звіт.pdf"}, content=PDF,
               headers={"Content-Type": "text/html"})
    check("raw-аплоад → 200", r.status_code == 200, r.text[:200])
    it = r.json()["data"]["items"][0]
    up_pdf = it["upload_id"]
    check("raw: upload_id, розмір, sha256",
          up_pdf.startswith("up_") and it["size"] == len(PDF)
          and it["sha256"] == hashlib.sha256(PDF).hexdigest())
    check("raw: ім'я санітовано, MIME з імені (не з Content-Type)",
          it["name"] == "Звіт.pdf" and it["mime"] == "application/pdf")
    check("на диску .bin == вихідні байти",
          (up.staging_root() / str(ua) / f"{up_pdf}.bin").read_bytes() == PDF)

    # ---- multipart: кілька файлів + звичайне поле
    r = c.post(tpath, files=[("a", ("photo.jpg", b"\xff\xd8\xff" + b"x" * 500, "text/plain")),
                             ("whatever", ("code.py", b"print('hi')\n", "application/zip"))],
               data={"comment": "ignored"})
    check("multipart → 200", r.status_code == 200, r.text[:200])
    items = r.json()["data"]["items"]
    check("multipart: 2 файли, будь-які імена полів",
          [x["name"] for x in items] == ["photo.jpg", "code.py"]
          and items[0]["mime"] == "image/jpeg")
    check("лічильники квитка", r.json()["data"]["ticket"]["files_count"] == 3)
    up_py = items[1]["upload_id"]

    # ---- порожнє тіло / битий multipart
    check("порожнє тіло → 422", c.post(tpath, params={"name": "e.txt"}, content=b"").status_code == 422)
    check("битий multipart → 422", c.post(tpath, content=b"garbage",
          headers={"Content-Type": "multipart/form-data; boundary=zzz"}).status_code == 422)

    # ---- ліміти (зменшені для швидкості)
    orig = (up.MAX_FILE_BYTES, up.MAX_TICKET_BYTES, up.MAX_TICKET_FILES)
    up.MAX_FILE_BYTES, up.MAX_TICKET_BYTES, up.MAX_TICKET_FILES = 100, 250, 3
    lpath, _ = ticket(c, A)
    before = staged_files(ua)
    r = c.post(lpath, params={"name": "big.bin"}, content=b"x" * 101)
    check("файл > ліміту → 413 file_too_large",
          r.status_code == 413 and "file_too_large" in r.text)
    r = c.post(lpath, files=[("f", ("ok.bin", b"y" * 50, "x/y")),
                             ("f", ("big.bin", b"x" * 101, "x/y"))])
    check("multipart з завеликим файлом → 413, нічого не збережено",
          r.status_code == 413 and staged_files(ua) == before)
    check("100 + 100 у межах квитка", c.post(lpath, params={"name": "1.bin"}, content=b"1" * 100)
          .status_code == 200 and c.post(lpath, params={"name": "2.bin"}, content=b"2" * 100)
          .status_code == 200)
    r = c.post(lpath, params={"name": "3.bin"}, content=b"3" * 60)
    check("сума за квиток > ліміту → 413", r.status_code == 413 and "60mb" in r.text)
    r = c.post(lpath, params={"name": "4.bin"}, content=b"4" * 10)
    check("третій файл ще влазить", r.status_code == 200)
    r = c.post(lpath, params={"name": "5.bin"}, content=b"5")
    check("кількість файлів > ліміту → 413", r.status_code == 413 and "too_many_files" in r.text)
    cpath, _ = ticket(c, A)
    r = c.post(cpath, files=[("f", (f"{i}.txt", b"z", "text/plain")) for i in range(4)])
    check("multipart: 4 файли при ліміті 3 → 413", r.status_code == 413)
    check("після відмов не лишилось .part", not any(n.endswith(".part") for n in staged_files(ua)))
    up.MAX_FILE_BYTES, up.MAX_TICKET_BYTES, up.MAX_TICKET_FILES = orig

    # ---- квота користувача
    orig_q = up.MAX_USER_STAGED_BYTES
    up.MAX_USER_STAGED_BYTES = len(PDF) + 1000
    qpath, _ = ticket(c, A)
    r = c.post(qpath, params={"name": "q.bin"}, content=b"q" * 2000)
    check("квота тимчасових файлів → 413 quota_exceeded",
          r.status_code == 413 and "quota_exceeded" in r.text)
    up.MAX_USER_STAGED_BYTES = orig_q

    # ---- невідомий / битий / прострочений квиток — однакова 404
    bad1 = c.post("/api/uploads/t/m1up_" + "A" * 43, content=b"x")
    bad2 = c.post("/api/uploads/t/nope", content=b"x")
    db = SessionLocal()
    t = db.query(UploadTicket).filter(UploadTicket.token_hash ==
                                      hashlib.sha256(secret.encode()).hexdigest()).first()
    t.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    db.close()
    bad3 = c.post(tpath, params={"name": "late.txt"}, content=b"x")
    check("невідомий, битий і прострочений квиток → 404",
          bad1.status_code == bad2.status_code == bad3.status_code == 404)
    check("однакове тіло відповіді (без оракула)", bad1.json() == bad2.json() == bad3.json())

    # ---- список / видалення / ізоляція
    lst = c.get("/api/uploads", headers=A).json()["data"]
    ids = {x["upload_id"] for x in lst["items"]}
    check("GET /api/uploads — мої файли", up_pdf in ids and up_py in ids)
    check("у B список порожній", c.get("/api/uploads", headers=B).json()["data"]["items"] == [])
    check("B не видалить чужий upload_id", c.delete(f"/api/uploads/{up_py}", headers=B).status_code == 404)
    check("сміттєвий upload_id → 404", c.delete("/api/uploads/..%2f..", headers=A).status_code == 404)

    # ---- resolve_files
    from app.mcp.uploads import resolve_files

    async def _resolve(uid, items, **kw):
        async with ToolContext(app, uid, 1, "write") as ctx:
            return await resolve_files(ctx, items, **kw)

    async def _err(uid, items, **kw):
        try:
            await _resolve(uid, items, **kw)
        except ToolError as exc:
            return str(exc)
        return ""

    out = asyncio.run(_resolve(ua, [
        {"name": "a.md", "text": "Привіт"},
        {"name": "b.bin", "content_base64": base64.b64encode(b"\x00\x01\x02").decode()},
        {"upload_id": up_pdf},
        {"upload_id": up_py, "name": "renamed.py"},
    ]))
    check("text → UTF-8 байти", out[0][1][0] == "a.md" and out[0][1][1] == "Привіт".encode())
    check("content_base64 → байти", out[1][1][1] == b"\x00\x01\x02")
    check("upload_id → точні байти й ім'я", out[2][1] == ("Звіт.pdf", PDF, "application/pdf"))
    check("upload_id + name перейменовує", out[3][1][0] == "renamed.py")
    check("чужий upload_id → ToolError", "not found" in asyncio.run(_err(ub, [{"upload_id": up_pdf}])))
    check("url на приватну адресу → ToolError",
          "not allowed" in asyncio.run(_err(ua, [{"url": "http://127.0.0.1/secret.txt"}])))
    check("url з нестандартним портом → ToolError",
          "not allowed" in asyncio.run(_err(ua, [{"url": "http://example.com:8080/x"}])))
    check("два джерела одразу → ToolError",
          "only ONE" in asyncio.run(_err(ua, [{"name": "x", "text": "a", "upload_id": up_pdf}])))
    check("без джерела → ToolError з підказкою",
          "m1_upload_url" in asyncio.run(_err(ua, [{"name": "x"}])))
    check("битий base64 → ToolError",
          "base64" in asyncio.run(_err(ua, [{"name": "x", "content_base64": "@@@"}])))
    check("max_total → ToolError",
          "too large" in asyncio.run(_err(ua, [{"upload_id": up_pdf}], max_total=100)))

    async def _fake_fetch(url, max_bytes=0):
        return b"remote-bytes", "text/plain"
    real_fetch = links.fetch_bytes
    links.fetch_bytes = _fake_fetch
    out = asyncio.run(_resolve(ua, [{"url": "https://example.com/dir/notes%20v2.txt"}]))
    links.fetch_bytes = real_fetch
    check("url → байти, ім'я з шляху", out[0][1][:2] == ("notes v2.txt", b"remote-bytes"))

    # ---- MCP end-to-end
    r = c.post("/api/mcp/enable", headers=A)
    mpath = r.json()["data"]["path"]
    c.put("/api/mcp/settings", headers=A, json={"access": "write", "groups": ["files", "study"]})
    check("інструменти зареєстровані",
          "m1_upload_url" in TOOLS and "m1_uploads_list" in TOOLS)
    res = call(c, mpath, "m1_upload_url", {"note": "лабораторна"})
    check("m1_upload_url працює", res and not res["isError"], str(res)[:300])
    import json as _json
    sc = res.get("structuredContent") or _json.loads(res["content"][0]["text"])
    mt_path = urlsplit(sc["upload_url"]).path
    r = c.post(mt_path, files=[("file", ("lab.pdf", PDF, "application/pdf"))])
    check("аплоад з «коду агента» за квитком MCP", r.status_code == 200)
    up_lab = r.json()["data"]["items"][0]["upload_id"]
    res = call(c, mpath, "m1_uploads_list")
    check("m1_uploads_list бачить файл", res and not res["isError"]
          and up_lab in res["content"][0]["text"])
    res = call(c, mpath, "m1_file_upload", {"files": [{"upload_id": up_lab}],
                                            "description": "з MCP"})
    check("m1_file_upload з upload_id", res and not res["isError"], str(res)[:300])
    check("fs отримав байти без змін", FS and FS[-1]["data"] == PDF and FS[-1]["name"] == "lab.pdf")
    res = call(c, mpath, "m1_file_upload", {"files": [{"name": "x.txt", "text": "текст"}]})
    check("m1_file_upload з text", res and not res["isError"] and FS[-1]["data"] == "текст".encode())
    res = call(c, mpath, "m1_file_upload", {"files": [{"name": "x.txt"}]})
    check("m1_file_upload без джерела → isError", res and res["isError"])
    files_list = c.get("/api/files", headers=A).json()["data"]["items"]
    check("файл з'явився в M1 Файлах", any(f["description"] == "з MCP" for f in files_list))

    # MCP ключ B не може використати upload_id A
    pb = c.post("/api/mcp/enable", headers=B).json()["data"]["path"]
    c.put("/api/mcp/settings", headers=B, json={"access": "write", "groups": ["files"]})
    res = call(c, pb, "m1_file_upload", {"files": [{"upload_id": up_lab}]})
    check("чужий upload_id через MCP → isError", res and res["isError"]
          and "not found" in res["content"][0]["text"])

    # in-process MCP не ходить на /api/uploads/t/
    async def _deny():
        async with ToolContext(app, ua, 1, "write") as ctx:
            try:
                await ctx.post(mt_path, None)
            except ToolError:
                return True
        return False
    check("denylist: /api/uploads/t/ недоступний in-process", asyncio.run(_deny()))

    # ---- імена файлів: сирий UTF-8, X-File-Name, filename*, крапки
    cpath, _ = ticket(c, A)
    st, js = asyncio.run(raw_asgi(cpath, "name=Звіт 1.pdf".encode("utf-8"), b"abc"))
    check("raw: сирий UTF-8 у ?name= не стає кракозябрами",
          st == 200 and js["data"]["items"][0]["name"] == "Звіт 1.pdf", str(js)[:200])
    st, js = asyncio.run(raw_asgi(cpath, b"", b"abc",
                                  [(b"x-file-name", "Лаба №2.docx".encode("utf-8"))]))
    check("raw: сирий UTF-8 у X-File-Name",
          st == 200 and js["data"]["items"][0]["name"] == "Лаба №2.docx", str(js)[:200])
    r = c.post(cpath, content=b"abc",
               headers={"X-File-Name": "%D0%97%D0%B2%D1%96%D1%82.txt"})
    check("raw: percent-encoded X-File-Name",
          r.status_code == 200 and r.json()["data"]["items"][0]["name"] == "Звіт.txt", r.text[:200])
    r = c.post(cpath, params={"name": "café 100%.txt"}, content=b"abc")
    check("raw: percent-encoded ?name= (latin-1 символи і %) без змін",
          r.status_code == 200 and r.json()["data"]["items"][0]["name"] == "café 100%.txt",
          r.text[:200])
    bnd = "XbndX"
    mp_body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"; "
               f"filename*=UTF-8''%D0%97%D0%B2.pdf\r\nContent-Type: application/pdf\r\n\r\n"
               ).encode() + b"PDFDATA" + f"\r\n--{bnd}--\r\n".encode()
    r = c.post(cpath, content=mp_body,
               headers={"Content-Type": f"multipart/form-data; boundary={bnd}"})
    check("multipart: частина лише з filename* приймається",
          r.status_code == 200 and r.json()["data"]["items"][0]["name"] == "Зв.pdf", r.text[:200])
    mp_body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"\r\n\r\n"
               ).encode() + b"just text" + f"\r\n--{bnd}--\r\n".encode()
    r = c.post(cpath, content=mp_body,
               headers={"Content-Type": f"multipart/form-data; boundary={bnd}"})
    check("multipart без filename → 422 з підказкою",
          r.status_code == 422 and "curl -F" in r.text, r.text[:200])
    check("safe_name: ведучі крапки й '..' всередині лишаються",
          up.safe_name(".gitignore") == ".gitignore" and up.safe_name("v1..2.txt") == "v1..2.txt"
          and up.safe_name("../../.env") == ".env")
    check("safe_name: '.', '..', шлях і диск відкидаються",
          up.safe_name("..") == "file" and up.safe_name("a/.") == "file"
          and up.safe_name("C:\\x\\..\\y.txt") == "y.txt")
    out = asyncio.run(_resolve(ua, [{"name": ".gitignore", "text": "*.pyc\n"}]))
    check("resolve_files не псує .gitignore", out[0][1][0] == ".gitignore")

    # ---- квота користувача не обходиться паралельними аплоадами за різними квитками
    C, uc = register(c, "uc")
    tps = [ticket(c, C)[0] for _ in range(5)]
    real_quota = up.MAX_USER_STAGED_BYTES
    up.MAX_USER_STAGED_BYTES = 3 * 1024 * 1024

    async def _race():
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as ac:
            blob = b"z" * (2 * 1024 * 1024)
            rs = await asyncio.gather(*[ac.post(tp, params={"name": f"r{i}.bin"}, content=blob)
                                        for i, tp in enumerate(tps)])
            return [x.status_code for x in rs]
    try:
        codes = asyncio.run(_race())
    finally:
        up.MAX_USER_STAGED_BYTES = real_quota
    total_c = c.get("/api/uploads", headers=C).json()["data"]["total_bytes"]
    check("паралельні аплоади за 5 квитками: квота не перевищена",
          codes.count(200) == 1 and all(x == 413 for x in codes if x != 200)
          and total_c <= 3 * 1024 * 1024, f"{codes} total={total_c}")
    check("після паралельного ліміту не лишилось .part", not any(
        n.endswith(".part") for n in staged_files(uc)))

    # ---- глобальний запобіжник диска
    real_total = up.MAX_TOTAL_STAGED_BYTES
    up.MAX_TOTAL_STAGED_BYTES = 0
    up._invalidate_staging_total()
    try:
        r = c.post(tps[0], params={"name": "g.txt"}, content=b"abc")
        check("глобальний ліміт staging → 507 storage_full",
              r.status_code == 507 and "storage_full" in r.text, r.text[:200])
    finally:
        up.MAX_TOTAL_STAGED_BYTES = real_total
        up._invalidate_staging_total()
    real_total = up.MAX_TOTAL_STAGED_BYTES
    up.MAX_TOTAL_STAGED_BYTES = up._scan_staging_bytes() + 1000
    up._invalidate_staging_total()
    try:
        r = c.post(tps[0], params={"name": "g.txt"}, content=b"q" * 5000)
        check("потік понад глобальний запас → 507, файл не лишився",
              r.status_code == 507 and not any(n.endswith(".part") for n in staged_files(uc)),
              r.text[:200])
    finally:
        up.MAX_TOTAL_STAGED_BYTES = real_total
        up._invalidate_staging_total()
    r = c.post(tps[0], params={"name": "g.txt"}, content=b"abc")
    check("після зняття ліміту аплоад знову працює", r.status_code == 200, r.text[:200])

    # ---- прострочення тимчасових файлів і прибирання
    mp = up.staging_root() / str(ua) / f"{up_py}.json"
    meta = _json.loads(mp.read_text("utf-8"))
    meta["expires_at"] = "2000-01-01T00:00:00Z"
    mp.write_text(_json.dumps(meta), "utf-8")
    check("прострочений upload_id → не знайдено", up.get_staged(ua, up_py) is None)
    res = up.cleanup_expired()
    check("cleanup_expired прибирає квитки", res["tickets"] >= 1)
    check("прострочений файл видалено з диска",
          not (up.staging_root() / str(ua) / f"{up_py}.bin").exists())
    check("DELETE свого upload_id", c.delete(f"/api/uploads/{up_pdf}", headers=A).status_code == 200
          and up.get_staged(ua, up_pdf) is None)
    check("staging у тимчасовому каталозі тесту",
          Path(_tmp) in up.staging_root().resolve().parents)

print()
print(f"OK: {COUNT['ok']}, FAIL: {len(FAILS)}")
if FAILS:
    print(f"ПРОВАЛЕНО: {len(FAILS)}")
    sys.exit(1)
print("ВСІ ПЕРЕВІРКИ ПРОЙДЕНО")

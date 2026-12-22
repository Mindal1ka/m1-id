"""Smoke-test MCP-сервера: ключі, транспорт JSON-RPC, права, усі інструменти.

Запуск:  python smoke_test_mcp.py   (з папки backend, venv активний)

Без MyStat-акаунта багато інструментів повертають isError (немає акаунта) —
це нормально; тест ловить лише внутрішні збої («Internal error»), 5xx і
порушення протоколу.
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid

_tmp = tempfile.mkdtemp(prefix="m1id_mcp_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "mcp-secret-key-0123456789abcdef-0123456789"
os.environ["M1ID_TOKEN_ENC_KEY"] = "mcp-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"
os.environ.setdefault("M1ID_MYSTAT_API_BASE", "http://127.0.0.1:9")  # без мережі

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.mcp.registry import GROUPS, TOOLS  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("  ok   " if cond else "  FAIL ") + name + (f"  ({extra})" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def register(c: TestClient) -> dict:
    u = uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={
        "username": f"mcp_{u}", "password": "SuperSecret1!",
        "email": f"{u}@example.com"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


_id = 0


def rpc(c: TestClient, path: str, method: str, params: dict | None = None,
        notify: bool = False):
    global _id
    _id += 1
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        msg["id"] = _id
    return c.post(path, json=msg, headers={
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18"})


def call(c, path, name, args=None):
    r = rpc(c, path, "tools/call", {"name": name, "arguments": args or {}})
    return r, (r.json().get("result") if r.status_code == 200 else None)


with TestClient(app) as c:
    A = register(c)
    B = register(c)

    # ---- налаштування
    r = c.get("/api/mcp", headers=A)
    check("статус без ключа", r.status_code == 200 and r.json()["data"]["exists"] is False)
    check("каталог груп", len(r.json()["data"]["catalog"]) == len(GROUPS))
    check("без сесії — 401", c.get("/api/mcp").status_code == 401)
    r = c.post("/api/mcp/enable", headers=A)
    d = r.json()["data"]
    path = d["path"]
    check("увімкнення дає шлях з ключем", bool(path) and path.startswith("/mcp/m1mcp_"))
    check("за замовчуванням лише читання", d["access"] == "read")
    check("паролі вимкнені за замовчуванням", "vault" not in d["groups"])
    check("повторне enable не міняє ключ",
          c.post("/api/mcp/enable", headers=A).json()["data"]["path"] == path)

    # ---- протокол
    r = rpc(c, path, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "smoke", "version": "1"}})
    res = r.json().get("result", {})
    check("initialize", r.status_code == 200 and res.get("protocolVersion") == "2025-06-18"
          and "tools" in res.get("capabilities", {}))
    check("initialize: стара версія узгоджується",
          rpc(c, path, "initialize", {"protocolVersion": "2024-11-05"})
          .json()["result"]["protocolVersion"] == "2024-11-05")
    check("notification → 202", rpc(c, path, "notifications/initialized", notify=True)
          .status_code == 202)
    check("ping", rpc(c, path, "ping").json().get("result") == {})
    check("невідомий метод → -32601",
          rpc(c, path, "nope/x").json().get("error", {}).get("code") == -32601)
    check("GET → 405", c.get(path).status_code == 405)
    check("битий JSON → -32700", c.post(path, content=b"{x").json()["error"]["code"] == -32700)
    check("невідомий ключ → 404",
          rpc(c, "/mcp/m1mcp_" + "x" * 43, "ping").status_code == 404)
    batch = c.post(path, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                               {"jsonrpc": "2.0", "method": "notifications/x"}])
    check("batch", batch.status_code == 200 and len(batch.json()) == 1)

    tl = rpc(c, path, "tools/list").json()["result"]["tools"]
    names = {t["name"] for t in tl}
    check("tools/list лише read-only у режимі read",
          all(t["annotations"]["readOnlyHint"] for t in tl), str(len(tl)))
    check("схеми валідні об'єкти", all(t["inputSchema"].get("type") == "object" for t in tl))
    check("описи присутні", all(len(t["description"]) > 20 for t in tl))

    _, res = call(c, path, "m1_me")
    check("m1_me працює", res and not res["isError"] and "mcp_" in res["content"][0]["text"])
    _, res = call(c, path, "m1_account_link", {"login": "a", "password": "b"})
    check("запис заборонено в режимі read", res and res["isError"]
          and "read-only" in res["content"][0]["text"])
    _, res = call(c, path, "m1_me", {"zzz": 1})
    check("невідомий параметр → isError", res and res["isError"])
    _, res = call(c, path, "m1_nope")
    check("невідомий інструмент → isError", res and res["isError"])

    # ---- ізоляція: B не бачить даних A через ключ A
    r = c.post("/api/mcp/enable", headers=B)
    path_b = r.json()["data"]["path"]
    check("у B інший ключ", path_b != path)
    _, ra = call(c, path, "m1_me")
    _, rb = call(c, path_b, "m1_me")
    check("ключі різних користувачів — різні профілі",
          ra["content"][0]["text"] != rb["content"][0]["text"])

    # ---- режим запису, усі групи
    r = c.put("/api/mcp/settings", headers=A,
              json={"access": "write", "groups": list(GROUPS)})
    check("налаштування збережено", r.status_code == 200
          and r.json()["data"]["access"] == "write")
    check("невідома група → 422", c.put("/api/mcp/settings", headers=A,
                                        json={"groups": ["zzz"]}).status_code == 422)
    tl = rpc(c, path, "tools/list").json()["result"]["tools"]
    check("у режимі write видно всі інструменти", len(tl) == len(TOOLS), f"{len(tl)}/{len(TOOLS)}")

    # ---- аплоад з коду: квиток і нова схема files (upload_id / text / url)
    tmap = {t["name"]: t for t in tl}
    fprops = tmap["m1_file_upload"]["inputSchema"]["properties"]["files"]["items"]["properties"]
    check("files: upload_id/text/url/content_base64",
          {"upload_id", "text", "url", "content_base64"} <= set(fprops))
    check("опис m1_homework_submit радить m1_upload_url",
          "m1_upload_url" in tmap["m1_homework_submit"]["description"])
    _, res = call(c, path, "m1_upload_url")
    ok_t = bool(res) and not res["isError"]
    check("m1_upload_url (write) працює або роутер ще не підключено",
          ok_t or "404" in res["content"][0]["text"], str(res)[:300])
    if ok_t:
        check("квиток: upload_url з секретом", "/api/uploads/t/m1up_" in res["content"][0]["text"])

    # ---- кожен read-only інструмент: без внутрішніх збоїв
    for t in sorted(TOOLS.values(), key=lambda t: t.name):
        if not t.read_only:
            continue
        args = {}
        for k in t.schema.get("required", []):
            p = t.schema["properties"][k]
            args[k] = {"integer": 1, "number": 1, "boolean": False,
                       "array": [], "object": {}}.get(p.get("type"), "x")
            if "enum" in p:
                args[k] = p["enum"][0]
            if p.get("format") == "date":
                args[k] = "2026-09-01"
            if "pattern" in p and "0[1-9]" in p["pattern"]:
                args[k] = "2026-09"
        r, res = call(c, path, t.name, args)
        okk = (r.status_code == 200 and res is not None
               and "Internal error" not in res["content"][0].get("text", ""))
        check(f"tool {t.name}", okk, r.text[:300])

    # ---- denylist і вимкнення
    from app.mcp.internal import ToolContext
    from app.mcp.registry import ToolError
    import asyncio

    async def _deny():
        async with ToolContext(app, 1, 1, "write") as ctx:
            for p in ("/api/mcp", "/api/auth/sessions/revoke-others", "/mcp/x",
                      "/api/auth/qr/approve", "/api/../api/mcp"):
                try:
                    await ctx.get(p)
                    return p
                except ToolError:
                    pass
        return None
    check("denylist шляхів", asyncio.run(_deny()) is None)

    old = path
    path = c.post("/api/mcp/rotate", headers=A).json()["data"]["path"]
    check("ротація міняє ключ", path != old)
    check("старий ключ більше не працює", rpc(c, old, "ping").status_code == 404)
    c.post("/api/mcp/disable", headers=A)
    check("вимкнений ключ не працює", rpc(c, path, "ping").status_code == 404)
    st = c.get("/api/mcp", headers=A).json()["data"]
    check("статистика викликів", st["calls_count"] == 0 and st["enabled"] is False)
    c.delete("/api/mcp", headers=A)
    check("видалення", c.get("/api/mcp", headers=A).json()["data"]["exists"] is False)

print()
print(f"MCP tools: {len(TOOLS)} у {len(GROUPS)} групах")
if FAILS:
    print(f"FAILED: {len(FAILS)}")
    sys.exit(1)
print("ALL OK")

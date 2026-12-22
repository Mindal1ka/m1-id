"""MCP-сервер M1 ID: транспорт Streamable HTTP (JSON-відповіді, без сесій).

Адреса: POST /mcp/<ключ>  — ключ із налаштувань («Налаштування → MCP»).
Підтримані методи JSON-RPC: initialize, ping, tools/list, tools/call,
а також порожні resources/list, resources/templates/list, prompts/list,
logging/setLevel. GET/DELETE → 405 (сервер stateless, SSE-потоку немає).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.core.config import get_settings
from app.db.base import SessionLocal
from app.mcp import keys as mcp_keys
from app.mcp.internal import ToolContext
from app.mcp.registry import GROUPS, TOOLS, Tool, ToolError, ToolResult, dumps
from app.services.ratelimit import _hit
from app.core.responses import ApiError

_log = logging.getLogger("m1id.mcp")

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_VERSION = SUPPORTED_VERSIONS[0]
TOOL_TIMEOUT_S = 150
MAX_TEXT_CHARS = 400_000
MAX_BODY_BYTES = 80 * 1024 * 1024   # здача ДЗ з файлами в base64
CALLS_PER_MINUTE = 120

INSTRUCTIONS = """\
M1 ID — the student's personal client for MyStat (IT STEP school/academy).
Tools act on behalf of the owner of this MCP link and read/write their real data.

Conventions:
- Data, names and texts are mostly in Ukrainian; answer the user in their language.
- Most study tools accept optional `account_id` (see m1_accounts_list) — omit it
  to use the primary MyStat account.
- Dates are YYYY-MM-DD, months YYYY-MM, times are Europe/Kyiv.
- Start with m1_dashboard for an overview, then use specialised tools.
- Tools marked destructive spend currency, send messages, submit or delete
  things: confirm with the user before calling them.
- If a tool says the MyStat session expired (needs_relogin), tell the user to
  re-link the account in the M1 ID app.
"""

router = APIRouter(tags=["MCP"], include_in_schema=False)


# ------------------------------------------------------------------ JSON-RPC


def _err(id_: Any, code: int, message: str, data: Any = None) -> dict:
    e: dict = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": e}


def _res(id_: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _visible_tools(access: str, groups: list[str]) -> list[Tool]:
    gs = set(groups)
    return [t for t in TOOLS.values()
            if t.group in gs and (access == "write" or t.read_only)]


_JSON_TYPES = {
    "string": str, "integer": int, "number": (int, float), "boolean": bool,
    "array": list, "object": dict,
}


def _validate(schema: dict, value: Any, path: str = "") -> list[str]:
    """Мінімальна перевірка аргументів за JSON Schema наших інструментів:
    type, enum, required, additionalProperties=false, items, min/max."""
    errs: list[str] = []
    where = path or "arguments"
    t = schema.get("type")
    if t:
        py = _JSON_TYPES.get(t)
        ok_type = isinstance(value, py) if py else True
        if t in ("integer", "number") and isinstance(value, bool):
            ok_type = False
        if t == "integer" and isinstance(value, float) and value.is_integer():
            ok_type = True
        if not ok_type:
            return [f"{where}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{where}: must be one of {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{where}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{where}: must be <= {schema['maximum']}")
    if isinstance(value, str):
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{where}: longer than {schema['maxLength']} chars")
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{where}: shorter than {schema['minLength']} chars")
    if isinstance(value, dict) and t == "object":
        props = schema.get("properties") or {}
        for r in schema.get("required") or []:
            if r not in value or value[r] is None:
                errs.append(f"{(path + '.') if path else ''}{r}: required")
        if schema.get("additionalProperties") is False:
            for k in value:
                if k not in props:
                    errs.append(f"{(path + '.') if path else ''}{k}: unknown parameter "
                                f"(allowed: {', '.join(props) or 'none'})")
        for k, sub in props.items():
            if k in value and value[k] is not None:
                errs += _validate(sub, value[k], f"{path}.{k}" if path else k)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, it in enumerate(value[:500]):
            errs += _validate(schema["items"], it, f"{where}[{i}]")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{where}: at most {schema['maxItems']} items")
    return errs


def _to_content(out: Any) -> dict:
    if isinstance(out, ToolResult):
        res: dict = {"content": out.content, "isError": False}
        if out.structured is not None:
            res["structuredContent"] = out.structured
        return res
    if out is None:
        text = "OK"
    elif isinstance(out, str):
        text = out
    else:
        text = dumps(out)
    if len(text) > MAX_TEXT_CHARS:
        text = (text[:MAX_TEXT_CHARS]
                + f"\n…[truncated: {len(text) - MAX_TEXT_CHARS} more chars; "
                  "narrow the request with filters/pagination]")
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


class _KeyInfo:
    def __init__(self, row):
        self.id = row.id
        self.user_id = row.user_id
        self.access = row.access if row.access in mcp_keys.ACCESS_MODES else "read"
        self.groups = mcp_keys.enabled_groups(row)


async def _db(fn, *a, **kw):
    def run():
        db = SessionLocal()
        try:
            return fn(db, *a, **kw)
        finally:
            db.close()
    return await asyncio.to_thread(run)


def _load_key(db, key: str):
    row = mcp_keys.find_by_key(db, key)
    return _KeyInfo(row) if row is not None else None


def _touch(db, key_id: int, client: str | None, count_call: bool) -> None:
    from app.db.models import McpKey
    row = db.get(McpKey, key_id)
    if row is not None:
        mcp_keys.touch(db, row, client=client, count_call=count_call)


async def _handle(request: Request, info: _KeyInfo, msg: Any) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _err(None, -32600, "Invalid Request")
    method = msg.get("method")
    id_ = msg.get("id")
    if method is None:
        return None  # відповідь клієнта на наш запит — ми таких не шлемо
    is_notification = "id" not in msg
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return None if is_notification else _err(id_, -32602, "params must be an object")

    if is_notification:
        return None  # notifications/initialized, cancelled тощо

    if method == "initialize":
        asked = str(params.get("protocolVersion") or "")
        version = asked if asked in SUPPORTED_VERSIONS else LATEST_VERSION
        ci = params.get("clientInfo") or {}
        client = " ".join(str(x) for x in (ci.get("name"), ci.get("version")) if x)
        await _db(_touch, info.id, client or None, False)
        return _res(id_, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "m1-id", "title": "M1 ID",
                           "version": get_settings().version},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _res(id_, {})
    if method == "tools/list":
        tools = _visible_tools(info.access, info.groups)
        return _res(id_, {"tools": [t.descriptor() for t in tools]})
    if method == "resources/list":
        return _res(id_, {"resources": []})
    if method == "resources/templates/list":
        return _res(id_, {"resourceTemplates": []})
    if method == "prompts/list":
        return _res(id_, {"prompts": []})
    if method == "logging/setLevel":
        return _res(id_, {})
    if method == "tools/call":
        return _res(id_, await _call_tool(request, info, params))
    return _err(id_, -32601, f"Method not found: {method}")


async def _call_tool(request: Request, info: _KeyInfo, params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    t = TOOLS.get(name) if isinstance(name, str) else None
    if t is None:
        return _tool_error(f"Unknown tool: {name}")
    if t.group not in info.groups:
        g = GROUPS[t.group].title
        return _tool_error(f"Tool group '{g}' is disabled in M1 ID → Settings → MCP.")
    if not t.read_only and info.access != "write":
        return _tool_error("This MCP link is read-only. The user can allow actions in "
                           "M1 ID → Settings → MCP → Access.")
    if not isinstance(args, dict):
        return _tool_error("arguments must be an object")
    problems = _validate(t.schema, args)
    if problems:
        return _tool_error("Invalid arguments: " + "; ".join(problems[:10]))
    try:
        _hit(f"mcp:{info.id}", CALLS_PER_MINUTE, 60)
    except ApiError:
        return _tool_error("Rate limit: too many tool calls, wait a minute and retry.")
    await _db(_touch, info.id, None, True)
    try:
        async with ToolContext(request.app, info.user_id, info.id, info.access) as ctx:
            out = await asyncio.wait_for(t.handler(ctx, dict(args)), TOOL_TIMEOUT_S)
        return _to_content(out)
    except ToolError as exc:
        return _tool_error(str(exc))
    except asyncio.TimeoutError:
        return _tool_error("Timed out — MyStat is slow, try again later.")
    except Exception:  # noqa: BLE001 — модель має отримати відповідь, а не 500
        _log.exception("MCP tool %s failed", name)
        return _tool_error("Internal error while running the tool.")


# ------------------------------------------------------------------ HTTP


def _not_found() -> JSONResponse:
    # 404, а не 401: інакше клієнти починають OAuth-discovery
    return JSONResponse(status_code=404, content=_err(
        None, -32001, "Unknown or disabled M1 ID MCP link. "
                      "Copy a fresh link in M1 ID → Settings → MCP."))


@router.api_route("/mcp/{key}", methods=["GET", "DELETE"])
@router.api_route("/mcp/{key}/", methods=["GET", "DELETE"])
async def mcp_other(key: str) -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/mcp/{key}")
@router.post("/mcp/{key}/")
async def mcp_post(key: str, request: Request) -> Response:
    info = await _db(_load_key, key)
    if info is None:
        return _not_found()

    cl = request.headers.get("content-length")
    if cl and cl.isascii() and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content=_err(None, -32600, "Request too large"))
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content=_err(None, -32600, "Request too large"))
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse(status_code=400, content=_err(None, -32700, "Parse error"))

    headers = {}
    pv = request.headers.get("mcp-protocol-version")
    if pv:
        headers["MCP-Protocol-Version"] = pv if pv in SUPPORTED_VERSIONS else LATEST_VERSION

    if isinstance(payload, list):  # batch (2025-03-26)
        if not payload:
            return JSONResponse(status_code=400, content=_err(None, -32600, "Empty batch"))
        out = [r for r in [await _handle(request, info, m) for m in payload[:50]] if r]
        if not out:
            return Response(status_code=202, headers=headers)
        return JSONResponse(out, headers=headers)

    resp = await _handle(request, info, payload)
    if resp is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(resp, headers=headers)

"""In-process виклики HTTP-API M1 ID від імені користувача MCP-ключа.

Запит іде через httpx.ASGITransport прямо в той самий FastAPI-застосунок
(без мережі). У scope["extensions"] кладемо позначку MCP_SCOPE_KEY з
user_id — її розпізнає `deps.get_current_user`. Ззовні цю позначку
виставити неможливо, тож вона не послаблює звичайну авторизацію.
"""
from __future__ import annotations

from typing import Any

import re
import httpx

from app.deps import MCP_SCOPE_KEY
from app.mcp.registry import ToolError

# Маршрути, недоступні через MCP навіть у режимі запису: керування самим
# MCP-ключем, вхід/реєстрація/сесії (захоплення акаунта), QR-підтвердження
# входу на чужому пристрої, службові ендпоінти.
_DENY_PREFIXES = (
    "/mcp",
    "/api/mcp",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/refresh",
    "/api/auth/logout",
    "/api/auth/sessions/revoke",
    "/api/auth/qr",
    "/api/accounts/link-token",
    "/api/system/spec/reload",
    "/api/sync",
    # аплоад за квитком — для коду агента ззовні; in-process він не потрібен
    "/api/uploads/t/",
)

# Операції MyStat, дозволені сайту через /api/mystat, але НЕ агенту:
# зміна персональних даних (ПІБ, телефон, e-mail) — лише людиною в UI.
_MCP_MYSTAT_DENY = re.compile(
    r"^/api/mystat/v1/mystat/(?:[^/]+/)?profile/change-personal-data",
    re.IGNORECASE)

MAX_RESPONSE_BYTES = 25 * 1024 * 1024


class _Marked:
    """ASGI-обгортка: додає MCP-позначку в scope кожного запиту."""

    def __init__(self, app: Any, user_id: int, key_id: int):
        self.app = app
        self.mark = {"user_id": user_id, "key_id": key_id}

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            scope = dict(scope)
            ext = dict(scope.get("extensions") or {})
            ext[MCP_SCOPE_KEY] = self.mark
            scope["extensions"] = ext
        await self.app(scope, receive, send)


def _human_error(status: int, body: Any) -> str:
    """Конверт {ok:false,error:[{field,message,code}]} → текст для моделі."""
    parts: list[str] = []
    if isinstance(body, dict):
        errs = body.get("error") or body.get("detail")
        if isinstance(errs, list):
            for e in errs[:8]:
                if isinstance(e, dict):
                    code = e.get("code") or ""
                    msg = e.get("message") or e.get("msg") or ""
                    fld = e.get("field") or ""
                    seg = f"{fld}: {msg}" if fld and fld != "__all__" else str(msg)
                    if code and code != msg:
                        seg += f" [{code}]"
                    parts.append(seg)
                else:
                    parts.append(str(e))
        elif errs:
            parts.append(str(errs))
        data = body.get("data")
        if not parts and data:
            parts.append(str(data)[:500])
    elif body:
        parts.append(str(body)[:500])
    hint = {
        401: "authorization failed",
        403: "forbidden",
        404: "not found",
        409: "conflict",
        413: "payload too large",
        422: "invalid arguments",
        429: "rate limited — wait a minute and retry",
        502: "MyStat/upstream is unavailable",
        503: "service temporarily unavailable",
    }.get(status, "request failed")
    detail = "; ".join(p for p in parts if p)
    return f"HTTP {status} ({hint})" + (f": {detail}" if detail else "")


class ToolContext:
    """Контекст виклику інструмента: від чийого імені і як ходити в API."""

    def __init__(self, app: Any, user_id: int, key_id: int, access: str):
        self.app = app
        self.user_id = user_id
        self.key_id = key_id
        self.access = access
        self._client: httpx.AsyncClient | None = None

    @property
    def can_write(self) -> bool:
        return self.access == "write"

    async def __aenter__(self) -> "ToolContext":
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_Marked(self.app, self.user_id, self.key_id)),
            base_url="http://m1-mcp.internal",
            timeout=httpx.Timeout(120.0),
            follow_redirects=False,
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -------------------------------------------------------------- сирий виклик

    async def raw(self, method: str, path: str, *, params: dict | None = None,
                  json: Any = None, data: dict | None = None,
                  files: list | None = None,
                  headers: dict | None = None) -> httpx.Response:
        if not path.startswith("/"):
            path = "/" + path
        low = path.split("?", 1)[0].lower()
        # startswith без «/»: "/api/auth/sessions/revoke" ріже й "revoke-others"
        if (".." in low or "//" in low or any(low.startswith(p) for p in _DENY_PREFIXES)
                or _MCP_MYSTAT_DENY.match(low)):
            raise ToolError(f"Path {path} is not available via MCP")
        if self._client is None:
            raise RuntimeError("ToolContext used outside 'async with'")
        q = None
        if params:
            q = {}
            for k, v in params.items():
                if v is None:
                    continue
                if isinstance(v, bool):
                    q[k] = "true" if v else "false"
                elif isinstance(v, (list, tuple)):
                    q[k] = [("true" if x else "false") if isinstance(x, bool) else x for x in v]
                else:
                    q[k] = v
        resp = await self._client.request(
            method.upper(), path, params=q, json=json, data=data, files=files,
            headers=headers,
        )
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise ToolError("Response is too large for MCP")
        return resp

    # -------------------------------------------------------------- JSON-конверт

    async def call(self, method: str, path: str, **kw) -> Any:
        """Виклик з розгортанням конверта {ok,data,meta,error}.
        Повертає `data` (+ `meta`, якщо є: {"data":…, "meta":…}).
        Помилка API → ToolError з людським текстом."""
        resp = await self.raw(method, path, **kw)
        ctype = resp.headers.get("content-type", "")
        body: Any
        if "json" in ctype:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
        else:
            body = resp.text
        if resp.status_code >= 400 or (isinstance(body, dict) and body.get("ok") is False):
            raise ToolError(_human_error(resp.status_code, body))
        if isinstance(body, dict) and "ok" in body and "data" in body:
            if body.get("meta"):
                return {"data": body.get("data"), "meta": body.get("meta")}
            return body.get("data")
        return body

    async def get(self, path: str, params: dict | None = None, **kw) -> Any:
        return await self.call("GET", path, params=params, **kw)

    async def post(self, path: str, json: Any = None, **kw) -> Any:
        return await self.call("POST", path, json=json, **kw)

    async def put(self, path: str, json: Any = None, **kw) -> Any:
        return await self.call("PUT", path, json=json, **kw)

    async def patch(self, path: str, json: Any = None, **kw) -> Any:
        return await self.call("PATCH", path, json=json, **kw)

    async def delete(self, path: str, **kw) -> Any:
        return await self.call("DELETE", path, **kw)

    async def binary(self, path: str, params: dict | None = None) -> tuple[bytes, str, str]:
        """GET бінарного вмісту → (bytes, mime, ім'я файла)."""
        resp = await self.raw("GET", path, params=params)
        if resp.status_code >= 400:
            body: Any
            try:
                body = resp.json()
            except ValueError:
                body = resp.text[:300]
            raise ToolError(_human_error(resp.status_code, body))
        mime = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        name = resp.headers.get("x-file-name") or ""
        if not name:
            cd = resp.headers.get("content-disposition", "")
            if "filename=" in cd:
                name = cd.split("filename=", 1)[1].strip().strip('"').split(";")[0]
        return resp.content, mime, name

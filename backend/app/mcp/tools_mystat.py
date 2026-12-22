"""MCP-інструменти групи «mystat_raw»: сирі запити до API MyStat (mapi)
через універсальний проксі /api/mystat/{path} (app/routers/mystat_proxy.py).

Проксі:
- пропускає лише операції, описані в OpenAPI-специфікації (інакше 404
  unknown_endpoint) — список дає m1_mystat_operations;
- сам підставляє {branch_alias} гілки акаунта, токен і мову;
- має денілист чутливих маршрутів (auth/*, паролі, sms, листи
  директору/викладачу, видалення ДЗ, admin/*, file-token, signal) → 403;
- методи GET/POST/PUT/PATCH/DELETE; ліміт 240 запитів/хв на користувача.
"""
from __future__ import annotations

from urllib.parse import quote

from app.mcp.registry import S, ToolError, obj, tool

_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
# заглушка гілки: проксі все одно замінить її на branch_alias акаунта
_BRANCH_PLACEHOLDER = "-"

_PATH_DESC = (
    "MyStat API path. Either a full spec path such as "
    "'/v1/mystat/{branch_alias}/homework/list' (the {branch_alias} / {alias} "
    "placeholder or any branch value is replaced with the account's branch "
    "automatically) or a branch-relative short form such as 'homework/list' "
    "(expanded to /v1/mystat/<branch>/homework/list). Other {placeholders} "
    "must be filled with real values. Query string goes in `query`, not here.")


def _norm_path(raw: str) -> str:
    p = str(raw or "").strip()
    if not p:
        raise ToolError("path is required")
    if "?" in p or "#" in p:
        raise ToolError("Put query parameters into `query`, not into path")
    if "://" in p:
        # повний URL — беремо лише шлях
        p = "/" + p.split("://", 1)[1].split("/", 1)[-1]
    p = "/" + p.lstrip("/")
    if p.startswith("/api/mystat/"):
        p = p[len("/api/mystat"):]
    for ph in ("{branch_alias}", "{alias}", "{branch}"):
        p = p.replace(ph, _BRANCH_PLACEHOLDER)
    if not (p.startswith("/v1/") or p.startswith("/api/v1/")):
        p = f"/v1/mystat/{_BRANCH_PLACEHOLDER}" + p
    if "{" in p or "}" in p:
        raise ToolError("Fill every {placeholder} in path with a real value")
    segs = p.split("/")
    if any(s in (".", "..") for s in segs) or "//" in p:
        raise ToolError("Invalid path")
    return "/api/mystat" + "/".join(quote(s, safe="-_.~:@!$&'()*+,;=%") for s in segs)


def _query(args: dict) -> dict:
    q = dict(args.get("query") or {})
    q.pop("__account", None)
    if args.get("account_id") is not None:
        q["__account"] = int(args["account_id"])
    return q


_QUERY = S.any_obj(
    "Query parameters {name: value}. Values may be strings, numbers, booleans "
    "or arrays (repeated params). The official MyStat app sends lists as ONE "
    "comma-joined value, e.g. {\"type\": \"1,2,3\"} - prefer that. Pagination: "
    "'page'/'per_page' or 'pagination[page]'/'pagination[per_page]' depending "
    "on the endpoint.")


async def _do(ctx, method: str, args: dict):
    path = _norm_path(args["path"])
    body = args.get("body")
    if method in ("GET", "DELETE") and body is not None:
        raise ToolError(f"{method} requests take no body; use query")
    return await ctx.call(method, path, params=_query(args) or None,
                          json=body if method in ("POST", "PUT", "PATCH") else None)


@tool("m1_mystat_request", group="mystat_raw", title="MyStat: сирий запит",
      read_only=False, destructive=True,
      description="""
Call any MyStat API (mapi) operation directly, as the user's MyStat account.
Use ONLY for things no other m1_* tool covers; find paths with
m1_mystat_operations. GET is safe (prefer m1_mystat_get for reads);
POST/PUT/PATCH/DELETE CHANGE real data in MyStat in the user's name (rate
lessons, change profile, etc.) - confirm with the user first. Returns the raw
mapi JSON (wrapped as {data, meta:{pagination}} when paginated). Errors: 404
unknown_endpoint (path/method not in spec), 403 forbidden_endpoint
(auth/passwords/sms/emails to staff/homework delete/admin/file-token are
blocked), 401 account_needs_relogin, 502 upstream unavailable.""",
      schema=obj({
          "method": S.enum(_METHODS, "HTTP method."),
          "path": S.str(_PATH_DESC, minLength=1, maxLength=500),
          "query": _QUERY,
          "body": {"description": "JSON body for POST/PUT/PATCH (object, array or value)."},
          "account_id": S.account(),
      }, ["method", "path"]))
async def mystat_request(ctx, args):
    return await _do(ctx, str(args["method"]).upper(), args)


@tool("m1_mystat_get", group="mystat_raw", title="MyStat: GET-запит",
      description="""
Read-only GET to any MyStat API (mapi) operation, as the user's MyStat
account. Use for data no other m1_* tool exposes; discover paths with
m1_mystat_operations. Returns the raw mapi JSON (as {data, meta:{pagination}}
when the endpoint paginates). Errors: 404 unknown_endpoint (not a GET in the
spec), 403 forbidden_endpoint (blocked sensitive route), 401
account_needs_relogin, 502 upstream unavailable.""",
      schema=obj({
          "path": S.str(_PATH_DESC, minLength=1, maxLength=500),
          "query": _QUERY,
          "account_id": S.account(),
      }, ["path"]))
async def mystat_get(ctx, args):
    return await _do(ctx, "GET", args)


@tool("m1_mystat_operations", group="mystat_raw", title="MyStat: довідник операцій",
      description="""
Search the catalog of known MyStat API operations (from the loaded OpenAPI
spec) to find a path for m1_mystat_get / m1_mystat_request. Each item:
method, path (template, e.g. /v1/mystat/{branch_alias}/homework/list),
operation_id, tag, summary, params (path placeholders), secured. Filter by
tag (exact, e.g. Homework) and/or q (substring of path or operation_id).
With stats=true also returns spec stats {operations, paths, tags, by_tag
(operation count per tag), version, loaded_at} - useful to see available
tags. Note: some listed routes are blocked by the proxy (auth, admin, sms,
passwords, file-token, signal, homework delete).""",
      schema=obj({
          "tag": S.str("Exact tag filter (see stats.by_tag).", maxLength=100),
          "q": S.str("Substring of the path or operation id (case-insensitive).",
                     maxLength=200),
          "limit": S.int("Max operations to return (default 100).", minimum=1, maximum=500),
          "stats": S.bool("Also include spec statistics with the tag list."),
      }))
async def mystat_operations(ctx, args):
    params = {"tag": args.get("tag") or None, "q": args.get("q") or None,
              "limit": int(args.get("limit") or 100)}
    ops = await ctx.get("/api/system/spec/operations", params=params)
    out: dict = {}
    if isinstance(ops, dict) and "data" in ops:
        out["operations"] = ops.get("data")
        out["count"] = (ops.get("meta") or {}).get("count")
    else:
        out["operations"] = ops
    if args.get("stats"):
        st = await ctx.get("/api/system/spec/stats")
        if isinstance(st, dict):
            st.pop("loaded_from", None)  # локальний шлях сервера моделі не потрібен
        out["stats"] = st
    return out

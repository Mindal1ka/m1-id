"""MCP-інструменти групи «account»: профіль M1 ID, акаунти MyStat, сеанси.

Еталон стилю для інших tools_*.py: короткий англомовний опис «що повертає і
коли використовувати», український title, точна схема аргументів, виклик
наявного /api/* через ctx.
"""
from __future__ import annotations

from urllib.parse import quote

from app.mcp.registry import S, ToolError, obj, tool


@tool("m1_me", group="account", title="Мій профіль M1 ID",
      description="""
Return the M1 ID user profile (id, username, email, created_at) of the person
who owns this MCP link. Use it to know whose data you are working with.""")
async def me(ctx, args):
    return await ctx.get("/api/auth/me")


@tool("m1_accounts_list", group="account", title="Акаунти MyStat",
      description="""
List MyStat accounts linked to this M1 ID user: id (use it as `account_id` in
other tools), label/fio, branch (alias + city), MyStat login, status
(active | needs_relogin | disabled), last sync time and sync status.
The first account is the primary one used when `account_id` is omitted.""")
async def accounts_list(ctx, args):
    return await ctx.get("/api/accounts")


@tool("m1_account_link", group="account", title="Підключити акаунт MyStat",
      read_only=False,
      description="""
Link (or re-link after needs_relogin) a MyStat account using its MyStat login
and password. The password is used once to obtain a token and is not stored.
Only call when the user explicitly gives credentials for this purpose.""",
      schema=obj({
          "login": S.str("MyStat login.", minLength=1, maxLength=128),
          "password": S.str("MyStat password.", minLength=1, maxLength=128),
      }, ["login", "password"]))
async def account_link(ctx, args):
    return await ctx.post("/api/accounts/link",
                          {"login": args["login"], "password": args["password"]})


@tool("m1_account_unlink", group="account", title="Відключити акаунт MyStat",
      read_only=False, destructive=True,
      description="""
Unlink a MyStat account from M1 ID and delete its cached data (snapshots).
Irreversible from M1 ID's side — confirm with the user first.""",
      schema=obj({"account_id": S.int("Account id from m1_accounts_list.", minimum=1)},
                 ["account_id"]))
async def account_unlink(ctx, args):
    return await ctx.delete(f"/api/accounts/{int(args['account_id'])}")


@tool("m1_account_sync", group="account", title="Синхронізувати акаунт",
      read_only=False, idempotent=True,
      description="""
Start a full background re-sync of a MyStat account (refreshes all cached
sections). Poll m1_account_sync_status afterwards. Fails with
account_needs_relogin if the MyStat session expired.""",
      schema=obj({"account_id": S.int("Account id from m1_accounts_list.", minimum=1)},
                 ["account_id"]))
async def account_sync(ctx, args):
    return await ctx.post(f"/api/accounts/{int(args['account_id'])}/sync")


@tool("m1_account_sync_status", group="account", title="Стан синхронізації",
      description="""
Progress of the background sync of a MyStat account: status
(idle | running | done | error) and per-section steps.""",
      schema=obj({"account_id": S.int("Account id from m1_accounts_list.", minimum=1)},
                 ["account_id"]))
async def account_sync_status(ctx, args):
    return await ctx.get(f"/api/accounts/{int(args['account_id'])}/sync/status")


@tool("m1_snapshots_list", group="account", title="Кеш MyStat: розділи",
      description="""
List cached raw MyStat sections (snapshots) of an account with fetch time and
size. Raw data for advanced analysis; prefer the specialised tools first.""",
      schema=obj({"account_id": S.int("Account id from m1_accounts_list.", minimum=1)},
                 ["account_id"]))
async def snapshots_list(ctx, args):
    return await ctx.get(f"/api/accounts/{int(args['account_id'])}/snapshots")


@tool("m1_snapshot_get", group="account", title="Кеш MyStat: розділ",
      description="""
Return the raw cached MyStat JSON for one section (names from
m1_snapshots_list) plus its fetched_at. Can be large.""",
      schema=obj({
          "account_id": S.int("Account id from m1_accounts_list.", minimum=1),
          "section": S.str("Section name from m1_snapshots_list.", minLength=1, maxLength=100),
      }, ["account_id", "section"]))
async def snapshot_get(ctx, args):
    section = str(args["section"]).strip()
    if "/" in section:
        raise ToolError("section must be a plain name from m1_snapshots_list")
    return await ctx.get(
        f"/api/accounts/{int(args['account_id'])}/snapshots/{quote(section, safe='')}")


@tool("m1_sessions_list", group="account", title="Сеанси входу",
      description="""
List active M1 ID login sessions of the user (device user agent, created,
last seen). Read-only: revoking sessions is not available via MCP.""")
async def sessions_list(ctx, args):
    return await ctx.get("/api/auth/sessions")


@tool("m1_server_health", group="account", title="Стан сервера M1 ID",
      description="Health of the M1 ID backend (status, version, time). Cheap connectivity check.")
async def server_health(ctx, args):
    return await ctx.get("/api/health")

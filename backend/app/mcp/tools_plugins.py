"""MCP-інструменти групи «plugins»: маркетплейс плагінів M1 ID.

Маршрути: app/routers/plugins.py (+ app/plugins/*). Плагін — «спляча
лямбда» на Python (plugin.py) і/або веб-вкладка (index.html), що
прокидається на подію в ізольованому subprocess (≤2 с). Аплоад/встановлення
означає, що на сервері виконуватиметься чужий/користувацький код, тому всі
такі інструменти — запис. Повна спека: m1-id/plugins/DEV.md.

`account_seqs` плагіна — ті самі публічні номери акаунтів, що й
`account_id` у m1_accounts_list.
"""
from __future__ import annotations

import io
import json
import zipfile
from urllib.parse import quote

from app.mcp.registry import S, ToolError, ToolResult, obj, tool
from app.mcp.uploads import UPLOAD_HINT, resolve_files

_MAX_BLOB = 8 * 1024 * 1024

_PID = S.str("Plugin id (slug [a-z0-9-], from m1_plugins_list).",
             minLength=2, maxLength=48, pattern=r"^[a-z0-9][a-z0-9-]{1,47}$")
_VIS = S.enum(["public", "link", "private"],
              "Marketplace visibility: public = everyone sees it in the catalog; "
              "link = only people with the share link/token; private = only the "
              "uploader and admins. Default public.")
_SEQS = S.arr({"type": "integer", "minimum": 1},
              "MyStat account ids (from m1_accounts_list) whose data the plugin "
              "may use. Empty list = the primary account.", maxItems=50)

_MANIFEST_HELP = (
    "manifest.json fields: id (slug [a-z0-9-] 2-48, unique), name (<=96), "
    "version (semver; MUST increase on re-upload), author, description (<=200), "
    "permissions (subset of homework:read, marks:read, schedule:read, "
    "leaderboard:read, balances:read, shop:read, news:read, payments:read, "
    "clubs:read, progress:read, notify:telegram, storage), tg_commands "
    "[{command, description}] (<=5, not start/help/settings/homework/marks/"
    "schedule/leaderboard), tg_buttons [{id,label}] (<=8), hooks {on_install, "
    "on_uninstall, on_event, on_ui, on_command, on_buttons, on_daily: bool}, "
    "entry, ui {tab, widget: countdown|stat|list|custom, entry}, "
    "storage_limit_kb (1..256), settings_schema [{key, type: text|number|"
    "boolean|select|textarea, default, label, options}] (<=20).")

_UPLOAD_NOTE = (
    "Limits: <=20 files, <=512 KB total, no sub-folders, extensions .py .html "
    ".json .md .png .txt; plugin.py or index.html required. plugin.py is checked "
    "by an AST policy (whitelisted stdlib only; no eval/exec/open/__import__/"
    "dunders) - violations give code_policy. Re-upload of an existing id is "
    "allowed only for its uploader/admin, needs a higher version, removes the "
    "'verified' flag (non-admin) and DISABLES every user's install until they "
    "re-accept permissions; visibility is reset to the passed value (default "
    "public!), so pass the current one when re-uploading. Non-admin uploads are unverified: only the uploader "
    "can install/run them. Uploading publishes code that will EXECUTE on the "
    "server when installed. Returns {id, verified, visibility, share_token}.")


def _p(pid: str) -> str:
    return "/api/plugins/" + quote(str(pid), safe="")


# ---------------------------------------------------------------- читання


@tool("m1_plugins_list", group="plugins", title="Плагіни: список",
      description="""
List plugins visible to the user (public ones, own uploads, installed
link-only ones; admins see all). Each: id, name, version, author, description,
verified, visibility, permissions[], tg_commands[], hooks{}, ui{},
settings_schema[], installed, enabled, needs_reaccept (permissions changed
since install -> reinstall), settings (user's values), account_seqs,
code_hash, is_admin; for own uploads/admin also share_token, stats {installs,
runs}, can_admin.""")
async def plugins_list(ctx, args):
    return await ctx.get("/api/plugins")


@tool("m1_plugin_shared_info", group="plugins", title="Плагін за посиланням",
      description="""
Look up a link-only plugin by its share token (the token from a share link).
Returns the same plugin object as m1_plugins_list. To install it, pass the
same token as share_token to m1_plugin_install.""",
      schema=obj({"token": S.str("Share token.", minLength=1, maxLength=128)},
                 ["token"]))
async def plugin_shared_info(ctx, args):
    return await ctx.get("/api/plugins/shared/" + quote(str(args["token"]), safe=""))


@tool("m1_plugin_settings_get", group="plugins", title="Плагін: налаштування",
      description="""
Personal settings of a plugin: schema (settings_schema from the manifest:
[{key, type, default, label, options}]), values (user's saved values; missing
keys use defaults), account_seqs (accounts the plugin works with),
storage_kb (plugin storage limit).""",
      schema=obj({"plugin_id": _PID}, ["plugin_id"]))
async def plugin_settings_get(ctx, args):
    return await ctx.get(_p(args["plugin_id"]) + "/settings")


@tool("m1_plugin_runs", group="plugins", title="Плагін: журнал запусків",
      description="""
Last 30 runs of the plugin for this user (newest first): ok, trigger
(ui | event | command | button | daily ...), detail, ms (duration), error
(first 300 chars), at. Use for debugging a plugin.""",
      schema=obj({"plugin_id": _PID}, ["plugin_id"]))
async def plugin_runs(ctx, args):
    return await ctx.get(_p(args["plugin_id"]) + "/runs")


@tool("m1_plugin_source", group="plugins", title="Плагін: index.html",
      description="""
Return the plugin's UI file index.html (the custom tab rendered in a sandboxed
iframe) as {html, csp}. Only index.html is available here; for plugin.py and
the manifest use m1_plugin_download (uploader/admin only). Link-only plugins
need the share token.""",
      schema=obj({
          "plugin_id": _PID,
          "token": S.str("Share token for link-only plugins.", maxLength=128),
      }, ["plugin_id"]))
async def plugin_source(ctx, args):
    params = {"path": "index.html"}
    if args.get("token"):
        params["token"] = args["token"]
    return await ctx.get(_p(args["plugin_id"]) + "/source", params=params)


@tool("m1_plugin_download", group="plugins", title="Плагін: завантажити",
      description="""
Download a plugin package (only its uploader or an admin). format=files
(default) returns {plugin_id, files: {name: text}} with manifest.json and all
UTF-8 files decoded (binary files like icon.png listed with size only);
format=zip returns the .zip as an embedded resource.""",
      schema=obj({
          "plugin_id": _PID,
          "format": S.enum(["files", "zip"], "files = decoded texts (default); zip = raw archive."),
      }, ["plugin_id"]))
async def plugin_download(ctx, args):
    data, mime, name = await ctx.binary(_p(args["plugin_id"]) + "/download")
    if len(data) > _MAX_BLOB:
        raise ToolError("Plugin archive is too large for MCP")
    if (args.get("format") or "files") == "zip":
        fname = name or f"{args['plugin_id']}.zip"
        return ToolResult.blob(data, mime or "application/zip",
                               f"m1id://plugins/{args['plugin_id']}/{fname}",
                               caption=f"{fname} ({len(data)} bytes)")
    files: dict[str, str] = {}
    binary: dict[str, int] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                blob = zf.read(info)
                try:
                    files[info.filename] = blob.decode("utf-8")
                except UnicodeDecodeError:
                    binary[info.filename] = len(blob)
    except zipfile.BadZipFile as exc:
        raise ToolError("Server returned a broken zip") from exc
    out: dict = {"plugin_id": args["plugin_id"], "files": files}
    if binary:
        out["binary_files"] = {k: f"{v} bytes (omitted)" for k, v in binary.items()}
    return out


# ---------------------------------------------------------------- аплоад


@tool("m1_plugin_upload", group="plugins", title="Плагін: завантажити (JSON)",
      read_only=False, destructive=True,
      description=f"""
Upload (publish) a plugin from a manifest object and text files.
files maps file name -> UTF-8 text (e.g. {{"plugin.py": "...", "index.html":
"..."}}); manifest.json is passed separately as `manifest`. For binary files
(icon.png) use m1_plugin_upload_files. {_MANIFEST_HELP} {_UPLOAD_NOTE}""",
      schema=obj({
          "manifest": S.any_obj("manifest.json content as an object."),
          "files": {"type": "object", "description": "File name -> UTF-8 text content.",
                    "additionalProperties": {"type": "string"}},
          "visibility": _VIS,
      }, ["manifest", "files"]))
async def plugin_upload(ctx, args):
    body = {"manifest": args["manifest"], "files": args["files"],
            "visibility": args.get("visibility") or "public"}
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 512 * 1024:
        raise ToolError("Plugin is larger than 512 KB")
    return await ctx.post("/api/plugins", body)


@tool("m1_plugin_upload_zip", group="plugins", title="Плагін: завантажити zip",
      read_only=False, destructive=True,
      description=f"""
Upload (publish) a plugin as a .zip (<=512 KB) containing manifest.json,
plugin.py and/or index.html (+ optional .md/.txt/.png). Folders inside the zip
are flattened to base names. Give the archive as `zip` (preferred: {{"upload_id":
...}} after uploading it from code via m1_upload_url, or {{"url": ...}}) or as
legacy `zip_base64`. Do NOT build base64 by hand. {_UPLOAD_NOTE}""",
      schema=obj({
          "zip": S.file_item("The .zip archive: upload_id (preferred) / url / "
                             "content_base64."),
          "zip_base64": S.str("Legacy: the .zip bytes, standard base64 (<=512 KB).",
                              minLength=4),
          "file_name": S.str("Archive name (default plugin.zip).", maxLength=200),
          "visibility": _VIS,
      }))
async def plugin_upload_zip(ctx, args):
    if bool(args.get("zip")) == bool(args.get("zip_base64")):
        raise ToolError("Give exactly one of `zip` or `zip_base64`. " + UPLOAD_HINT)
    item = dict(args.get("zip") or {"content_base64": args["zip_base64"]})
    if args.get("file_name"):
        item["name"] = args["file_name"]
    item.setdefault("mime", "application/zip")
    if not (item.get("name") or item.get("upload_id") or item.get("url")):
        item["name"] = "plugin.zip"
    files = await resolve_files(ctx, [item], "file", max_total=600 * 1024)
    return await ctx.post("/api/plugins/upload-zip",
                          data={"visibility": args.get("visibility") or "public"},
                          files=files)


@tool("m1_plugin_upload_files", group="plugins", title="Плагін: завантажити файли",
      read_only=False, destructive=True,
      description=f"""
Upload (publish) a plugin as separate files, one of which must be
manifest.json, plus plugin.py and/or index.html (+ optional icon.png, .md,
.txt). Text files -> {{"name", "text"}}; binary (icon.png) -> upload_id via
m1_upload_url (upload from code). {_MANIFEST_HELP} {_UPLOAD_NOTE}""",
      schema=obj({
          "files": S.files(),
          "visibility": _VIS,
      }, ["files"]))
async def plugin_upload_files(ctx, args):
    if not args.get("files"):
        raise ToolError("files must not be empty")
    files = await resolve_files(ctx, args["files"], "files", max_total=600 * 1024)
    return await ctx.post("/api/plugins/upload-files",
                          data={"visibility": args.get("visibility") or "public"},
                          files=files)


# ---------------------------------------------------------------- керування


@tool("m1_plugin_share", group="plugins", title="Плагін: видимість і посилання",
      read_only=False, idempotent=True,
      description="""
Change a plugin's marketplace visibility (uploader or admin only) and get its
share token. visibility=link creates a share token (kept if it exists);
public/private clear it. Omit visibility to just read the current token.
Returns {visibility, share_token}. public makes it visible to all users.""",
      schema=obj({"plugin_id": _PID, "visibility": _VIS}, ["plugin_id"]))
async def plugin_share(ctx, args):
    body = {}
    if args.get("visibility"):
        body["visibility"] = args["visibility"]
    return await ctx.post(_p(args["plugin_id"]) + "/share", body)


@tool("m1_plugin_verify", group="plugins", title="Плагін: верифікація (адмін)",
      read_only=False, destructive=True, idempotent=True,
      description="""
ADMIN ONLY: mark a plugin verified (or unverify with verified=false).
Verified plugins can be installed and run by ANY user, so this approves the
plugin's code for everyone - review the code first. Non-admins get not_admin.
Returns {verified}.""",
      schema=obj({"plugin_id": _PID,
                  "verified": S.bool("true = verify (default), false = revoke.")},
                 ["plugin_id"]))
async def plugin_verify(ctx, args):
    v = args.get("verified")
    return await ctx.post(_p(args["plugin_id"]) + "/verify",
                          {"verified": True if v is None else bool(v)})


@tool("m1_plugin_install", group="plugins", title="Плагін: встановити",
      read_only=False, idempotent=True,
      description="""
Install (or re-install after needs_reaccept) a plugin for the user and enable
it. The plugin's code will then RUN on the server on events (Telegram
commands, new data, daily, opening its tab) with access to the data its
permissions grant, and may send Telegram messages. accept_permissions must
equal the plugin's full permissions list (from m1_plugins_list) - this is the
user's consent, so confirm with the user. Unverified plugins install only for
their uploader/admin (plugin_unverified). Link-only plugins need share_token.""",
      schema=obj({
          "plugin_id": _PID,
          "accept_permissions": S.arr({"type": "string"},
                                      "Exactly the plugin's permissions list.",
                                      maxItems=20),
          "account_ids": _SEQS,
          "share_token": S.str("Share token for link-only plugins.", maxLength=128),
      }, ["plugin_id", "accept_permissions"]))
async def plugin_install(ctx, args):
    body: dict = {"accept_permissions": list(args.get("accept_permissions") or [])}
    if args.get("account_ids") is not None:
        body["account_seqs"] = [int(x) for x in args["account_ids"]]
    if args.get("share_token"):
        body["share_token"] = args["share_token"]
    return await ctx.post(_p(args["plugin_id"]) + "/install", body)


@tool("m1_plugin_uninstall", group="plugins", title="Плагін: видалити з моїх",
      read_only=False, destructive=True,
      description="""
Uninstall a plugin for this user: deletes the install together with the
user's plugin settings and plugin storage (data the plugin saved). The plugin
itself stays in the marketplace. Confirm with the user first.""",
      schema=obj({"plugin_id": _PID}, ["plugin_id"]))
async def plugin_uninstall(ctx, args):
    return await ctx.post(_p(args["plugin_id"]) + "/uninstall")


@tool("m1_plugin_enable", group="plugins", title="Плагін: увімкнути/вимкнути",
      read_only=False, idempotent=True,
      description="""
Enable or disable an installed plugin (keeps its settings/storage). Enabling
fails with needs_reaccept (409) if permissions changed since install - then
use m1_plugin_install again; plugin_unverified (403) if it is no longer
runnable for this user. Returns {enabled}.""",
      schema=obj({"plugin_id": _PID,
                  "enabled": S.bool("true = enable, false = disable.")},
                 ["plugin_id", "enabled"]))
async def plugin_enable(ctx, args):
    return await ctx.post(_p(args["plugin_id"]) + "/enable",
                          {"enabled": bool(args["enabled"])})


@tool("m1_plugin_settings_set", group="plugins", title="Плагін: зберегти налаштування",
      read_only=False, idempotent=True,
      description="""
Save the user's personal settings of an installed plugin. `settings` REPLACES
all values: pass every key you want to keep (read current ones with
m1_plugin_settings_get). Keys not in the plugin's settings_schema are dropped;
<=16 KB. account_ids (optional) changes which accounts the plugin uses.
Returns {settings, account_seqs}.""",
      schema=obj({
          "plugin_id": _PID,
          "settings": S.any_obj("Key -> value per settings_schema "
                                "(text/textarea: string, number, boolean, select: option)."),
          "account_ids": _SEQS,
      }, ["plugin_id", "settings"]))
async def plugin_settings_set(ctx, args):
    body: dict = {"settings": args["settings"]}
    if args.get("account_ids") is not None:
        body["account_seqs"] = [int(x) for x in args["account_ids"]]
    return await ctx.put(_p(args["plugin_id"]) + "/settings", body)


@tool("m1_plugin_ui", group="plugins", title="Плагін: запит вкладки",
      read_only=False,
      description="""
Run the plugin's on_ui hook as if the user opened its tab/widget and return
the data it produces ({ok, data}). This EXECUTES the plugin code (it may also
update its storage or queue Telegram messages). params is passed to the hook
as ctx.params. Results are cached ~3 s. Requires the plugin to be installed
and enabled.""",
      schema=obj({
          "plugin_id": _PID,
          "params": S.any_obj("Arbitrary parameters for the on_ui hook."),
      }, ["plugin_id"]))
async def plugin_ui(ctx, args):
    resp = await ctx.raw("POST", _p(args["plugin_id"]) + "/ui",
                         json={"params": args.get("params") or {}})
    try:
        body = resp.json()
    except ValueError as exc:
        raise ToolError(f"HTTP {resp.status_code}: {resp.text[:300]}") from exc
    if resp.status_code >= 400:
        err = body.get("error") if isinstance(body, dict) else body
        raise ToolError(f"HTTP {resp.status_code}: {err}")
    data = body.get("data") if isinstance(body, dict) else body
    if isinstance(data, dict) and data.get("ok") is False:
        raise ToolError(f"Plugin run failed: {data.get('error') or 'unknown error'}")
    return data


@tool("m1_plugin_delete", group="plugins", title="Плагін: видалити з маркетплейсу",
      read_only=False, destructive=True,
      description="""
Permanently delete a plugin from the marketplace (uploader or admin only):
removes its files, ALL users' installs/settings/storage, run logs and its
Telegram commands. Irreversible - confirm with the user first.""",
      schema=obj({"plugin_id": _PID}, ["plugin_id"]))
async def plugin_delete(ctx, args):
    return await ctx.delete(_p(args["plugin_id"]))


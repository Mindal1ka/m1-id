"""MCP-інструменти групи «integrations»: Telegram-сповіщення та «Додаткові»
(notify-сокет MyStat і Автооцінювання уроків).

Маршрути: app/routers/telegram.py, app/routers/extras.py. Обидва працюють
із `account_seq` — це той самий публічний номер акаунта, що й `account_id`
у m1_accounts_list, тож назовні приймаємо `account_id`.
"""
from __future__ import annotations

import base64

from app.mcp.registry import S, ToolError, ToolResult, dumps, obj, tool

_ACC_REQ = S.int("MyStat account id from m1_accounts_list (the account whose "
                 "settings to change).", minimum=1)

# Тумблери Telegram (ключ API → опис для моделі)
_TG_TOGGLES: dict[str, str] = {
    "homework_new": "Notify when a teacher adds new homework (default on).",
    "deadlines": "Homework deadline reminders 24 h and 3 h before due (default on).",
    "marks_new": "Notify about new marks/grades (default on).",
    "rating_change": "Notify when the user's rating changes (default on).",
    "schedule_week_change": "Notify about changes (substitutions) in the current week's schedule (default off).",
    "schedule_day_change": "Notify about changes in today's schedule (default off).",
    "schedule_daily": "Send today's schedule every morning at 06:00 Kyiv time (default off).",
    "leaderboard_change": "Notify when the leaderboard order changes (default off).",
    "leaderboard_mine_only": ("With leaderboard_change: true = only when MY position changes, "
                              "false = any change of order (default true)."),
    "shop_change": "Notify about new/updated products in the MyStat shop (default off).",
    "quiet_hours": ("Quiet hours 23:00-05:00 Kyiv: do not poll MyStat and do not send at night; "
                    "everything accumulated arrives in one morning batch. Also defers "
                    "auto-evaluation to the morning (default on, recommended)."),
    "auto_eval_notify": ("Notify when a lesson was rated automatically by Auto-evaluation "
                         "(see m1_extras_settings) (default off)."),
    "link_open_notify": ("Notify when someone opens a short link the user attached to homework "
                         "(M1 Provider links) (default on)."),
}


@tool("m1_telegram_status", group="integrations", title="Telegram: стан",
      description="""
Telegram notifications status: linked (bool), linked_at, bot_configured,
bot_running, bot_username, deep_link (t.me link with a one-time start payload
the user opens to link the bot; only when not linked), site_url, and
accounts[] {account_seq (= account_id), login, fio, label, status, settings}
where settings holds the per-account toggles (null = never configured, i.e.
defaults). Toggle meanings: see m1_telegram_settings. The QR image is omitted
unless include_qr=true (then returned as a PNG image).""",
      schema=obj({
          "include_qr": S.bool("Also return the linking QR code as an image "
                               "(only present while Telegram is not linked)."),
      }))
async def telegram_status(ctx, args):
    data = await ctx.get("/api/telegram/status")
    if not isinstance(data, dict):
        return data
    qr = data.pop("qr_data_uri", None)
    data["qr_available"] = bool(qr)
    if args.get("include_qr") and qr and "," in qr:
        try:
            png = base64.b64decode(qr.split(",", 1)[1])
        except ValueError:
            return data
        res = ToolResult.image(png, "image/png")
        res.content.insert(0, {"type": "text", "text": dumps(data)})
        return res
    return data


@tool("m1_telegram_settings", group="integrations", title="Telegram: налаштування",
      read_only=False, idempotent=True,
      description="""
Change Telegram notification toggles for ONE MyStat account (each account has
its own config; messages of different accounts arrive separately, prefixed with
the account login). Only the fields you pass are changed; the rest keep their
values. Requires Telegram to be linked (else telegram_not_linked). Returns the
full resulting settings object of that account.
leaderboard_scope/leaderboard_period pick ONE leaderboard slice to watch: keys
from the leaderboard tool's scopes[].key (group | stream) and
scopes[].periods[].key (month | semester | year | all_time ...); set both to ''
to watch all slices.""",
      schema=obj({
          "account_id": _ACC_REQ,
          **{k: S.bool(v) for k, v in _TG_TOGGLES.items()},
          "leaderboard_scope": S.str("Leaderboard scope key to watch (e.g. group, stream); "
                                     "'' = all slices.", maxLength=32),
          "leaderboard_period": S.str("Leaderboard period key to watch (e.g. month, "
                                      "semester, year, all_time); '' = all slices.",
                                      maxLength=32),
      }, ["account_id"]))
async def telegram_settings(ctx, args):
    body = {"account_seq": int(args["account_id"])}
    for k, v in args.items():
        if k != "account_id" and v is not None:
            body[k] = v
    if len(body) == 1:
        raise ToolError("Pass at least one setting to change")
    return await ctx.post("/api/telegram/settings", body)


@tool("m1_telegram_unlink", group="integrations", title="Telegram: відв'язати",
      read_only=False, destructive=True,
      description="""
Unlink the user's Telegram chat from M1 ID and DELETE all per-account
notification configs (all toggles are lost). Notifications stop completely
until the user re-links via the deep link / QR. Confirm with the user first.""")
async def telegram_unlink(ctx, args):
    return await ctx.post("/api/telegram/unlink")


@tool("m1_telegram_test", group="integrations", title="Telegram: тестове сповіщення",
      read_only=False,
      description="""
Send a test notification message to the user's OWN linked Telegram chat
(nobody else receives it). Optional account_id prefixes the message with that
account's login. Errors: telegram_not_linked, telegram_bot_not_running (503),
telegram_send_failed (502). Returns {sent: true}.""",
      schema=obj({"account_id": S.int("Optional MyStat account id to mention in the "
                                      "message header.", minimum=1)}))
async def telegram_test(ctx, args):
    body = {}
    if args.get("account_id") is not None:
        body["account_seq"] = int(args["account_id"])
    return await ctx.post("/api/telegram/test", body)


@tool("m1_extras_status", group="integrations", title="Додаткові: стан",
      description="""
Status of the «Extras» features per MyStat account: available (python-socketio
installed on the server), accounts[] {account_seq (= account_id), login,
socket_enabled (live MyStat notify-socket for instant updates), auto_eval
(Auto-evaluation of lessons), quiet_hours (taken from Telegram config, default
true), connected (socket currently connected), last_event_at, events,
evals_ok (this server run), pending_evals (lessons queued, e.g. during quiet
hours), last_error, last_eval {theme, teach_name, rated_at}}.""")
async def extras_status(ctx, args):
    return await ctx.get("/api/extras/status")


@tool("m1_extras_settings", group="integrations", title="Додаткові: налаштування",
      read_only=False, idempotent=True,
      description="""
Toggle Extras for ONE MyStat account; applied immediately (the socket
connection is (re)started or stopped).
- socket_enabled: keep a live connection to MyStat's notify-socket so new
  homework/marks/etc. are fetched instantly (otherwise only the ~30 min poller).
- auto_eval: Auto-evaluation — when MyStat asks to rate a finished lesson, M1 ID
  automatically rates it 5/5 (lesson and teacher, empty comment) on the user's
  behalf. This WRITES to MyStat in the user's name; enabling it also enables
  socket_enabled. During quiet hours lessons are queued and rated in the morning.
Returns {account_seq, socket_enabled, auto_eval}. Omitted fields are unchanged.""",
      schema=obj({
          "account_id": _ACC_REQ,
          "socket_enabled": S.bool("Enable/disable the live MyStat notify-socket."),
          "auto_eval": S.bool("Enable/disable automatic 5/5 lesson evaluation "
                              "(enabling also turns the socket on)."),
      }, ["account_id"]))
async def extras_settings(ctx, args):
    body = {"account_seq": int(args["account_id"])}
    for k in ("socket_enabled", "auto_eval"):
        if args.get(k) is not None:
            body[k] = bool(args[k])
    if len(body) == 1:
        raise ToolError("Pass socket_enabled and/or auto_eval")
    return await ctx.post("/api/extras/settings", body)

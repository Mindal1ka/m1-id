"""MCP-інструменти групи «customize»: розкладка віджетів Головної та
оформлення (тема/акцент/анімація).

Маршрути: app/routers/widgets.py, app/routers/appearance.py. Обидва PUT
замінюють збережену картку ЦІЛКОМ, тому інструменти запису спершу читають
поточний стан і зливають у нього лише передані поля. Фронт
(frontend/src/lib/widgets.svelte.ts, theme.svelte.ts) підтягує хмарні
значення при вході й вважає їх «останнім словом».
"""
from __future__ import annotations

from app.mcp.registry import S, ToolError, obj, tool

_WIDGET_KEYS = ["stats", "deadlines", "lessons", "marks", "activity", "news", "board"]
_DEVICES = ("phone", "tablet", "desktop")

_WIDGET_ITEM = obj({
    "key": S.enum(_WIDGET_KEYS,
                  "Widget: stats = key figures (points, homework, balances); "
                  "deadlines = nearest homework due; lessons = today's lessons; "
                  "marks = mark chips by month; activity = recent point accruals; "
                  "news = news feed; board = leaderboard (group top + my place)."),
    "span": S.int("Width in columns of a 12-column grid (12 = full width, "
                  "8 wide, 7 classic, 6 medium, 5 narrow, 4 mini).",
                  minimum=3, maximum=12),
    "h": S.int("Optional fixed card height in px (70..1000, rounded to a "
               "multiple of 8). Omit for auto height.", minimum=70, maximum=1000),
}, ["key", "span"])

_LAYOUT_LIST = S.arr(_WIDGET_ITEM, "Ordered list of widgets (top-left to "
                     "bottom-right) for this device class; widgets not listed "
                     "are hidden. Each key at most once.", maxItems=7)


@tool("m1_widgets_get", group="customize", title="Віджети Головної",
      description="""
Saved Home-page widget layouts: {layouts: {phone?, tablet?, desktop?},
updated_at}. Each device class (phone <=600 px, tablet 601-1180 px, desktop
>=1181 px) has an ordered list of {key, span, h?}: span = width in a
12-column grid (3..12), h = fixed height px (absent = auto). A missing class
means the app uses its default for that device. Widget keys: stats,
deadlines, lessons, marks, activity, news, board.""")
async def widgets_get(ctx, args):
    return await ctx.get("/api/widgets/layouts")


@tool("m1_widgets_set", group="customize", title="Змінити віджети Головної",
      read_only=False, idempotent=True,
      description="""
Set the Home-page widget layout for one or more device classes. Each given
class REPLACES that class's whole list (order = display order; omitted
widgets become hidden); classes you do not pass keep their saved value
(reset=true clears all saved classes first so the app falls back to its
defaults). Invalid items are silently dropped by the server. The open app
picks the change up on its next load. Returns the saved {layouts}.""",
      schema=obj({
          "phone": _LAYOUT_LIST,
          "tablet": _LAYOUT_LIST,
          "desktop": _LAYOUT_LIST,
          "reset": S.bool("Start from an empty saved layout (defaults) instead of "
                          "merging with the current one."),
      }))
async def widgets_set(ctx, args):
    given = {cls: args[cls] for cls in _DEVICES if args.get(cls) is not None}
    if not given and not args.get("reset"):
        raise ToolError("Pass at least one of phone/tablet/desktop (or reset=true)")
    for cls, items in given.items():
        keys = [w.get("key") for w in items]
        if len(keys) != len(set(keys)):
            raise ToolError(f"{cls}: each widget key may appear only once")
    layout: dict = {}
    if not args.get("reset"):
        cur = await ctx.get("/api/widgets/layouts")
        if isinstance(cur, dict) and isinstance(cur.get("layouts"), dict):
            layout = dict(cur["layouts"])
    for cls, items in given.items():
        layout[cls] = [{k: v for k, v in w.items() if v is not None} for w in items]
    return await ctx.put("/api/widgets/layouts", {"layout": layout})


_MODES = ["dark", "light", "neon"]
_ACCENTS = ["violet", "indigo", "ocean", "teal", "mint", "sun",
            "coral", "fire", "orchid", "amethyst", "rose", "magenta"]
_ANIMS = ["off", "fade", "rise", "slide", "pop"]


@tool("m1_appearance_get", group="customize", title="Оформлення",
      description="""
Saved appearance preferences: {pref: {mode?, accent?, anim?, hoverGlow?,
aurora?}, updated_at}. mode: dark | light | neon (base theme). accent: colour
accent (violet, indigo, ocean, teal, mint, sun, coral, fire, orchid,
amethyst, rose, magenta). anim: card entrance animation (off | fade | rise |
slide | pop). hoverGlow: glow on card hover. aurora: animated aurora
background. Missing keys = app defaults (dark, violet, rise, false, false).""")
async def appearance_get(ctx, args):
    return await ctx.get("/api/appearance")


@tool("m1_appearance_set", group="customize", title="Змінити оформлення",
      read_only=False, idempotent=True,
      description="""
Change appearance preferences; only the fields you pass are changed (merged
with the saved ones). Applied by the app on its next load (the server value
wins over the device's local choice). Returns the saved {pref}.""",
      schema=obj({
          "mode": S.enum(_MODES, "Base theme: dark, light or neon."),
          "accent": S.enum(_ACCENTS, "Accent colour palette."),
          "anim": S.enum(_ANIMS, "Card entrance animation; off disables it."),
          "hoverGlow": S.bool("Glow effect when hovering cards."),
          "aurora": S.bool("Animated aurora background."),
      }))
async def appearance_set(ctx, args):
    upd = {k: v for k, v in args.items() if v is not None}
    if not upd:
        raise ToolError("Pass at least one field to change")
    cur = await ctx.get("/api/appearance")
    pref = dict(cur.get("pref") or {}) if isinstance(cur, dict) else {}
    pref.update(upd)
    return await ctx.put("/api/appearance", {"pref": pref})

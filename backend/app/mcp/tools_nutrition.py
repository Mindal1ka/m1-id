"""MCP-інструменти групи «nutrition»: харчування FoodStep (foodstep.online).

Обгортки над /api/nutrition/* (app/routers/nutrition.py, сервіс
app/services/foodstep.py). FoodStep доступний лише користувачам, що мають
підключений акаунт MyStat філії «pl» (Полтава) — інакше всі маршрути
повертають 403 foodstep_branch_unsupported.

Харчування MyStat через сирий проксі сюди не входить (група mystat_raw).
"""
from __future__ import annotations

from app.mcp.registry import S, ToolError, ToolResult, clean, obj, tool

_SUPPLIERS = ["dumpling", "provinces"]
_SUPPLIER_DESC = ("FoodStep supplier slug: dumpling = «Полтавські Галушки», "
                  "provinces = «Провінція».")

_MAX_IMAGE_BYTES = 8 * 1024 * 1024

# Спільний опис правил замовлення (дедлайни, одна дата — одне замовлення).
_RULES = (
    "FoodStep rules: one order per date per user (a date that already has a "
    "successful order is skipped as 'already'; cancel it first to re-order). "
    "Orders must be placed in advance: the FoodStep site expects ordering for "
    "date D the day before (until ~21:00) and closes same-day ordering at 09:00 "
    "Kyiv time — so before 09:00 the earliest orderable date is today, after "
    "09:00 it is tomorrow. Never order past dates. School lunches are for "
    "school days; weekends are normally not served. Times are Europe/Kyiv."
)


def _items_schema(desc: str) -> dict:
    return S.arr(obj({
        "id": S.int("Dish id from m1_nutrition_menu (dishes[].id).", minimum=1),
        "count": S.int("Portions of this dish (default 1).", minimum=1, maximum=20),
    }, ["id"]), desc, minItems=1, maxItems=50)


def _items(args_items: list[dict]) -> list[dict]:
    return [{"id": int(i["id"]), "count": int(i.get("count") or 1)}
            for i in args_items]


# ---------------------------------------------------------------- меню / довідники


@tool("m1_nutrition_menu", group="nutrition", title="Меню FoodStep",
      description="""
Current FoodStep menu of a supplier: {supplier, supplier_title, categories:
[{name, dishes: [{id, title, price (UAH, integer), weight (e.g. "300 гр",
"150/50", "1 шт" or ""), image (site path like /content/assets/dishes/...,
or null), corex_id}]}]}. Dish `id` is what m1_nutrition_order and variations
use; the same title can appear with different ids/prices (portion sizes).
Images are NOT inlined — pass `image` to m1_nutrition_dish_image to view one.
Cached on the backend; `force` (bypass cache) only works for admins.""",
      schema=obj({
          "supplier": S.enum(_SUPPLIERS, _SUPPLIER_DESC + " Default dumpling."),
          "force": S.bool("Bypass the menu cache (admins only; ignored otherwise)."),
      }))
async def menu(ctx, args):
    data = await ctx.get("/api/nutrition/menu",
                         params=clean(args, "supplier", "force"))
    if isinstance(data, dict):
        # плаский список "dishes" дублює categories[].dishes — прибираємо
        data = {k: v for k, v in data.items() if k != "dishes"}
    return data


@tool("m1_nutrition_suppliers", group="nutrition", title="Постачальники FoodStep",
      description="""
List FoodStep suppliers: [{slug, title}] — slug is used as `supplier` in other
nutrition tools (dumpling = «Полтавські Галушки», provinces = «Провінція»).""")
async def suppliers(ctx, args):
    return await ctx.get("/api/nutrition/suppliers")


@tool("m1_nutrition_dish_image", group="nutrition", title="Фото страви",
      description="""
Fetch a dish photo from FoodStep and return it as an image. `src` is the
dish's `image` path from m1_nutrition_menu (must start with /content/).""",
      schema=obj({
          "src": S.str("Image path from m1_nutrition_menu, e.g. /content/assets/dishes/x.jpg.",
                       minLength=10, maxLength=300, pattern=r"^/content/"),
      }, ["src"]))
async def dish_image(ctx, args):
    src = str(args["src"]).strip()
    if ".." in src:
        raise ToolError("src must not contain '..'")
    data, mime, _ = await ctx.binary("/api/nutrition/img", params={"src": src})
    if len(data) > _MAX_IMAGE_BYTES:
        raise ToolError("Image is too large for MCP")
    if not mime.startswith("image/"):
        raise ToolError(f"Unexpected content type: {mime}")
    return ToolResult.image(data, mime, caption=src)


# ---------------------------------------------------------------- налаштування


@tool("m1_nutrition_config", group="nutrition", title="Налаштування харчування",
      description="""
FoodStep settings of the user: supplier (default for orders), password_set
(bool; the password itself is never returned), auto {enabled, mode
(random | fixed), fixed_variation_id, order_time "HH:MM", notify_minutes,
allow_weekends, skip_dates [YYYY-MM-DD]}, plus variations (saved dish sets,
same as m1_nutrition_variations). Check password_set before ordering.""")
async def config(ctx, args):
    return await ctx.get("/api/nutrition/config")


@tool("m1_nutrition_config_update", group="nutrition", title="Змінити налаштування харчування",
      read_only=False, idempotent=True,
      description="""
Update FoodStep settings; only the given fields change. Auto-order: when
enabled, the server orders daily at `order_time` (Kyiv, must be <= 08:00 since
FoodStep closes same-day orders at 09:00) for the next orderable date, using a
saved variation — mode random = random variation each day, fixed = always
`fixed_variation_id`. A Telegram warning is sent `notify_minutes` before.
Weekends are skipped unless allow_weekends; dates in skip_dates are skipped
(skip_dates REPLACES the whole list). Returns the updated config.""",
      schema=obj({
          "supplier": S.enum(_SUPPLIERS, "Default supplier. " + _SUPPLIER_DESC),
          "auto_enabled": S.bool("Enable/disable daily auto-ordering."),
          "auto_mode": S.enum(["random", "fixed"],
                              "random = random saved variation; fixed = fixed_variation_id."),
          "fixed_variation_id": S.int("Variation id (m1_nutrition_variations) for fixed mode.",
                                      minimum=1),
          "order_time": S.str("Auto-order time HH:MM (Kyiv), not later than 08:00.",
                              pattern=r"^\d{2}:\d{2}$"),
          "notify_minutes": S.int("Minutes before order_time to send the Telegram warning.",
                                  minimum=0, maximum=720),
          "allow_weekends": S.bool("Also auto-order for Saturday/Sunday."),
          "skip_dates": S.arr(S.date(), "Dates (YYYY-MM-DD) auto-order must skip. "
                              "Replaces the stored list; pass [] to clear.", maxItems=366),
      }))
async def config_update(ctx, args):
    body = clean(args)
    if not body:
        raise ToolError("Nothing to update: pass at least one field")
    return await ctx.put("/api/nutrition/config", body)


@tool("m1_nutrition_password_set", group="nutrition", title="Пароль FoodStep",
      read_only=False,
      description="""
Save the user's FoodStep ordering password (stored encrypted on the server,
needed for ordering/cancelling; FoodStep does not verify it until an order is
placed). Only call when the user explicitly gives the password for this. The
response only confirms password_set — never repeat the password back.""",
      schema=obj({
          "password": S.str("FoodStep password (4-64 chars).", minLength=4, maxLength=64),
      }, ["password"]))
async def password_set(ctx, args):
    await ctx.post("/api/nutrition/password", {"password": args["password"]})
    # маску (довжину пароля) теж не повертаємо
    return {"password_set": True}


# ---------------------------------------------------------------- варіації


@tool("m1_nutrition_variations", group="nutrition", title="Варіації обідів",
      description="""
Saved dish sets ("variations") used by auto-order and for quick manual orders:
[{id, name, supplier, items: [{id (dish id), count}]}]. Resolve dish names via
m1_nutrition_menu of the variation's supplier.""")
async def variations(ctx, args):
    return await ctx.get("/api/nutrition/variations")


@tool("m1_nutrition_variation_create", group="nutrition", title="Створити варіацію",
      read_only=False,
      description="""
Save a new variation (named dish set) for auto-order / quick ordering. Dish ids
must come from m1_nutrition_menu of the same supplier (not validated here —
an unknown id makes the later order fail). If supplier is omitted, the
user's default supplier is used. Returns {id, name, supplier, items}.""",
      schema=obj({
          "name": S.str("Variation name.", minLength=1, maxLength=64),
          "items": _items_schema("Dishes in this set."),
          "supplier": S.enum(_SUPPLIERS, _SUPPLIER_DESC + " Default: user's supplier."),
      }, ["name", "items"]))
async def variation_create(ctx, args):
    body = {"name": args["name"], "items": _items(args["items"])}
    if args.get("supplier"):
        body["supplier"] = args["supplier"]
    return await ctx.post("/api/nutrition/variations", body)


@tool("m1_nutrition_variation_delete", group="nutrition", title="Видалити варіацію",
      read_only=False, destructive=True,
      description="""
Delete a saved variation by id (m1_nutrition_variations). If it is the
fixed_variation_id of auto-order, auto-order falls back to a random one.
Irreversible — confirm with the user.""",
      schema=obj({"variation_id": S.int("Variation id.", minimum=1)}, ["variation_id"]))
async def variation_delete(ctx, args):
    return await ctx.delete(f"/api/nutrition/variations/{int(args['variation_id'])}")


# ---------------------------------------------------------------- замовлення


@tool("m1_nutrition_order", group="nutrition", title="Замовити обід",
      read_only=False, destructive=True,
      description=f"""
Place a REAL paid food order on FoodStep for one or more dates (same dishes
for each date). Requires a saved FoodStep password (m1_nutrition_config
password_set). Prices/titles are taken from the server menu by dish id.
Returns {{results: [{{date, ok, status ("already" | FoodStep status like
Success/Error), message, total (UAH)}}]}} — check `ok` per date.
{_RULES} Confirm dishes, dates and total with the user before calling.""",
      schema=obj({
          "dates": S.arr(S.date("Order date YYYY-MM-DD."),
                         "Dates to order for (1-31).", minItems=1, maxItems=31),
          "items": _items_schema("Dishes to order for each date."),
          "supplier": S.enum(_SUPPLIERS, _SUPPLIER_DESC + " Default: user's supplier."),
      }, ["dates", "items"]))
async def order(ctx, args):
    body = {"dates": list(args["dates"]), "items": _items(args["items"])}
    if args.get("supplier"):
        body["supplier"] = args["supplier"]
    return await ctx.post("/api/nutrition/order", body)


@tool("m1_nutrition_order_cancel", group="nutrition", title="Скасувати замовлення",
      read_only=False, destructive=True,
      description="""
Cancel the successful order for a date (today or future; past dates are
rejected). Sends a cancel request to FoodStep and always marks the order as
cancelled locally (so auto-order won't re-order that date). Returns
{cancelled, remote (FoodStep confirmed), remote_status, note}; if remote is
false, tell the user to verify on foodstep.online. Confirm with the user.""",
      schema=obj({"date": S.date("Order date to cancel, YYYY-MM-DD.")}, ["date"]))
async def order_cancel(ctx, args):
    return await ctx.delete("/api/nutrition/order", params={"date": args["date"]})


@tool("m1_nutrition_orders", group="nutrition", title="Історія замовлень",
      description="""
Order log (newest date first): [{date, supplier, supplier_title, items
[{id, count, title, price}], total (UAH), source (manual | auto), status
(ok | failed | cancelled), created_at}].""",
      schema=obj({"limit": S.int("Max orders (default 60).", minimum=1, maximum=200)}))
async def orders(ctx, args):
    return await ctx.get("/api/nutrition/orders", params=clean(args, "limit"))


@tool("m1_nutrition_calendar", group="nutrition", title="Календар замовлень",
      description="""
Ordered and cancelled dates of a month: {ordered: {"YYYY-MM-DD": {total,
supplier}}, cancelled: {...same shape}}. Use it to see which dates already
have an order before calling m1_nutrition_order.""",
      schema=obj({"month": S.month()}, ["month"]))
async def calendar(ctx, args):
    return await ctx.get("/api/nutrition/calendar", params={"month": args["month"]})

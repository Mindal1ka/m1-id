"""MCP-інструменти групи «school»: оплати, гуртки, контакти, нагороди,
магазин, QR-код студента, фото викладачів.

Обгортки над /api/app/* (routers/app_api.py, services/app_data.py) і
/api/teacher-photos/{key} (routers/teacher_photos.py).
Валюти MyStat (services/app_data._CURRENCY_MAP): COI → "coins" (монети),
DIA → "cristals" (кристали), BEV → "beavers" (бобри).
"""
from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import quote

from app.mcp.registry import S, ToolError, ToolResult, clean, obj, tool

# Ліміти «написати директору/викладачу» — як у routers/app_api.py
MAX_CONTACT_SUBJECT = 200
MAX_CONTACT_MESSAGE = 2000

_FORCE = S.bool(
    "true = bypass the M1 ID cache and fetch fresh data from MyStat "
    "(slower). Default false.")

_CURRENCIES = (
    "Currencies: \"coins\" (MyStat coins, code COI), \"cristals\" (MyStat "
    "crystals/diamonds, code DIA; spelled 'cristals' in the API), \"beavers\" "
    "(avatar-award currency, code BEV).")

_PHOTO_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
_DATA_URL_RE = re.compile(r"^data:(image/[A-Za-z0-9.+-]+);base64,(.*)$", re.DOTALL)


def _q(args: dict, *keys: str) -> dict:
    """Query-параметри: account_id → __account (номер акаунта з m1_accounts_list)."""
    out = clean(args, *keys)
    if args.get("account_id") is not None:
        out["__account"] = int(args["account_id"])
    return out


# ------------------------------------------------------------------ оплати


@tool("m1_payments_get", group="school", title="Оплати за навчання",
      description="""
Tuition payment info for the student (money in UAH, not school currencies):
full_name, one_c_code (contract code), online_link / instruction_link (where to
pay), student_cost, is_debtor (true = MyStat shows the "please pay" debt banner;
from critical_debtor_status), recommended_payment (suggested next payment amount,
NOT necessarily a debt; 0 = nothing due), next_date (pay_date_start, when the
next payment is expected), next_critical (raw MyStat date_critical; meaning not
confirmed), debtor_status (raw, not used by the official app), history [{date, amount, currency, description}] and schedule (raw
MyStat payment schedule). Read-only; payments themselves are made outside M1 ID.""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def payments_get(ctx, args):
    return await ctx.get("/api/app/payments", params=_q(args, "force"))


# ------------------------------------------------------------------ гуртки


@tool("m1_clubs_list", group="school", title="Гуртки",
      description="""
Branch clubs (extracurricular groups): clubs [{id, name, category, sub_type,
cost, debt, address, description, status, schedules [{day (Ukrainian weekday),
from, to (HH:MM)}], teachers [names], abonements (raw subscription options with
their ids)}], abonements (the student's subscriptions), balance (club balance),
transactions (raw). The feature may be disabled on this server — then the call
fails with 404 clubs_disabled.""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def clubs_list(ctx, args):
    return await ctx.get("/api/app/clubs", params=_q(args, "force"))


@tool("m1_club_buy", group="school", title="Купити абонемент гуртка",
      read_only=False, destructive=True,
      description="""
Buy a club subscription (abonement) in MyStat — SPENDS the student's money /
club balance. club_id and abonement_id come from m1_clubs_list
(clubs[].id and clubs[].abonements[].id). Confirm price and choice with the
user first. MyStat errors (e.g. not enough balance) are returned as errors.""",
      schema=obj({
          "club_id": S.int("Club id (clubs[].id from m1_clubs_list).", minimum=1),
          "abonement_id": S.int("Abonement id from clubs[].abonements of that club.",
                                minimum=1),
          "account_id": S.account(),
      }, ["club_id", "abonement_id"]))
async def club_buy(ctx, args):
    return await ctx.post("/api/app/clubs/buy",
                          {"club_id": int(args["club_id"]),
                           "abonement_id": int(args["abonement_id"])},
                          params=_q(args))


# ------------------------------------------------------------------ контакти


@tool("m1_contacts_get", group="school", title="Контакти філії",
      description="""
Branch contacts as returned by MyStat (address, phones, social links, academic
office…) plus: director {name, role, photo} and teach_contacts [{id_teach,
fio_teach, …, photo}]. `photo` is an M1 ID path "/api/teacher-photos/<key>" or
null — pass it (or the <key>) to m1_teacher_photo_get to see the picture.
Use id_teach as `teacher_id` in m1_contacts_send.""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def contacts_get(ctx, args):
    return await ctx.get("/api/app/contacts", params=_q(args, "force"))


@tool("m1_contacts_send", group="school", title="Написати директору / викладачу",
      read_only=False, destructive=True,
      description=f"""
SEND a message via MyStat to the branch director (target "ceo") or to a teacher
(target "teach", requires teacher_id = numeric id_teach from m1_contacts_get).
Real people receive it and it cannot be recalled — only send text the user
explicitly wrote/approved. subject 3-{MAX_CONTACT_SUBJECT} chars, message
3-{MAX_CONTACT_MESSAGE} chars. Rate limit: 5 messages per 10 minutes.""",
      schema=obj({
          "target": S.enum(["ceo", "teach"],
                           "Recipient: ceo = branch director, teach = a teacher."),
          "subject": S.str("Subject.", minLength=3, maxLength=MAX_CONTACT_SUBJECT),
          "message": S.str("Message text.", minLength=3, maxLength=MAX_CONTACT_MESSAGE),
          "teacher_id": S.int("Teacher id_teach from m1_contacts_get "
                              "(required when target=teach).",
                              minimum=1, maximum=999_999_999_999),
          "account_id": S.account(),
      }, ["target", "subject", "message"]))
async def contacts_send(ctx, args):
    target = args["target"]
    subject = str(args["subject"]).strip()
    message = str(args["message"]).strip()
    if len(subject) < 3 or len(message) < 3:
        raise ToolError("subject and message must have at least 3 non-space characters")
    body: dict = {"subject": subject, "message": message, "target": target}
    if target == "teach":
        if args.get("teacher_id") is None:
            raise ToolError("teacher_id is required when target=teach "
                            "(id_teach from m1_contacts_get)")
        body["teacher"] = str(int(args["teacher_id"]))
    return await ctx.post("/api/app/contacts/send", body, params=_q(args))


@tool("m1_teacher_photo_get", group="school", title="Фото викладача",
      description="""
Return a teacher's photo as an image. `key` comes from the `photo` field
("/api/teacher-photos/<key>") of m1_contacts_get (director.photo and
teach_contacts[].photo); "director" is the director's photo. M1 ID collects these
photos in the background from MyStat marks/homework responses, so many teachers
have photo=null — then there is no picture. A full "/api/teacher-photos/<key>"
path is accepted too.""",
      schema=obj({
          "key": S.str("Photo key (or the full /api/teacher-photos/<key> path).",
                       minLength=4, maxLength=80),
      }, ["key"]))
async def teacher_photo_get(ctx, args):
    key = str(args["key"]).strip()
    key = key.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if not _PHOTO_KEY_RE.fullmatch(key):
        raise ToolError("Invalid photo key: use the value from the `photo` "
                        "field of m1_contacts_get")
    data, mime, _ = await ctx.binary(f"/api/teacher-photos/{quote(key, safe='')}")
    if not mime.startswith("image/"):
        raise ToolError(f"Unexpected content type {mime}")
    return ToolResult.image(data, mime)


# ------------------------------------------------------------------ нагороди


@tool("m1_awards_get", group="school", title="Нагороди (аватар)",
      description=f"""
Avatar awards shop: beavers (current beaver balance, int) and categories
[{{key (e.g. body, mouth…), items [{{id, img (URL), price, currency ("BEV" =
beavers), purchased, equipped, free}}]}}]. Use item ids with m1_awards_buy /
m1_awards_equip. {_CURRENCIES}""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def awards_get(ctx, args):
    return await ctx.get("/api/app/awards", params=_q(args, "force"))


@tool("m1_awards_buy", group="school", title="Купити предмети аватара",
      read_only=False, destructive=True,
      description="""
Buy avatar items for beavers — SPENDS the student's beavers (irreversible).
item ids from m1_awards_get (categories[].items[].id, not yet purchased).
Check the beaver balance and confirm with the user first. MyStat errors
(e.g. not enough beavers) are returned as errors.""",
      schema=obj({
          "items": S.arr({"type": "integer", "minimum": 1},
                         "Item ids to buy.", minItems=1, maxItems=50),
          "account_id": S.account(),
      }, ["items"]))
async def awards_buy(ctx, args):
    return await ctx.post("/api/app/awards/buy",
                          {"items": [int(x) for x in args["items"]]},
                          params=_q(args))


@tool("m1_awards_equip", group="school", title="Надіти предмет аватара",
      read_only=False, idempotent=True,
      description="""
Equip (put on) an already purchased or free avatar item; it replaces the item
of the same category. item_id from m1_awards_get. Spends nothing.""",
      schema=obj({
          "item_id": S.int("Item id from m1_awards_get.", minimum=1),
          "account_id": S.account(),
      }, ["item_id"]))
async def awards_equip(ctx, args):
    return await ctx.post("/api/app/awards/equip", {"item_id": int(args["item_id"])},
                          params=_q(args))


# ------------------------------------------------------------------ магазин


_SHOP_PAY_RULE = (
    "HOW PAYMENT WORKS (as in the official MyStat app): a product usually has "
    "SEVERAL bonus prices, e.g. 231 coins + 99 cristals. Paying with bonuses "
    "charges ALL of them TOGETHER - the student needs enough of EACH currency; "
    "it is NOT a choice of one currency. A discounted price (type=discount, "
    "old_price) already replaces the regular one. online_prices (real money, "
    "e.g. uah) are the only alternative ('or'), payable only in the official "
    "MyStat app - not via M1 ID.")


def _shop_for_ai(data):
    """Прибирає поля, що збивали модель: верхні price/currency товару (лише
    ПЕРША з цін) і total/currency замовлення (теж перша валюта), а також
    min_price (офіційний клієнт його не використовує). Додає pay_rule."""
    if not isinstance(data, dict):
        return data
    prods = []
    for p in data.get("products") or []:
        if not isinstance(p, dict):
            continue
        q = {k: v for k, v in p.items() if k not in ("price", "min_price", "currency")}
        q["prices"] = [{k: v for k, v in x.items() if k != "min_price"}
                       for x in (p.get("prices") or []) if isinstance(x, dict)]
        prods.append(q)
    orders = []
    for o in data.get("orders") or []:
        if not isinstance(o, dict):
            continue
        q = {k: v for k, v in o.items() if k not in ("total", "currency")}
        q["items"] = [{k: v for k, v in it.items() if k not in ("price", "currency")}
                      for it in (o.get("items") or []) if isinstance(it, dict)]
        orders.append(q)
    return {"pay_rule": _SHOP_PAY_RULE, **{k: v for k, v in data.items()
                                            if k not in ("products", "orders")},
            "products": prods, "orders": orders}


@tool("m1_shop_get", group="school", title="Магазин MyStat",
      description=f"""
MyStat bonus shop: products [{{id, title, text, image, quantity (stock),
prices [{{price, currency, type (default|discount), old_price?, until?}}],
online_prices [{{price, currency}}], properties [{{name, value}}]}}] and my orders
[{{id, uuid, status, status_label, cancelled, archived, created_at (YYYY-MM-DD),
can_discard, items [{{product_id, title, quantity, prices}}], totals [{{price,
currency}}]}}]. Order status: 1 = awaiting approval, 3 = reserved, 2|5 = cancelled, 4 = received.
{_SHOP_PAY_RULE}
To check affordability compare EVERY price with the matching balance
(m1_dashboard balances / m1_activity). {_CURRENCIES}""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def shop_get(ctx, args):
    return _shop_for_ai(await ctx.get("/api/app/shop", params=_q(args, "force")))


@tool("m1_shop_order_create", group="school", title="Замовити товар у магазині",
      read_only=False, destructive=True,
      description="""
Order a product from the MyStat shop, paying with bonuses (merchant Gaming).
SPENDS ALL of the product's bonus prices at once, times quantity - e.g.
231 coins AND 99 cristals - so the student needs enough of every currency.
There is no way to choose a single currency; online (money) payment is only
possible in the official MyStat app. product_id from m1_shop_get. Tell the user
the full combined cost and confirm first. MyStat errors (e.g. not enough coins,
out of stock) are returned as errors.""",
      schema=obj({
          "product_id": S.int("Product id from m1_shop_get.", minimum=1),
          "quantity": S.int("Quantity, 1-10 (default 1).", minimum=1, maximum=10),
          "account_id": S.account(),
      }, ["product_id"]))
async def shop_order_create(ctx, args):
    params = _q(args)
    params["product_id"] = int(args["product_id"])
    params["quantity"] = int(args.get("quantity") or 1)
    return await ctx.post("/api/app/shop/order", params=params)


@tool("m1_shop_order_cancel", group="school", title="Скасувати замовлення",
      read_only=False, destructive=True,
      description="""
Cancel (discard) a shop order by its uuid (orders[].uuid from m1_shop_get; only
orders with can_discard=true). Irreversible; the currency is returned by
MyStat according to its rules.""",
      schema=obj({
          "uuid": S.str("Order uuid from m1_shop_get.", minLength=1, maxLength=100),
          "account_id": S.account(),
      }, ["uuid"]))
async def shop_order_cancel(ctx, args):
    uuid = str(args["uuid"]).strip()
    if not uuid or "/" in uuid:
        raise ToolError("uuid must be orders[].uuid from m1_shop_get")
    return await ctx.delete(f"/api/app/shop/order/{quote(uuid, safe='')}",
                            params=_q(args))


# ------------------------------------------------------------------ QR


@tool("m1_student_qr", group="school", title="QR-код студента",
      description="""
Return the student's personal MyStat QR code (used to enter the school /
identify the student) as a PNG image. Show it to the user; do not share it with
third parties.""",
      schema=obj({"account_id": S.account(), "force": _FORCE}))
async def student_qr(ctx, args):
    data = await ctx.get("/api/app/qr", params=_q(args, "force"))
    qr = data.get("qr") if isinstance(data, dict) else None
    if isinstance(qr, str):
        m = _DATA_URL_RE.match(qr.strip())
        if m:
            try:
                raw = base64.b64decode(m.group(2), validate=False)
            except (binascii.Error, ValueError):
                raw = b""
            if raw:
                return ToolResult.image(raw, m.group(1), "Student QR code")
    return data

"""Реєстр MCP-інструментів M1 ID.

Кожен інструмент — тонка обгортка над наявним HTTP-API бекенда: обробник
отримує `ToolContext` і викликає маршрути `/api/...` in-process через
`ctx.get/post/put/patch/delete` (див. app/mcp/internal.py). Так уся
валідація, ліміти, права й нормалізація відповідей лишаються в одному місці.

Оголошення інструмента:

    from app.mcp.registry import tool, S, obj

    @tool("m1_schedule", group="study", title="Розклад",
          description="...",
          schema=obj({"date": S.date("..."), "account_id": S.account()}))
    async def schedule(ctx, args):
        return await ctx.get("/api/app/schedule", params=args)

Правила:
- `read_only=True` (дефолт) — інструмент нічого не змінює. Для дій —
  `read_only=False` (+ `destructive=True`, якщо видаляє/витрачає/надсилає).
  Ключ у режимі «лише читання» не бачить і не може викликати не-read_only.
- Обробник повертає JSON-сумісні дані (їх серіалізує сервер) або
  `ToolResult` для зображень/файлів.
- Помилку для моделі — `raise ToolError("людський текст")`.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

# ------------------------------------------------------------------ групи


@dataclass(frozen=True)
class Group:
    key: str
    title: str          # для UI (українською)
    description: str    # для UI (українською)
    default: bool = True
    sensitive: bool = False


GROUPS: dict[str, Group] = {}


def _group(key: str, title: str, description: str, *, default: bool = True,
           sensitive: bool = False) -> None:
    GROUPS[key] = Group(key, title, description, default, sensitive)


_group("account", "Профіль і акаунти",
       "Профіль M1 ID, підключені акаунти MyStat, синхронізація, сеанси.")
_group("study", "Навчання",
       "Головна, розклад, оцінки, домашні завдання, активність, прогрес, рейтинг, новини.")
_group("school", "Школа",
       "Оплати, гуртки, контакти, нагороди, магазин, QR-код.")
_group("nutrition", "Харчування",
       "Меню FoodStep, замовлення, календар, варіації.")
_group("notes", "Нотатки", "Нотатки M1 ID.")
_group("files", "Файли й посилання",
       "Файли нотаток і короткі посилання M1 Provider.")
_group("vault", "Паролі",
       "Сховище паролів. Модель бачитиме ваші паролі — вмикайте свідомо.",
       default=False, sensitive=True)
_group("integrations", "Telegram і Додаткові",
       "Сповіщення Telegram, автооцінювання та інші налаштування «Додаткових».")
_group("plugins", "Плагіни",
       "Список, встановлення, налаштування й запуски плагінів.", default=False)
_group("customize", "Вигляд",
       "Розкладка віджетів і налаштування вигляду.")
_group("mystat_raw", "MyStat напряму",
       "Сирі запити до API MyStat (для всього, чого немає в інших інструментах).",
       default=False)


def default_groups() -> list[str]:
    return [g.key for g in GROUPS.values() if g.default]


# ------------------------------------------------------------------ помилки / результат


class ToolError(Exception):
    """Помилка виконання інструмента: потрапляє моделі як isError=true."""


@dataclass
class ToolResult:
    """Явний результат: довільні MCP content-блоки (+ structuredContent)."""
    content: list[dict]
    structured: dict | None = None

    @staticmethod
    def image(data: bytes, mime: str, caption: str | None = None) -> "ToolResult":
        blocks: list[dict] = []
        if caption:
            blocks.append({"type": "text", "text": caption})
        blocks.append({"type": "image", "mimeType": mime,
                       "data": base64.b64encode(data).decode()})
        return ToolResult(blocks)

    @staticmethod
    def blob(data: bytes, mime: str, uri: str, caption: str | None = None) -> "ToolResult":
        blocks: list[dict] = []
        if caption:
            blocks.append({"type": "text", "text": caption})
        blocks.append({"type": "resource", "resource": {
            "uri": uri, "mimeType": mime,
            "blob": base64.b64encode(data).decode()}})
        return ToolResult(blocks)

    @staticmethod
    def text(text: str) -> "ToolResult":
        return ToolResult([{"type": "text", "text": text}])


# ------------------------------------------------------------------ інструменти

Handler = Callable[[Any, dict], Awaitable[Any]]


@dataclass
class Tool:
    name: str
    title: str
    description: str
    group: str
    schema: dict
    handler: Handler
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = False

    def descriptor(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": (self.destructive if not self.read_only else False),
                "idempotentHint": (True if self.read_only else self.idempotent),
                # MyStat/FoodStep — зовнішні системи
                "openWorldHint": True,
            },
        }


TOOLS: dict[str, Tool] = {}


def tool(name: str, *, group: str, title: str, description: str,
         schema: dict | None = None, read_only: bool = True,
         destructive: bool = False, idempotent: bool = False):
    """Декоратор реєстрації інструмента."""
    if group not in GROUPS:
        raise ValueError(f"unknown MCP group {group!r} for tool {name!r}")
    if not name.startswith("m1_") or not name.replace("_", "").isalnum():
        raise ValueError(f"MCP tool name must be m1_<snake_case>: {name!r}")

    def deco(fn: Handler) -> Handler:
        if name in TOOLS:
            raise ValueError(f"duplicate MCP tool {name!r}")
        TOOLS[name] = Tool(
            name=name, title=title, description=description.strip(),
            group=group, schema=schema or obj({}), handler=fn,
            read_only=read_only, destructive=destructive, idempotent=idempotent,
        )
        return fn

    return deco


# ------------------------------------------------------------------ JSON Schema-хелпери


def obj(props: dict[str, dict], required: list[str] | tuple[str, ...] = ()) -> dict:
    out: dict = {"type": "object", "properties": props,
                 "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


class S:
    """Короткі конструктори властивостей JSON Schema."""

    @staticmethod
    def str(desc: str, **kw) -> dict:
        return {"type": "string", "description": desc, **kw}

    @staticmethod
    def int(desc: str, **kw) -> dict:
        return {"type": "integer", "description": desc, **kw}

    @staticmethod
    def num(desc: str, **kw) -> dict:
        return {"type": "number", "description": desc, **kw}

    @staticmethod
    def bool(desc: str, **kw) -> dict:
        return {"type": "boolean", "description": desc, **kw}

    @staticmethod
    def enum(values: list, desc: str, **kw) -> dict:
        t = "integer" if all(isinstance(v, int) for v in values) else "string"
        return {"type": t, "enum": list(values), "description": desc, **kw}

    @staticmethod
    def date(desc: str = "Date YYYY-MM-DD.") -> dict:
        return {"type": "string", "format": "date",
                "pattern": r"^\d{4}-\d{2}-\d{2}$", "description": desc}

    @staticmethod
    def month(desc: str = "Month YYYY-MM.") -> dict:
        return {"type": "string", "pattern": r"^\d{4}-(0[1-9]|1[0-2])$",
                "description": desc}

    @staticmethod
    def arr(items: dict, desc: str, **kw) -> dict:
        return {"type": "array", "items": items, "description": desc, **kw}

    @staticmethod
    def obj(props: dict, desc: str, required: list[str] | tuple[str, ...] = (),
            additional: bool = False) -> dict:
        o = obj(props, required)
        o["description"] = desc
        o["additionalProperties"] = additional
        return o

    @staticmethod
    def any_obj(desc: str) -> dict:
        return {"type": "object", "description": desc, "additionalProperties": True}

    @staticmethod
    def account() -> dict:
        return {"type": "integer", "minimum": 1, "description": (
            "Which linked MyStat account to use (account_id from "
            "m1_accounts_list). Omit for the user's primary account.")}

    @staticmethod
    def file_item(desc: str = "One file.") -> dict:
        """Один файл з одного з джерел (див. app/mcp/uploads.py resolve_files)."""
        return S.obj({
            "name": {"type": "string", "maxLength": 200, "description": (
                "File name with extension. Optional for upload_id/url "
                "(defaults to the uploaded / URL file name).")},
            "upload_id": {"type": "string", "pattern": r"^up_[A-Za-z0-9_-]{22}$",
                          "description": (
                "PREFERRED for binary or anything over a few KB: id from the "
                "upload_url of m1_upload_url (upload the bytes from code with "
                "curl/python first).")},
            "text": {"type": "string", "maxLength": 5_000_000, "description": (
                "UTF-8 text content of a text file (.txt, .py, .md, .html...). "
                "No base64 needed.")},
            "url": {"type": "string", "maxLength": 2048, "description": (
                "Public http(s) URL; the server downloads it (private/local "
                "addresses are refused).")},
            "content_base64": {"type": "string", "description": (
                "Legacy: standard base64 of the bytes. Only for tiny files; "
                "NEVER retype or invent base64 by hand.")},
            "mime": {"type": "string", "maxLength": 120,
                     "description": "MIME type (optional)."},
        }, desc)

    @staticmethod
    def files(desc: str = "") -> dict:
        """Файли для завантаження: upload_id | text | url | content_base64."""
        return {"type": "array", "description": (desc or (
            "Files to upload. Each item gives exactly ONE source: upload_id "
            "(preferred for binary/large files: call m1_upload_url, upload "
            "from code with curl/python, pass the returned upload_id), text "
            "(UTF-8 text file + name), url (public http(s) file), or "
            "content_base64 (tiny files only). Do NOT inline base64 by hand."
            )),
            "items": S.file_item()}


def decode_files(items: list[dict] | None, field_name: str = "files",
                 max_total: int = 60 * 1024 * 1024) -> list[tuple[str, tuple[str, bytes, str]]]:
    """[{name, content_base64, mime}] → список для httpx `files=`."""
    out: list[tuple[str, tuple[str, bytes, str]]] = []
    total = 0
    for i, it in enumerate(items or []):
        name = str(it.get("name") or f"file{i + 1}").strip()[:200] or f"file{i + 1}"
        try:
            data = base64.b64decode(str(it.get("content_base64") or ""), validate=False)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"File '{name}': content_base64 is not valid base64") from exc
        total += len(data)
        if total > max_total:
            raise ToolError("Files are too large in total")
        mime = str(it.get("mime") or "application/octet-stream")
        out.append((field_name, (name, data, mime)))
    return out


def clean(args: dict, *keys: str) -> dict:
    """Лише задані (не None) ключі з args — зручно для query-параметрів."""
    src = args if not keys else {k: args.get(k) for k in keys}
    return {k: v for k, v in src.items() if v is not None}


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)

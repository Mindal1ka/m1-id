"""MCP-сервер M1 ID (Model Context Protocol).

- registry.py — реєстр інструментів, групи, JSON Schema-хелпери;
- internal.py — in-process виклики /api/* від імені власника ключа;
- server.py   — транспорт Streamable HTTP на /mcp/<ключ>;
- keys.py     — ключі й налаштування доступу;
- tools_*.py  — самі інструменти (імпортуються нижче, реєструються декоратором).
"""
from __future__ import annotations

import importlib
import logging
import pkgutil

_log = logging.getLogger("m1id.mcp")


def load_tools() -> int:
    """Імпортує всі app/mcp/tools_*.py. Повертає кількість інструментів."""
    from app.mcp.registry import TOOLS

    for mod in pkgutil.iter_modules(__path__):
        if mod.name.startswith("tools_"):
            try:
                importlib.import_module(f"{__name__}.{mod.name}")
            except Exception:  # fail-soft: зламаний модуль не валить увесь API
                _log.exception("MCP: не вдалося завантажити %s", mod.name)
    return len(TOOLS)

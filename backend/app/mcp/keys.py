"""MCP-ключі: створення, ротація, налаштування, пошук за ключем з URL."""
from __future__ import annotations

import json
import secrets
from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.clock import naive_utcnow
from app.core.security import decrypt_secret, encrypt_secret, hash_token
from app.db.models import McpKey
from app.mcp.registry import GROUPS, TOOLS, default_groups

KEY_PREFIX = "m1mcp_"
ACCESS_MODES = ("read", "write")


def new_key() -> str:
    # 32 байти ентропії, url-safe (ключ живе в шляху URL)
    return KEY_PREFIX + secrets.token_urlsafe(32)


def looks_like_key(key: str) -> bool:
    return (key.startswith(KEY_PREFIX) and 30 <= len(key) <= 120
            and all(c.isascii() and (c.isalnum() or c in "-_") for c in key))


def get_row(db: Session, user_id: int) -> McpKey | None:
    return db.query(McpKey).filter(McpKey.user_id == user_id).first()


def find_by_key(db: Session, key: str) -> McpKey | None:
    """Живий (увімкнений) ключ за значенням з URL або None."""
    key = (key or "").strip()
    if not looks_like_key(key):
        return None
    row = db.query(McpKey).filter(McpKey.key_hash == hash_token(key)).first()
    if row is None or not row.enabled:
        return None
    return row


def enabled_groups(row: McpKey) -> list[str]:
    if not row.groups_json:
        return default_groups()
    try:
        groups = json.loads(row.groups_json)
    except ValueError:
        return default_groups()
    return [g for g in groups if g in GROUPS]


def enable(db: Session, user_id: int) -> McpKey:
    row = get_row(db, user_id)
    if row is None:
        key = new_key()
        row = McpKey(user_id=user_id, key_hash=hash_token(key),
                     key_enc=encrypt_secret(key), enabled=True, access="read",
                     groups_json=json.dumps(default_groups()))
        db.add(row)
    else:
        row.enabled = True
    db.commit()
    db.refresh(row)
    return row


def disable(db: Session, user_id: int) -> McpKey | None:
    row = get_row(db, user_id)
    if row is not None:
        row.enabled = False
        db.commit()
    return row


def rotate(db: Session, user_id: int) -> McpKey:
    row = get_row(db, user_id)
    if row is None:
        return enable(db, user_id)
    key = new_key()
    row.key_hash = hash_token(key)
    row.key_enc = encrypt_secret(key)
    row.created_at = naive_utcnow()
    row.last_used_at = None
    row.last_client = ""
    row.calls_count = 0
    db.commit()
    db.refresh(row)
    return row


def delete(db: Session, user_id: int) -> bool:
    row = get_row(db, user_id)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def update_settings(db: Session, row: McpKey, access: str | None,
                    groups: list[str] | None) -> McpKey:
    if access is not None:
        row.access = access
    if groups is not None:
        row.groups_json = json.dumps([g for g in dict.fromkeys(groups) if g in GROUPS])
    db.commit()
    db.refresh(row)
    return row


def touch(db: Session, row: McpKey, client: str | None = None,
          count_call: bool = False) -> None:
    """Статистика використання. Пише в БД лише коли є що писати:
    виклик інструмента, новий клієнт або >60с від останнього запису."""
    now = naive_utcnow()
    dirty = False
    if count_call:
        row.calls_count = (row.calls_count or 0) + 1
        dirty = True
    if client and client[:120] != (row.last_client or ""):
        row.last_client = client[:120]
        dirty = True
    if dirty or row.last_used_at is None or now - row.last_used_at > timedelta(seconds=60):
        row.last_used_at = now
        dirty = True
    if dirty:
        db.commit()


def catalog() -> list[dict]:
    """Групи з переліком інструментів — для модалки налаштувань."""
    out = []
    for g in GROUPS.values():
        tools = [{"name": t.name, "title": t.title, "read_only": t.read_only,
                  "destructive": t.destructive}
                 for t in TOOLS.values() if t.group == g.key]
        out.append({"key": g.key, "title": g.title, "description": g.description,
                    "default": g.default, "sensitive": g.sensitive,
                    "tools": tools})
    return out


def view(row: McpKey | None) -> dict:
    """Публічний вигляд стану MCP для власника (включно з ключем)."""
    base = {"catalog": catalog(), "tools_total": len(TOOLS)}
    if row is None:
        return {**base, "exists": False, "enabled": False, "path": None,
                "access": "read", "groups": default_groups(),
                "created_at": None, "last_used_at": None, "last_client": "",
                "calls_count": 0}
    try:
        key = decrypt_secret(row.key_enc)
    except ValueError:  # змінився ключ шифрування — потрібна ротація
        key = ""
    return {
        **base,
        "exists": True,
        "enabled": bool(row.enabled),
        "path": f"/mcp/{key}" if key else None,
        "access": row.access if row.access in ACCESS_MODES else "read",
        "groups": enabled_groups(row),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "last_client": row.last_client or "",
        "calls_count": row.calls_count or 0,
    }

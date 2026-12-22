"""Налаштування MCP-сервера для власника: «Налаштування → MCP» у застосунку.

Посилання має вигляд <API>/mcp/<ключ>: ключ і є доступом, тож ці
ендпоінти доступні лише зі звичайної сесії (MCP сам себе не налаштовує —
/api/mcp у denylist app/mcp/internal.py)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.responses import ApiError, ok
from app.db.models import User
from app.deps import get_current_user, get_db
from app.mcp import keys as mcp_keys
from app.mcp.registry import GROUPS
from app.services.ratelimit import rate_limit_user

router = APIRouter(prefix="/api/mcp", tags=["MCP"],
                   dependencies=[rate_limit_user(times=30, name="mcp-settings")])


class McpSettingsIn(BaseModel):
    access: Literal["read", "write"] | None = None
    groups: list[str] | None = Field(default=None, max_length=50)


@router.get("")
def mcp_status(user: User = Depends(get_current_user),
               db: Session = Depends(get_db)) -> dict:
    return ok(mcp_keys.view(mcp_keys.get_row(db, user.id)))


@router.post("/enable")
def mcp_enable(user: User = Depends(get_current_user),
               db: Session = Depends(get_db)) -> dict:
    return ok(mcp_keys.view(mcp_keys.enable(db, user.id)))


@router.post("/disable")
def mcp_disable(user: User = Depends(get_current_user),
                db: Session = Depends(get_db)) -> dict:
    return ok(mcp_keys.view(mcp_keys.disable(db, user.id)))


@router.post("/rotate")
def mcp_rotate(user: User = Depends(get_current_user),
               db: Session = Depends(get_db)) -> dict:
    return ok(mcp_keys.view(mcp_keys.rotate(db, user.id)))


@router.put("/settings")
def mcp_settings(body: McpSettingsIn, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)) -> dict:
    row = mcp_keys.get_row(db, user.id)
    if row is None:
        raise ApiError(404, "mcp_not_enabled", "__all__", "mcp_not_enabled")
    if body.groups is not None:
        bad = [g for g in body.groups if g not in GROUPS]
        if bad:
            raise ApiError(422, "unknown_group", "groups", ",".join(bad)[:200])
    row = mcp_keys.update_settings(db, row, body.access, body.groups)
    return ok(mcp_keys.view(row))


@router.delete("")
def mcp_delete(user: User = Depends(get_current_user),
               db: Session = Depends(get_db)) -> dict:
    mcp_keys.delete(db, user.id)
    return ok(mcp_keys.view(None))

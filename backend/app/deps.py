"""Загальні залежності FastAPI: реєстр, налаштування, БД, поточний користувач."""
from __future__ import annotations

from collections.abc import Generator

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.responses import ApiError
from app.core.security import session_user_from_token
from app.db.base import SessionLocal as _session_factory
from app.db.models import User
from app.spec.registry import SpecRegistry

_bearer = HTTPBearer(auto_error=False)


def get_registry(request: Request) -> SpecRegistry:
    return request.app.state.registry


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db() -> Generator[Session, None, None]:
    db = _session_factory()
    try:
        yield db
    finally:
        db.close()


# Ключ ASGI-scope, яким MCP-сервер (app/mcp/internal.py) позначає свої
# внутрішні in-process виклики API. Ззовні його виставити неможливо:
# scope["extensions"] формує ASGI-сервер, а не HTTP-клієнт.
MCP_SCOPE_KEY = "m1.mcp"


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """401 в єдиному конверті, якщо немає/битий токен чи користувач.

    Auth v2: Bearer — це довгоживучий сесійний токен, валідність
    перевіряється за БД (таблиця sessions). Жодних JWT/ротацій:
    токен переживає рестарти, багато вкладок і воркерів без конфліктів.

    MCP: внутрішній виклик від MCP-сервера несе user_id у scope-розширенні
    (ключ MCP уже перевірено на вході /mcp/<ключ>)."""
    mcp = (request.scope.get("extensions") or {}).get(MCP_SCOPE_KEY)
    if mcp is not None:
        user = db.get(User, int(mcp["user_id"]))
        if user is None:
            raise ApiError(401, "invalid_token", "authorization",
                           "mcp_user_not_found")
        return user
    if credentials is None:
        raise ApiError(401, "not_authenticated", "authorization",
                       "missing_bearer_token")
    user = session_user_from_token(db, credentials.credentials)
    if user is None:
        raise ApiError(401, "invalid_token", "authorization",
                       "access_token_invalid_or_expired")
    return user

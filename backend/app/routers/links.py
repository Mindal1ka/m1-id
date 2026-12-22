"""M1 Provider: роутери посилань.

Публічні (БЕЗ auth — вчитель ходить анонімно, slug і є секретом):
  GET  /api/v1/files/{slug}            → 302 або сторінка-галерея
  GET  /api/v1/files/{slug}/media/{i}  → байти медіа (кеш 60 с)
  GET  /api/v1/files/{slug}/download   → 302 на оригінал (fs itstep)

Авторизовані (власник; кожна зміна вмісту пишеться в історію версій,
див. app/services/submission_edit.py):
  GET    /api/links?homework_id=&__account=        → посилання ДЗ + статистика
  GET    /api/links/by-homework/{hw}?__account=    → активне посилання ДЗ + історія
  GET    /api/links/{slug}                         → посилання + історія
  PATCH  /api/links/{slug}                         → змінити target_url (URL)
  POST   /api/links/{slug}/file                    → замінити одним файлом (сумісність)
  POST   /api/links/{slug}/replace                 → замінити файлами (zip) або URL
  PATCH  /api/links/{slug}/gallery                 → увімк./вимк. галерею
  GET    /api/links/{slug}/history                 → версії (новіші першими)
  POST   /api/links/{slug}/restore/{version}       → повернути версію
  POST   /api/links/{slug}/note                    → вміст = новий знімок нотатки
                                                     («Оновити з нотатки»)
  GET    /api/links/notes/{note_id}/preview        → як нотатку побачить вчитель
  DELETE /api/links/{slug}                         → вилучити (active=False)
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.responses import ApiError, ok
from app.db.models import MystatAccount, User
from app.deps import get_current_user, get_db
from app.routers.app_api import _SubmitSizeLimitRoute
from app.services import links
from app.services import ratelimit as _rl
from app.services import submission_edit
from app.services.ratelimit import rate_limit_user

def _public_limit(name: str, times: int = 30, per_seconds: int = 60):
    """Rate-limit публічного роуту зі СТАБІЛЬНИМ ключем (IP + ім'я роуту).

    rate_limit() додає в ключ request.url.path, що містить slug, — тож
    перебір slug-ів обходив ліміт (кожен slug мав власний бакет).
    TODO: коли ratelimit.py отримає параметр стабільного ключа — перейти на нього."""

    def dependency(request: Request) -> None:
        _rl._hit(f"{_rl._client_key(request)}:links:{name}", times, per_seconds)

    return Depends(dependency)


class _LinkUploadLimitRoute(_SubmitSizeLimitRoute):
    """Той самий ліміт тіла запиту (60 МБ + multipart), що й у здачі ДЗ —
    для заміни вмісту посилання файлами."""

    LIMITED_SUFFIXES = ("/replace", "/file")


public_router = APIRouter(prefix="/api/v1/files", tags=["M1 Provider"])
router = APIRouter(prefix="/api/links", tags=["M1 Provider"],
                   route_class=_LinkUploadLimitRoute)


def _load(db, slug: str) -> links.M1Link:
    row = db.get(links.M1Link, slug)
    if row is None:
        raise ApiError(404, "link_not_found", "slug", "посилання не знайдено")
    return row


# ---------------------------------------------------------------- публічні

@public_router.get("/{slug}", dependencies=[_public_limit("open")])
async def open_link(slug: str):
    db = links.new_session()
    try:
        row = db.get(links.M1Link, slug)
        if row is None:
            # вчитель відкриває посилання в браузері — стилізована сторінка,
            # а не JSON-помилка API
            return links._err_page("Посилання не знайдено",
                                   "Можливо, адресу скопійовано з помилкою.",
                                   "🔍", status=404)
        # N-M8 fix: синхронний шлях (register_open: 2 DB-сесії + TG-конфіг)
        # знято з event loop у threadpool — анонімний трафік із SQLite
        # busy_timeout більше не підвішує loop.
        # loop передаємо явно: у worker-потоці get_running_loop() недоступний
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(links.handle_open, row, False, loop)
    finally:
        db.close()


@public_router.get("/{slug}/media/{index}",
                   dependencies=[_public_limit("media", 120, 60)])
async def open_media(slug: str, index: int):
    db = links.new_session()
    try:
        row = _load(db, slug)
        return await links.handle_media(row, index)
    finally:
        db.close()


@public_router.get("/{slug}/download",
                   dependencies=[_public_limit("download")])
async def download(slug: str):
    db = links.new_session()
    try:
        row = _load(db, slug)
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(links.handle_open, row, True, loop)
    finally:
        db.close()


# ------------------------------------------------------------- авторизовані

def _own_account(db: Session, user: User, account_id: int | None
                 ) -> MystatAccount:
    q = db.query(MystatAccount).filter(MystatAccount.user_id == user.id)
    if account_id is not None:
        acc = q.filter(MystatAccount.user_seq == account_id).first()
    else:
        acc = q.order_by(MystatAccount.id).first()
    if acc is None:
        raise ApiError(404, "account_not_found", "__all__",
                       "link_mystat_account_first")
    return acc


def _upload_account(db: Session, user: User, row: links.M1Link,
                    account_id: int | None) -> MystatAccount:
    """Акаунт для заливки у fs: явний `__account`, інакше — той, яким
    створено посилання (якщо він ще належить користувачу), інакше перший."""
    if account_id is None and row.account_id:
        acc = (db.query(MystatAccount)
               .filter(MystatAccount.id == row.account_id,
                       MystatAccount.user_id == user.id).first())
        if acc is not None:
            return acc
    return _own_account(db, user, account_id)


async def _read_files(files: list[UploadFile]) -> list[tuple[str, bytes, str]]:
    """Читання з лімітами здачі (≤50 файлів, 25 МБ/файл, 60 МБ разом)."""
    files = list(files or [])
    if len(files) > submission_edit.MAX_FILES:
        raise ApiError(422, "hw_too_many_files", "files", "max_50_files")
    out: list[tuple[str, bytes, str]] = []
    total = 0
    for f in files:
        remaining = submission_edit.MAX_TOTAL_BYTES - total
        allowed = min(submission_edit.MAX_FILE_SIZE, max(remaining, 0))
        data = await f.read(allowed + 1)
        if len(data) > allowed:
            if len(data) > submission_edit.MAX_FILE_SIZE:
                raise ApiError(422, "hw_file_too_large", "files",
                               f.filename or "file")
            raise ApiError(413, "hw_payload_too_large", "files",
                           "total_files_size_exceeds_60mb")
        total += len(data)
        out.append((f.filename or "solution", data,
                    f.content_type or "application/octet-stream"))
    return out


_EDIT_LIMIT = rate_limit_user(times=30, per_seconds=600, name="link-edit")


@router.get("")
async def my_links(homework_id: int | None = None,
                   __account: int | None = None,
                   db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)) -> dict:
    """Посилання користувача (опційно одного ДЗ) зі статистикою."""
    acc = _own_account(db, user, __account)
    ldb = links.new_session()
    try:
        q = (ldb.query(links.M1Link)
             .filter(links.M1Link.user_id == user.id,
                     links.M1Link.account_id == acc.id))
        if homework_id is not None:
            q = q.filter(links.M1Link.homework_id == homework_id)
        rows = q.order_by(links.M1Link.created_at.desc()).all()
        return ok({"items": [links.link_view(r) for r in rows]})
    finally:
        ldb.close()


@router.get("/by-homework/{homework_id}")
async def link_by_homework(homework_id: int, __account: int | None = None,
                           db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)) -> dict:
    """Активне M1-посилання ДЗ (найновіше) з історією версій; null — немає
    (здано напряму через itstep або посилання вилучено)."""
    acc = _own_account(db, user, __account)
    view = await asyncio.to_thread(submission_edit.link_for_homework,
                                   user.id, acc.id, homework_id)
    return ok({"link": view})


@router.get("/notes/{note_id}/preview")
async def note_preview(note_id: int,
                       user: User = Depends(get_current_user)) -> dict:
    """Попередній перегляд здачі нотаткою: чистий текст (як піде в MyStat
    при прямій здачі), вкладення з fs-посиланнями, скільки чужих/видалених
    file:-посилань буде відкинуто."""
    from app.services import note_submit
    return ok(await asyncio.to_thread(note_submit.preview, user.id, note_id))


@router.get("/{slug}")
async def get_link(slug: str, user: User = Depends(get_current_user)) -> dict:
    """Одне посилання власника + історія версій."""
    return ok(await asyncio.to_thread(submission_edit.get_edit_view,
                                      user.id, slug))


class LinkPatch(BaseModel):
    target_url: str


@router.patch("/{slug}", dependencies=[_EDIT_LIMIT])
async def patch_link(slug: str, body: LinkPatch,
                     user: User = Depends(get_current_user)) -> dict:
    """Змінити ціль посилання на URL (редагування у карточці ДЗ).
    Попередня ціль лишається в історії версій."""
    return ok(await submission_edit.replace_link_url(user.id, slug,
                                                     body.target_url))


@router.post("/{slug}/file", dependencies=[_EDIT_LIMIT])
async def upload_link_file(slug: str, file: UploadFile,
                           __account: int | None = None,
                           db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)) -> dict:
    """Замінити ціль посилання ОДНИМ файлом (оригінальне ім'я). Акаунт —
    активний у застосунку (`__account` = user_seq); без нього — перший."""
    acc = _own_account(db, user, __account)
    # N-M4: власність slug ДО аплоаду у fs (не-власник не заллє 25 МБ)
    submission_edit.check_owned_active(user.id, slug)
    data = await _read_files([file])
    if not data or not data[0][1]:
        raise ApiError(422, "file_required", "file", "empty_file")
    return ok(await submission_edit.replace_link_files(
        user.id, slug, data, account=acc, gallery=None, rename=False))


@router.post("/{slug}/replace", dependencies=[_EDIT_LIMIT])
async def replace_link(slug: str,
                       files: list[UploadFile] = File(default=[]),
                       url: str = Form(default=""),
                       gallery: str = Form(default="", description=(
                           "true | false | порожньо (лишити як було).")),
                       rename: bool = Form(default=True),
                       __account: int | None = None,
                       db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)) -> dict:
    """Замінити вміст посилання: файли (кілька → один .zip, один файл — як є)
    АБО публічний URL. Те саме коротке посилання — вчитель одразу бачить
    новий вміст, MyStat не викликається. Стара версія — в історії."""
    files = list(files or [])
    url = (url or "").strip()
    if files and url:
        raise ApiError(422, "link_replace_one_source", "__all__",
                       "files_or_url_not_both")
    if not files and not url:
        raise ApiError(422, "hw_file_required", "files", "files_or_url_required")
    row = submission_edit.check_owned_active(user.id, slug)
    if url:
        return ok(await submission_edit.replace_link_url(user.id, slug, url))
    acc = _upload_account(db, user, row, __account)
    payload = await _read_files(files)
    g = gallery.strip().lower()
    gflag = None if g == "" else g in ("1", "true", "yes", "on")
    return ok(await submission_edit.replace_link_files(
        user.id, slug, payload, account=acc, gallery=gflag, rename=rename))


class GalleryPatch(BaseModel):
    enabled: bool


@router.patch("/{slug}/gallery", dependencies=[_EDIT_LIMIT])
async def patch_gallery(slug: str, body: GalleryPatch,
                        user: User = Depends(get_current_user)) -> dict:
    """«Відкривати в браузері»: галерея замість редиректу (лише для файлів
    png/jpg/webp/mp4/webm або zip із фото)."""
    return ok(await submission_edit.set_gallery(user.id, slug, body.enabled))


@router.get("/{slug}/history")
async def link_history(slug: str,
                       user: User = Depends(get_current_user)) -> dict:
    """Версії вмісту посилання, новіші першими (до 20)."""
    return ok(await asyncio.to_thread(submission_edit.history, user.id, slug))


@router.post("/{slug}/restore/{version}", dependencies=[_EDIT_LIMIT])
async def restore_link_version(slug: str, version: int,
                               user: User = Depends(get_current_user)) -> dict:
    """Повернути попередню версію (стає поточною; історія не губиться)."""
    return ok(await submission_edit.restore_version(user.id, slug, version))


class LinkNoteIn(BaseModel):
    note_id: int | None = None


@router.post("/{slug}/note", dependencies=[_EDIT_LIMIT])
async def link_from_note(slug: str, body: LinkNoteIn | None = None,
                         user: User = Depends(get_current_user)) -> dict:
    """Вміст посилання = свіжий ЗНІМОК нотатки (нова версія в історії).
    note_id не передано — та сама нотатка, що вже здана («Оновити з
    нотатки»); передано — замінити вміст іншою нотаткою. Якщо нічого не
    змінилось — версія не створюється (unchanged=true). MyStat не
    викликається."""
    from app.services import note_submit
    note_id = body.note_id if body is not None else None
    return ok(await note_submit.update_link_from_note(user.id, slug, note_id))


@router.delete("/{slug}")
async def revoke_link(slug: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)) -> dict:
    """Вилучити посилання: актив=False (сама стрічка в ДЗ лишається,
    але відкриття показує «вилучено»)."""
    ldb = links.new_session()
    try:
        row = _load(ldb, slug)
        if row.user_id != user.id:
            raise ApiError(403, "forbidden", "slug", "not_your_link")
        row.active = False
        ldb.commit()
        return ok(links.link_view(row))
    finally:
        ldb.close()

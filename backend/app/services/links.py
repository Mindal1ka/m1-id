"""M1 Provider: короткі посилання для здачі ДЗ (links.db).

Чому це працює: mapi не приймає «голий» URL у filename — він дописує
свій префікс /api/v1/files/. Але шлях, що ВЖЕ виглядає як
«<host>/api/v1/files/<token>», він не переписує. Тому в filename ДЗ
підставляємо https://<domain>/api/v1/files/<slug> → вчитель клікає
→ потрапляє на наш роутер, який робить 302 або показує галерею.

Окрема БД links.db (поруч із m1id.db) — ізоляція збоїв, як plugins.db.
Метадані (account_id, homework_id) — для аналітики/аудиту, НЕ для
розмежування доступу: вчитель ходить за посиланням анонімно.

Посилання живуть нескінченно, доки власник сам їх не вилучить.
"""
from __future__ import annotations

import asyncio
import html as _html
import io
import ipaddress
import json
import logging
import random
import socket
import string
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import Boolean, Column, DateTime, Integer, JSON, String, \
    Text, create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.clock import utc_to_kyiv
from app.core.config import get_settings

_ALPHABET = string.ascii_letters + string.digits  # base62
SLUG_LEN = 8
# скільки пам'ятаємо, що посилання вже «сповістили» (анти-спам у TG)
_NOTIFY_THROTTLE_SECONDS = 300
# кеш розшифрованих/розпакованих медіа-байтів (на відкриття вчителем)
_MEDIA_CACHE_SECONDS = 60

SUPPORTED_EXT = ("png", "jpg", "jpeg", "webp", "mp4", "webm", "zip")


def utcnow() -> datetime:
    """B6: наївний UTC з ЄДИНОГО джерела часу (app.core.clock)."""
    from app.core.clock import naive_utcnow
    return naive_utcnow()


class LinkBase(DeclarativeBase):
    pass


def links_db_path() -> Path:
    main_url = get_settings().db_url
    if main_url.startswith("sqlite"):
        main_path = main_url.split("///")[-1]
        if main_path and main_path != ":memory:":
            p = Path(main_path)
            if not p.is_absolute():
                p = Path.cwd() / p
            return p.parent / "links.db"
    return Path.cwd() / "links.db"


_engine = None
_SessionLocal: sessionmaker | None = None


def get_engine():
    global _engine
    if _engine is None:
        path = links_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(
            f"sqlite:///{path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(_engine, "connect")
        def _pragma(dbapi_connection, _record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

    return _engine


def new_session():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(),
                                     autoflush=False, expire_on_commit=False)
    return _SessionLocal()


def init_links_db() -> None:
    LinkBase.metadata.create_all(get_engine())


class M1Link(LinkBase):
    """Коротке посилання /api/v1/files/<slug>.

    kind: "url" (redirect на target_url) | "file" (redirect або галерея)
    | "note" (сторінка зі знімком нотатки; target_url = «note:<id знімка>»).
    media_json: маніфест [{name, ext}] — заповнюється при здачі,
    коли всі файли підтримувані й увімкнено «відкривати в браузері».
    """

    __tablename__ = "m1_links"

    slug = Column(String(16), primary_key=True)
    user_id = Column(Integer, index=True, default=0)
    account_id = Column(Integer, index=True, default=0)
    account_seq = Column(Integer, default=1)
    homework_id = Column(Integer, index=True, default=0)
    hw_title = Column(String(255), default="")
    hw_subject = Column(String(255), default="")
    hw_due = Column(String(32), default="")
    kind = Column(String(8), default="url")
    target_url = Column(Text, default="")
    media_json = Column(Text, default="")
    active = Column(Boolean, default=True)
    opens = Column(Integer, default=0)
    last_opened_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


# ------------------------------------------------- kind "note": знімок нотатки
# Посилання kind="note" показує вчителю ЗНІМОК нотатки на момент здачі
# (не живу нотатку). Сам знімок лежить в окремій таблиці, а в
# M1Link.target_url — внутрішнє посилання на нього «note:<id знімка>».
# Так історія версій (m1_link_versions копіює kind/target_url) і
# «Повернути версію» працюють без жодних змін у submission_edit:
# відновлена версія просто знову вказує на свій знімок.

NOTE_TARGET_PREFIX = "note:"


class NoteSnapshot(LinkBase):
    """Знімок нотатки, зданої як ДЗ через M1 Provider.

    body_md — Markdown на момент здачі (чужі/невідомі file:<token> уже
    вилучені); body_html — безпечний HTML (m1_pages.markdown_to_safe_html);
    attachments_json — [{token, name, url, size, content_type}] — лише файли
    власника нотатки (NoteFile), url — пряме fs-посилання itstep."""

    __tablename__ = "m1_note_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    slug = Column(String(16), index=True, nullable=False)
    user_id = Column(Integer, index=True, default=0)
    note_id = Column(Integer, index=True, default=0)
    title = Column(String(255), default="")
    body_md = Column(Text, default="")
    body_html = Column(Text, default="")
    attachments_json = Column(Text, default="[]")
    note_updated_at = Column(String(40), default="")
    size = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)


def note_target(snapshot_id: int) -> str:
    return f"{NOTE_TARGET_PREFIX}{int(snapshot_id)}"


def note_snapshot_id(target_url: str | None) -> int | None:
    """«note:<id>» → id знімка (інакше None)."""
    t = (target_url or "").strip()
    if not t.startswith(NOTE_TARGET_PREFIX):
        return None
    tail = t[len(NOTE_TARGET_PREFIX):]
    return int(tail) if tail.isascii() and tail.isdigit() else None


_note_schema_ready = False


def ensure_note_schema() -> None:
    """Таблиця знімків (checkfirst) — на випадок виклику до init_links_db()."""
    global _note_schema_ready
    if not _note_schema_ready:
        NoteSnapshot.__table__.create(get_engine(), checkfirst=True)
        _note_schema_ready = True


def load_note_snapshot(row: "M1Link") -> NoteSnapshot | None:
    """Поточний знімок посилання kind=note (того самого slug і власника)."""
    sid = note_snapshot_id(row.target_url)
    if sid is None:
        return None
    ensure_note_schema()
    db = new_session()
    try:
        snap = db.get(NoteSnapshot, sid)
        if snap is None or snap.slug != row.slug \
                or int(snap.user_id or 0) != int(row.user_id or 0):
            return None
        return snap
    finally:
        db.close()


def note_attachments(snap: NoteSnapshot | None) -> list[dict]:
    try:
        items = json.loads(snap.attachments_json or "[]") if snap else []
    except ValueError:
        items = []
    return [a for a in items if isinstance(a, dict)]


def note_info(row: "M1Link") -> dict | None:
    """Короткі дані знімка для link_view (фронт / MCP)."""
    snap = load_note_snapshot(row)
    if snap is None:
        return None
    return {
        "snapshot_id": snap.id,
        "note_id": snap.note_id,
        "title": snap.title,
        "size": snap.size or 0,
        "attachments": len(note_attachments(snap)),
        "note_updated_at": snap.note_updated_at or None,
        "snapshot_at": utc_to_kyiv(snap.created_at).isoformat()
        if snap.created_at else None,
    }


# ---------------------------------------------------------------- slug / URL

def _random_slug() -> str:
    rng = random.SystemRandom()
    return "".join(rng.choice(_ALPHABET) for _ in range(SLUG_LEN))


def public_base_url() -> str:
    """Хост короткого посилання — m1id.xyz. Патерн /api/v1/files/<slug>
    обраний ПІД формат файлових URL MyStat (mapi не переписує шлях,
    що виглядає як його власний files-патерн) — це стосується лише
    шляху; відкриття веде на наш бекенд."""
    return f"https://{get_settings().domain.lower().strip()}"


def api_base_url() -> str:
    """Хост API — mapi.<domain>. Для посилань, які викликає КОД (квитки
    аплоаду тощо): <domain> обслуговує фронт, і POST туди повертає 200 з
    HTML сторінки сайту замість JSON — агент не розуміє, що сталося.
    На <domain> лишаються тільки короткі посилання /api/v1/files/<slug>."""
    return f"https://mapi.{get_settings().domain.lower().strip()}"


def create_link(*, user_id: int = 0, account_id: int = 0,
                account_seq: int = 1, homework_id: int = 0,
                hw_title: str = "", hw_subject: str = "", hw_due: str = "",
                kind: str = "url", target_url: str = "",
                media: list[dict] | None = None) -> M1Link:
    """Створити посилання з перевіркою колізій slug.

    Сесія завжди своя (links.db): головну сесію m1id.db передавати
    не можна — таблиці там немає і INSERT впаде 500-ю."""
    db = new_session()
    try:
        for _ in range(10):
            slug = _random_slug()
            if db.get(M1Link, slug) is None:
                break
        else:
            raise RuntimeError("slug_collision")
        row = M1Link(
            slug=slug, user_id=user_id, account_id=account_id,
            account_seq=account_seq, homework_id=homework_id,
            hw_title=(hw_title or "")[:255], hw_subject=(hw_subject or "")[:255],
            hw_due=(hw_due or "")[:32], kind=kind,
            target_url=target_url,
            media_json=json.dumps(media) if media else "",
            active=True,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    finally:
        db.close()


def deactivate_homework(user_id: int, homework_id: int) -> int:
    """Вилучити всі M1-посилання ДЗ (викликається після видалення здачі)."""
    db = new_session()
    try:
        rows = (db.query(M1Link)
                .filter(M1Link.user_id == user_id,
                        M1Link.homework_id == homework_id)
                .all())
        n = 0
        for r in rows:
            if r.active:
                r.active = False
                n += 1
        db.commit()
        return n
    finally:
        db.close()


async def _file_token_resp(account):
    """GET /user/file-token з ланцюжком 401 → refresh → повтор (як у
    офіційному інтерсепторі). Новий токен зберігається в акаунт і
    комітиться через його ж сесію. → httpx.Response."""
    from sqlalchemy.orm import object_session

    from app.core.security import decrypt_secret
    from app.services import mystat_client as ms

    token = decrypt_secret(account.access_token_enc)
    language = account.language or "uk"
    uid = account.id_user_storage or None
    path = f"/v1/mystat/{account.branch_alias}/user/file-token"
    r = await ms.request_async("GET", path, token=token, language=language,
                               user_id=uid)
    if r.status_code == 401:
        new_tok = await ms.refresh_once(token, language, user_id=uid)
        if new_tok:
            ms.set_account_token(account, new_tok)
            sess = object_session(account)
            if sess is not None:
                sess.commit()
            r = await ms.request_async("GET", path, token=new_tok,
                                       language=language, user_id=uid)
    return r


async def fs_file_info(account, link: str) -> dict | None:
    """Метадані файлу fs itstep так, як їх бере офіційний клієнт
    (main getFileInfo): GET {token.url}/info/{останній сегмент} з fs-токеном
    → {client_name, ext, type, ...}. Best-effort: будь-яка помилка → None."""
    import httpx
    from urllib.parse import urlparse

    from app.services import mystat_client as ms

    try:
        pu = urlparse(link)
        host = (pu.hostname or "").lower()
        key = pu.path.rstrip("/").rsplit("/", 1)[-1]
        if not key or not (host == "itstep.org" or host.endswith(".itstep.org")):
            return None
        r = await _file_token_resp(account)
        ft = r.json() if r.status_code == 200 else None
        if not isinstance(ft, dict) or not ft.get("url") or not ft.get("token"):
            return None
        furl = str(ft["url"]).rstrip("/")
        async with httpx.AsyncClient(transport=ms._async_transport,
                                     timeout=httpx.Timeout(10.0, connect=5.0)) as fx:
            res = await fx.get(f"{furl}/info/{key}",
                               headers={"Authorization": f"Bearer {ft['token']}",
                                        "X-Language": account.language or "uk"})
        if res.status_code != 200:
            return None
        info = res.json()
        if isinstance(info, dict) and isinstance(info.get("data"), dict):
            info = info["data"]
        return info if isinstance(info, dict) else None
    except Exception:
        _log.debug("fs info failed for %s", link, exc_info=True)
        return None


async def upload_fs_file(account, filename: str, data: bytes,
                         content_type: str | None) -> str:
    """Завантажити файл у fs itstep (той самий контракт, що при здачі:
    GET /user/file-token → POST multipart) → пряме посилання."""
    import httpx

    from app.core.responses import ApiError
    # H2 fix: реальні модулі (раніше імпортувалися неіснуючі
    # app.services.mystat / app.services.crypto → ImportError → 500)
    from app.core.security import decrypt_secret
    from app.services import mystat_client as ms

    language = account.language or "uk"

    async def _ft() -> tuple[str, str, str]:
        try:
            r = await _file_token_resp(account)
        except ms.MystatError as exc:
            raise ApiError(502, "mystat_unavailable", "__all__",
                           "mystat_temporarily_unreachable_during_refresh") from exc
        if r.status_code == 401:
            raise ApiError(401, "account_needs_relogin", "__all__",
                           "mystat_session_rejected_re_enter_credentials")
        if r.status_code != 200:
            raise ApiError(502, "mystat_unavailable", "__all__",
                           f"file_token_status_{r.status_code}")
        try:
            ft = r.json()
        except Exception:
            ft = None
        if not isinstance(ft, dict):
            ft = {}
        furl = ft.get("url") or ""
        hwdir = (ft.get("directories") or {}).get("homeworkDirId") or ""
        ftoken = ft.get("token") or ""
        if not furl or not hwdir or not ftoken:
            raise ApiError(502, "mystat_unavailable", "__all__",
                           "file_service_unconfigured")
        return furl, hwdir, ftoken

    up_timeout = httpx.Timeout(120.0, connect=15.0)

    async def _post(furl: str, hwdir: str, ftoken: str):
        async with httpx.AsyncClient(transport=ms._async_transport,
                                     timeout=up_timeout) as fx:
            return await fx.post(
                furl,
                files=[("files[]", (filename, data,
                                    content_type or "application/octet-stream"))],
                data={"directory": hwdir},
                headers={"Authorization": f"Bearer {ftoken}",
                         "X-Language": language})

    up = await _post(*await _ft())
    if up.status_code == 401:  # fs-токен прострочився → свіжий і ще раз
        up = await _post(*await _ft())
    if up.status_code not in (200, 201):
        raise ApiError(502, "mystat_unavailable", "__all__",
                       f"file_upload_status_{up.status_code}")
    try:
        out = [x["link"] for x in up.json()
               if isinstance(x, dict) and x.get("link")]
    except Exception:
        out = []
    if not out:
        raise ApiError(502, "mystat_unavailable", "__all__",
                       "file_upload_empty")
    return out[0]


async def delete_fs_file(account, link: str) -> bool:
    """Спроба видалити файл з fs itstep (best-effort).

    Документований контракт: `DELETE {url}/{path}` з fs-токеном. Точний
    шлях не підтверджено, тому пробуємо кілька кандидатів, усі прив'язані
    до ключа файлу; перший 2xx — успіх. Будь-яка помилка → False (файл у
    нас усе одно видаляється, на fs він може лишитись)."""
    import httpx
    from urllib.parse import urlparse

    from app.core.security import decrypt_secret
    from app.services import mystat_client as ms

    try:
        pu = urlparse(link)
        host = (pu.hostname or "").lower()
        key = pu.path.rstrip("/").rsplit("/", 1)[-1]
        if not key or not (host == "itstep.org" or host.endswith(".itstep.org")):
            return False
        language = account.language or "uk"
        r = await _file_token_resp(account)
        ft = r.json() if r.status_code == 200 else None
        if not isinstance(ft, dict) or not ft.get("url") or not ft.get("token"):
            return False
        furl = str(ft["url"]).rstrip("/")
        hwdir = str((ft.get("directories") or {}).get("homeworkDirId") or "")
        candidates = [link, f"{furl}/{key}"]
        if hwdir:
            candidates.append(f"{furl}/{hwdir}/{key}")
        headers = {"Authorization": f"Bearer {ft['token']}", "X-Language": language}
        async with httpx.AsyncClient(transport=ms._async_transport,
                                     timeout=httpx.Timeout(20.0, connect=10.0)) as fx:
            for url in dict.fromkeys(candidates):
                try:
                    res = await fx.delete(url, headers=headers)
                except httpx.HTTPError:
                    continue
                if 200 <= res.status_code < 300:
                    return True
        return False
    except Exception:  # best-effort: збій fs не повинен ламати видалення
        _log.warning("fs delete failed for %s", link, exc_info=True)
        return False


def public_url(row: M1Link) -> str:
    return f"{public_base_url()}/api/v1/files/{row.slug}"


def link_view(row: M1Link) -> dict:
    """Серіалізація для /api/links (фронт: статистика, редагування)."""
    media = None
    try:
        media = json.loads(row.media_json) if row.media_json else None
    except Exception:
        media = None
    is_note = row.kind == "note"
    if is_note:
        media = None
    return {
        "slug": row.slug,
        "url": public_url(row),
        "kind": row.kind,
        # kind=note: внутрішнє «note:<id>» назовні не віддаємо (це не URL)
        "target_url": "" if is_note else row.target_url,
        "note": note_info(row) if is_note else None,
        "homework_id": row.homework_id,
        "hw_title": row.hw_title,
        "hw_subject": row.hw_subject,
        "media": media,
        "gallery": bool(media),
        "active": row.active,
        "opens": row.opens,
        # N-M9 fix: часові мітки віддаємо клієнту у київському часі
        # (у БД лишаються наївним UTC).
        "last_opened_at": utc_to_kyiv(row.last_opened_at).isoformat()
        if row.last_opened_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ------------------------------------------------------- медіа: сниф + кеш

def _sniff(data: bytes) -> str:
    """Content-type за магічними байтами (довіряємо файлу, не імені)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return ""


def is_supported_name(name: str) -> bool:
    ext = (name or "").rsplit(".", 1)[-1].lower()
    return ext in SUPPORTED_EXT


def build_media_manifest(files: list[tuple[str, bytes, str]]) -> list[dict] | None:
    """Маніфест галереї зі зданих файлів: [] якщо щось не підтримується.
    .zip → вкладені файли теж мусять бути зображеннями/відео."""
    media: list[dict] = []
    for name, data, _ct in files:
        base = (name or "file").rsplit("\\", 1)[-1]
        ext = base.rsplit(".", 1)[-1].lower()
        if ext in ("png", "jpg", "jpeg", "webp", "mp4", "webm"):
            media.append({"name": base, "ext": ext})
        elif ext == "zip":
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    inner = [i for i in _zip_check(zf)
                             if not i.is_dir() and not i.filename
                             .rsplit("/", 1)[-1].startswith(".")]
                if not inner:
                    return None
                for i in inner:
                    iname = i.filename.rsplit("/", 1)[-1]
                    iext = iname.rsplit(".", 1)[-1].lower()
                    if iext not in ("png", "jpg", "jpeg", "webp"):
                        return None
                    media.append({"name": iname, "ext": iext,
                                  "zip": base})
            except Exception:
                return None
        else:
            return None
    return media or None


# H3 fix: кеш — OrderedDict (LRU) з СУМАРНИМ лімітом RAM (~100МБ),
# а не «24 записи × до 25МБ» (до 600МБ у пам'яті процесу).
_MEDIA_CACHE_MAX_BYTES = 100 * 1024 * 1024
_media_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()
_media_cache_bytes = 0
_media_lock = threading.Lock()
# Один AsyncClient на процес: анонімні /media і /download не блокують
# event loop синхронним httpx (синхронний клієнт в async-роуті = self-DoS).
_dl: httpx.AsyncClient | None = None
_dl_lock = threading.Lock()


def _dl_client() -> httpx.AsyncClient:
    global _dl
    with _dl_lock:
        if _dl is None or _dl.is_closed:
            _dl = httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=10.0),
                limits=httpx.Limits(max_connections=20,
                                    max_keepalive_connections=10))
        return _dl


async def close_dl_client() -> None:
    """Graceful shutdown спільного клієнта завантажень (викликається з lifespan)."""
    global _dl
    with _dl_lock:
        if _dl is not None and not _dl.is_closed:
            await _dl.aclose()
        _dl = None


def _cached(key: str) -> tuple[bytes, str] | None:
    with _media_lock:
        hit = _media_cache.get(key)
        if hit and time.monotonic() - hit[0] < _MEDIA_CACHE_SECONDS:
            _media_cache.move_to_end(key)  # LRU: нещодавно вжите — в кінець
            return hit[1], hit[2]
        if hit:
            _media_cache.pop(key, None)
    return None


def _store(key: str, data: bytes, ctype: str) -> None:
    global _media_cache_bytes
    with _media_lock:
        prev = _media_cache.pop(key, None)
        if prev is not None:
            _media_cache_bytes -= len(prev[1])
        _media_cache[key] = (time.monotonic(), data, ctype)
        _media_cache_bytes += len(data)
        # витісняємо найстаріші (LRU), поки сумарний розмір не вкладеться
        while _media_cache_bytes > _MEDIA_CACHE_MAX_BYTES and _media_cache:
            _, (__, old_data, ___) = _media_cache.popitem(last=False)
            _media_cache_bytes -= len(old_data)


class UnsafeUrl(ValueError):
    """Цільовий URL заборонений (схема/порт/приватна адреса) — захист від SSRF."""


class FetchTooLarge(ValueError):
    """Відповідь перевищила ліміт байтів."""


# ліміти завантаження чужого URL / розпакування (захист від DoS)
_FETCH_MAX_BYTES = 50 * 1024 * 1024
_FETCH_MAX_REDIRECTS = 3
_ZIP_MAX_ENTRIES = 200
_ZIP_MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
_ZIP_MAX_MEMBER = 25 * 1024 * 1024
_ALLOWED_PORTS = (None, 80, 443)

# хости itstep, на які безпечно редіректити без проміжної сторінки
_TRUSTED_REDIRECT_SUFFIXES = ("itstep.org",)


def is_trusted_redirect_host(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    return any(host == suf or host.endswith("." + suf)
               for suf in _TRUSTED_REDIRECT_SUFFIXES)


def check_url_syntax(url: str) -> str:
    """Лише синтаксична перевірка (http/https, хост, порт). Повертає хост."""
    try:
        parts = urlsplit((url or "").strip())
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrl("bad_url") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise UnsafeUrl("scheme_not_allowed")
    if parts.username or parts.password:
        raise UnsafeUrl("userinfo_not_allowed")
    if port not in _ALLOWED_PORTS:
        raise UnsafeUrl("port_not_allowed")
    return host


async def assert_public_url(url: str) -> None:
    """SSRF-захист: хост мусить резолвитись ЛИШЕ у глобальні адреси
    (не loopback/private/link-local/metadata/reserved).
    Примітка: між перевіркою і з'єднанням можливий DNS-rebinding;
    повністю закриває лише pinning IP на рівні транспорту."""
    host = check_url_syntax(url)
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UnsafeUrl("dns_failed") from exc
        ips = []
        for info in infos:
            try:
                ips.append(ipaddress.ip_address(info[4][0].split("%")[0]))
            except ValueError:
                continue
    if not ips:
        raise UnsafeUrl("no_address")
    for ip in ips:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise UnsafeUrl("private_address")


async def fetch_bytes(url: str,
                      max_bytes: int = _FETCH_MAX_BYTES) -> tuple[bytes, str]:
    """Завантажити файл → (bytes, type) зі стрімінгом і лімітом розміру.

    H3 fix: async-версія — не блокує event loop під час 60с-завантажень.
    Безпека: кожен хоп (включно з редіректами, що йдуть вручну)
    перевіряється assert_public_url; розмір обмежено max_bytes."""
    client = _dl_client()
    cur = url
    for _ in range(_FETCH_MAX_REDIRECTS + 1):
        await assert_public_url(cur)
        async with client.stream("GET", cur, follow_redirects=False) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location")
                if not loc:
                    raise UnsafeUrl("redirect_without_location")
                cur = str(httpx.URL(cur).join(loc))
                continue
            r.raise_for_status()
            cl = r.headers.get("content-length")
            if cl and (cl.isascii() and cl.isdigit()) and int(cl) > max_bytes:
                raise FetchTooLarge("content_length_exceeds_limit")
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise FetchTooLarge("body_exceeds_limit")
            ctype = (r.headers.get("content-type") or "").split(";")[0]
            return bytes(buf), ctype
    raise UnsafeUrl("too_many_redirects")


def _zip_check(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Ліміти проти zip-бомби: кількість записів і сумарний розпакований розмір."""
    infos = zf.infolist()
    if len(infos) > _ZIP_MAX_ENTRIES:
        raise FetchTooLarge("zip_too_many_entries")
    if sum(i.file_size for i in infos) > _ZIP_MAX_TOTAL_UNCOMPRESSED:
        raise FetchTooLarge("zip_too_large_uncompressed")
    return infos


class MediaIndexError(LookupError):
    """Індекс поза межами маніфеста (→ 404, а не IndexError → 502)."""
    pass


async def media_for(row: M1Link, index: int) -> tuple[bytes, str]:
    """Розкритий байт-потік елемента маніфесту + content-type.

    Кеш 60 с, щоб не качати файл з STEP на кожне відкриття/перемикання.
    Невідомий тип (не впізнали магічні байти) → ValueError → фронт
    покаже «Помилка» / кнопка Скачати як fallback.
    Індекс поза маніфестом → MediaIndexError (роутер віддає 404)."""
    try:
        media = json.loads(row.media_json)
        item = media[index]
    except (ValueError, TypeError, IndexError, KeyError) as exc:
        raise MediaIndexError(f"bad media index {index}") from exc
    cache_key = f"{row.slug}:{index}"
    hit = _cached(cache_key)
    if hit:
        return hit
    if item.get("zip"):
        # байти батьківського архіва = target (це і є .zip) → вирвати
        # елемент. У маніфесті сам архів не значиться, шукати там нічого.
        # кеш самого архіва: кілька елементів галереї → 1 завантаження
        zb = None
        hit_z = _cached(f"{row.slug}:zip")
        if hit_z:
            zb, _ = hit_z
        else:
            zb, _ = await fetch_bytes(row.target_url)
            _store(f"{row.slug}:zip", zb, "application/zip")
        with zipfile.ZipFile(io.BytesIO(zb)) as zf:
            _zip_check(zf)
            match = next((i for i in zf.infolist()
                          if not i.is_dir()
                          and i.filename.rsplit("/", 1)[-1] == item["name"]),
                         None)
            if match is None:
                raise MediaIndexError(f"item not in archive: {item['name']}")
            if match.file_size > _ZIP_MAX_MEMBER:
                raise FetchTooLarge("zip_member_too_large")
            # читаємо з жорстким лімітом, не довіряючи заголовку
            with zf.open(match) as fh:
                data = fh.read(_ZIP_MAX_MEMBER + 1)
            if len(data) > _ZIP_MAX_MEMBER:
                raise FetchTooLarge("zip_member_too_large")
    else:
        data, _ct = await fetch_bytes(row.target_url)
    ctype = _sniff(data)
    if not ctype:
        raise ValueError("unsupported_content")
    _store(cache_key, data, ctype)
    return data, ctype


# ---------------------------------------------------------------- відкриття

def register_open(row: M1Link,
                  loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Інкремент статистики + сповіщення в TG (з тротлінгом).

    B5 fix: атомарний UPDATE на місці (opens=opens+1) — конкурентні
    відкриття не гублять інкременти й не перезаписують рядок
    застарілим знімком об'єкта (було: merge у нову сесію).

    Функція виконується у worker-потоці (asyncio.to_thread), тому loop
    треба передавати ЯВНО: у потоці get_running_loop() не працює."""
    now = utcnow()
    db = new_session()
    try:
        from sqlalchemy import update as _sa_update

        db.execute(_sa_update(M1Link)
                   .where(M1Link.slug == row.slug)
                   .values(opens=M1Link.opens + 1, last_opened_at=now))
        db.commit()
    finally:
        db.close()
    row.opens += 1
    row.last_opened_at = now
    _maybe_notify(row, loop)


# тротлінг сповіщень у пам'яті процесу (перезапуск скине — не страшно).
# LOW fix: обмежений LRU-словник, а не вічний ріст пам'яті.
_NOTIFY_THROTTLE_MAX = 512
_notify_last: "OrderedDict[str, float]" = OrderedDict()
_notify_inflight: set[str] = set()
_notify_lock = threading.Lock()
# сильні посилання на фонові задачі (інакше GC може їх зібрати до завершення)
_notify_tasks: "set[asyncio.Task]" = set()
_log = logging.getLogger("m1id.links")


def _maybe_notify(row: M1Link,
                  loop: asyncio.AbstractEventLoop | None = None) -> None:
    if not (row.homework_id and row.user_id):
        return
    # тумблер користувача: сповіщати чи ні (notify_link_open, дефолт УВІМК)
    from app.db.base import SessionLocal
    from app.db.models import TelegramAccountConfig

    db = SessionLocal()
    try:
        cfg = (db.query(TelegramAccountConfig)
               .filter(TelegramAccountConfig.account_id == row.account_id)
               .first())
        if cfg is not None and not cfg.notify_link_open:
            return
    finally:
        db.close()
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    # слот тротлінгу тут лише ПЕРЕВІРЯЄМО; фіксується після успішної відправки
    with _notify_lock:
        last = _notify_last.get(row.slug)
        if last is not None and time.monotonic() - last < _NOTIFY_THROTTLE_SECONDS:
            return
        if row.slug in _notify_inflight:
            return
        _notify_inflight.add(row.slug)
    try:
        loop.call_soon_threadsafe(_spawn_notify, row)
    except RuntimeError:  # loop уже закритий
        with _notify_lock:
            _notify_inflight.discard(row.slug)


def _spawn_notify(row: M1Link) -> None:
    """Виконується в потоці event loop: створює задачу й тримає посилання."""
    task = asyncio.get_running_loop().create_task(_send_notify(row))
    _notify_tasks.add(task)
    task.add_done_callback(_notify_tasks.discard)


def _mark_notified(slug: str) -> None:
    with _notify_lock:
        _notify_last[slug] = time.monotonic()
        _notify_last.move_to_end(slug)
        # LOW fix: обмежуємо розмір тротлінг-словника (LRU-витіснення)
        while len(_notify_last) > _NOTIFY_THROTTLE_MAX:
            _notify_last.popitem(last=False)


async def _send_notify(row: M1Link) -> None:
    """📚 «Ваше завдання перевіряють» + ті самі кнопки, що й у ДЗ."""
    try:
        from app.telegram import bot as bot_mod
        from app.telegram import runtime as tg_runtime

        if not tg_runtime.is_running():
            return
        esc = _html.escape
        title = row.hw_title or f"ДЗ #{row.homework_id}"
        lines = ["📚 <b>Ваше завдання перевіряють</b>"]
        # логін акаунта (як у poller), якщо акаунтів кілька
        acc_login = ""
        if row.account_seq > 1:
            from app.db.base import SessionLocal as _SL
            from app.db.models import MystatAccount

            _db = _SL()
            try:
                acc = (_db.query(MystatAccount)
                       .filter(MystatAccount.user_id == row.user_id,
                               MystatAccount.user_seq == row.account_seq)
                       .first())
                if acc is not None:
                    acc_login = (acc.mystat_login or acc.label or acc.fio
                                 or f"Акаунт #{row.account_seq}")
            finally:
                _db.close()
            if acc_login:
                lines.append(f"👤 <b>{esc(str(acc_login))}</b>")
        lines.append(esc(f"{row.hw_subject or ''} — {title}".strip(" —")))
        kb = bot_mod.notify_hw_kb(row.homework_id, row.account_seq)
        text = "\n".join(lines)
        # знайти chat користувача
        from app.db.base import SessionLocal
        from app.db.models import TelegramLink

        db = SessionLocal()
        try:
            link = (db.query(TelegramLink)
                    .filter(TelegramLink.user_id == row.user_id).first())
        finally:
            db.close()
        if link is None or not link.chat_id:
            return
        await bot_mod.send_text(link.chat_id, text, kb)
        _mark_notified(row.slug)  # слот тротлінгу — лише після успіху
    except Exception:
        _log.warning("tg notify for %s failed", row.slug, exc_info=True)
    finally:
        with _notify_lock:
            _notify_inflight.discard(row.slug)


# ---------------------------------------------------------------- сторінки

# ------------------------------------------------- сторінки для вчителів
# Увесь HTML/CSS/JS публічних сторінок живе в app.services.m1_pages
# (спільний layout, світла/темна тема, CSP з nonce). Тут — лише тонкі
# обгортки, щоб логіка відкриття не залежала від розмітки.

def _link_ctx(row: M1Link | None) -> dict | None:
    """Контекст ДЗ для картки на сторінці (ключі — див. m1_pages)."""
    if row is None:
        return None
    return {"subject": row.hw_subject or "", "title": row.hw_title or "",
            "due": row.hw_due or "",
            "kind": "gallery" if row.media_json else (row.kind or "")}


def _err_page(title: str, msg: str, icon: str = "😕",
              status: int = 502, ctx: dict | None = None) -> HTMLResponse:
    """Сторінка помилки; HTTP-статус задається ЯВНО (не з тексту).
    title/msg екрануються в m1_pages.error_page."""
    from app.services import m1_pages
    return m1_pages.error_page(title, msg, icon_name=icon, status=status, ctx=ctx)


def _json_for_script(obj) -> str:
    """JSON, безпечний для вбудови в <script>: екранує <, >, & та U+2028/9."""
    return (json.dumps(obj)
            .replace("<", "\u003c").replace(">", "\u003e")
            .replace("&", "\u0026")
            .replace("\u2028", "\u2028").replace("\u2029", "\u2029"))


def _gallery_page(row: M1Link) -> HTMLResponse:
    from app.services import m1_pages
    media = json.loads(row.media_json)
    items = [{"name": m.get("name") or "", "ext": m.get("ext") or "",
              "zip": m.get("zip") or ""} for m in media]
    return m1_pages.gallery_page(slug=row.slug, items=items,
                                 ctx=_link_ctx(row))


# кеш відрендереного HTML знімків нотаток: {snapshot_id: html}, FIFO
_NOTE_HTML_CACHE: dict[int, str] = {}
_NOTE_HTML_CACHE_MAX = 32
_NOTE_HTML_LOCK = threading.Lock()


def _note_page(row: M1Link) -> HTMLResponse:
    """Сторінка зданої нотатки (знімок на момент здачі / останнього
    «Оновити з нотатки»). HTML будується зі ЗБЕРЕЖЕНОГО Markdown знімка
    тим самим безпечним рендерером: вхід заморожений, тож вчитель бачить
    рівно здане, а виправлення рендерера застосовуються й до старих здач.
    Посилання на файли — лише вкладення зі знімка (файли власника)."""
    from app.services import m1_pages
    snap = load_note_snapshot(row)
    ctx = _link_ctx(row) or {}
    ctx["kind"] = "note"
    if snap is None:
        return _err_page("Нотатку не знайдено",
                         "Здана нотатка більше не доступна. Попросіть "
                         "студента здати роботу ще раз.", "🔍", status=404,
                         ctx=ctx)
    atts = note_attachments(snap)
    by_token = {str(a.get("token") or ""): a for a in atts if a.get("token")}

    def _resolve(token: str) -> dict | None:
        a = by_token.get(token)
        if not a:
            return None
        return {"name": a.get("name") or "файл", "size": a.get("size"),
                "url": a.get("url") or ""}

    # знімок незмінний → рендер кешуємо за id знімка (у межах процесу),
    # щоб анонімні відкриття не перераховували до 1 МБ Markdown щоразу
    body_html = _NOTE_HTML_CACHE.get(snap.id) if snap.id else None
    if body_html is None:
        try:
            body_html = m1_pages.markdown_to_safe_html(snap.body_md or "",
                                                       resolve_file=_resolve)
        except Exception:
            _log.warning("note render failed for %s", row.slug, exc_info=True)
            body_html = snap.body_html or ""
        if snap.id:
            with _NOTE_HTML_LOCK:
                _NOTE_HTML_CACHE[snap.id] = body_html
                while len(_NOTE_HTML_CACHE) > _NOTE_HTML_CACHE_MAX:
                    _NOTE_HTML_CACHE.pop(next(iter(_NOTE_HTML_CACHE)))
    files = [{"name": a.get("name") or "файл", "size": a.get("size"),
              "url": a.get("url") or "", "mime": a.get("content_type") or ""}
             for a in atts]
    updated = utc_to_kyiv(snap.created_at).isoformat() if snap.created_at else None
    return m1_pages.note_page(link_ctx=ctx, title=snap.title or "",
                              body_html=body_html, files=files,
                              updated_at=updated)


def _redirect_or_interstitial(target: str,
                              row: M1Link | None = None) -> Response:
    """Редірект лише на довірені хости itstep.org; інакше — проміжна
    сторінка з явним підтвердженням (захист від open redirect)."""
    if is_trusted_redirect_host(target):
        return RedirectResponse(target, status_code=302)
    try:
        check_url_syntax(target)
    except UnsafeUrl:
        return _err_page("Некоректне посилання",
                         "Ціль цього посилання недійсна.", "⚠️", status=400)
    from app.services import m1_pages
    return m1_pages.interstitial_page(target, ctx=_link_ctx(row))


def handle_open(row: M1Link, want_download: bool = False,
                loop: asyncio.AbstractEventLoop | None = None) -> Response:
    """Головна логіка відкриття: redirect (дефолт) або галерея.

    Галерея лише якщо: kind=file, маніфест є (усі файли підтримані +
    галочка при здачі) і це не пряме скачування.
    loop — event loop для TG-сповіщення (виклик іде з worker-потоку)."""
    if not row.active:
        return _err_page("Посилання вилучено",
                         "Власник деактивував це посилання.", "🔒",
                         status=410)
    register_open(row, loop)
    if row.kind == "note":
        # здана нотатка: сторінка зі знімком (і для /download теж —
        # «оригіналу»-файла в нотатки немає)
        return _note_page(row)
    if want_download and row.kind == "file":
        # пряме скачування оригіналу з fs-сервера itstep
        return _redirect_or_interstitial(row.target_url, row)
    if row.kind == "url" or not row.media_json:
        return _redirect_or_interstitial(row.target_url, row)
    return _gallery_page(row)


async def handle_media(row: M1Link, index: int) -> Response:
    try:
        data, ctype = await media_for(row, index)
    except MediaIndexError:
        # H3 fix: неіснуючий індекс медіа — чесна 404, а не IndexError/502
        return _err_page("Не знайдено",
                         "Такого елемента в галереї немає.", "🔍", status=404)
    except Exception:
        return _err_page("Помилка",
                         "Не вдалося отримати файл. Спробуйте ще раз "
                         "або скачайте оригінал.", "⚠️")
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "private, max-age=60",
                             "X-Content-Type-Options": "nosniff"})

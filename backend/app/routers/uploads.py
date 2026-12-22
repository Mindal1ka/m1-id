"""Завантаження файлів з коду: квитки на 30 хв і тимчасове сховище (staging).

Навіщо: MCP-агенту незручно (і ненадійно) вставляти байти файла в аргументи
інструмента як base64 — моделі «переписують» вміст і псують його. Тому агент
бере квиток і вантажить файл звичайним HTTP-запитом із коду (curl / python),
а потім передає інструментам лише `upload_id`.

POST   /api/uploads/tickets       — видати квиток (звичайна авторизація: сайт/MCP)
POST   /api/uploads/t/{secret}    — завантажити файл(и) за квитком, БЕЗ сесії:
                                    multipart (будь-яке ім'я поля, кілька файлів)
                                    або «сире» тіло з `?name=<ім'я файла>`
GET    /api/uploads               — мої тимчасові файли (не прострочені)
DELETE /api/uploads/{upload_id}   — видалити тимчасовий файл

Безпека:
- секрет квитка (`m1up_` + 43 символи urlsafe) живе лише в URL; у БД —
  sha256(секрет). Невідомий, битий і прострочений квиток дають однакову 404;
- байти пишуться потоком на диск з жорсткими лімітами (файл / квиток /
  кількість / квота користувача), у пам'яті нічого не накопичується;
- імена файлів санітуються, шляхи будуються лише з user_id і `up_<random>`;
- Content-Type клієнта не довіряємо: MIME визначаємо з імені файла.

Тимчасові файли живуть STAGING_TTL (2 год), квитки — TICKET_TTL (30 хв);
прибирання ліниве (на запитах) + `cleanup_expired()` для старту застосунку.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import shutil
import time
import urllib.parse
from datetime import datetime, timedelta
from email.utils import decode_rfc2231
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import BASE_DIR, get_settings
from app.core.responses import ApiError, ok
from app.db.base import SessionLocal
from app.db.models import UploadTicket, User, utcnow
from app.deps import MCP_SCOPE_KEY, get_current_user, get_db
from app.services.ratelimit import rate_limit, rate_limit_user

_log = logging.getLogger("m1id.uploads")

router = APIRouter(prefix="/api/uploads", tags=["uploads"])

TICKET_TTL = timedelta(minutes=30)
STAGING_TTL = timedelta(hours=2)
MAX_FILE_BYTES = 25 * 1024 * 1024        # на один файл
MAX_TICKET_BYTES = 60 * 1024 * 1024      # сумарно на один квиток
MAX_TICKET_FILES = 20                    # файлів на один квиток
MAX_USER_STAGED_BYTES = 200 * 1024 * 1024  # квота тимчасових файлів користувача
MAX_USER_STAGED_FILES = 200
MAX_ACTIVE_TICKETS = 10                  # активних квитків на користувача


def _env_bytes(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "").strip() or default))
    except ValueError:
        return default


# Глобальні запобіжники диска (staging ділить диск із SQLite-БД)
MAX_TOTAL_STAGED_BYTES = _env_bytes("M1ID_UPLOADS_MAX_TOTAL_BYTES", 5 * 1024 ** 3)
MIN_FREE_DISK_BYTES = _env_bytes("M1ID_UPLOADS_MIN_FREE_BYTES", 2 * 1024 ** 3)
_MULTIPART_OVERHEAD = 1 * 1024 * 1024    # межі/заголовки частин/текстові поля
_CHUNK = 256 * 1024

SECRET_PREFIX = "m1up_"
_SECRET_RE = re.compile(r"^m1up_[A-Za-z0-9_-]{43}$")
UPLOAD_ID_RE = re.compile(r"^up_[A-Za-z0-9_-]{22}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


# ------------------------------------------------------------------ сховище


def staging_root() -> Path:
    """Каталог тимчасових файлів. M1ID_UPLOADS_DIR — явне перевизначення;
    інакше поруч із файлом SQLite-БД (тести з тимчасовою БД не смітять у
    робочий каталог), а для БД у корені backend — backend/data/uploads."""
    env = os.environ.get("M1ID_UPLOADS_DIR", "").strip()
    if env:
        return Path(env)
    url = get_settings().db_url
    if url.startswith("sqlite"):
        db_path = url.split("///")[-1]
        if db_path and db_path != ":memory:":
            p = Path(db_path)
            if not p.is_absolute():
                p = Path.cwd() / p
            parent = p.resolve().parent
            if parent != BASE_DIR.resolve():
                return parent / "uploads"
    return BASE_DIR / "data" / "uploads"


def _user_dir(user_id: int) -> Path:
    return staging_root() / str(int(user_id))


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat() + "Z"


def _parse_iso(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).rstrip("Z"))
    except ValueError:
        return None


def safe_name(name: str | None, default: str = "file") -> str:
    """Безпечне ім'я файла: лише останній компонент шляху, без літери диска
    і керуючих символів; ≤200 символів. Ведучі крапки (`.gitignore`) і `..`
    всередині імені лишаються: після відкидання каталогів вони безпечні,
    а шляхи staging ім'я не використовують. Відкидаються лише `.` і `..`."""
    raw = (name or "").replace("\\", "/")
    raw = _DRIVE_RE.sub("", raw)
    base = raw.rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ord(ch) >= 32 and ord(ch) != 127).strip()
    if base in (".", ".."):
        base = ""
    return base[:200] or default


def normalize_raw_name(name: str, from_header: bool = False) -> str:
    """Ім'я з `?name=` або `X-File-Name` для raw-аплоаду.

    Starlette декодує query string і заголовки як latin-1, тож сирий UTF-8
    (curl не кодує не-ASCII в URL) стає «кракозябрами»: повертаємо байти й
    декодуємо як UTF-8. Заголовок додатково може бути percent-encoded
    (заголовки HTTP — лише ASCII); query-параметр Starlette вже розкодував,
    повторно не розкодовуємо, щоб не зіпсувати імена з `%`."""
    raw = name or ""
    try:
        raw = raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    if from_header:
        raw = urllib.parse.unquote(raw)
    return raw


def guess_mime(name: str) -> str:
    """MIME з імені файла (Content-Type клієнта не довіряємо)."""
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _public_meta(meta: dict) -> dict:
    return {k: meta.get(k) for k in
            ("upload_id", "name", "size", "mime", "sha256", "created_at", "expires_at")}


def _read_meta(path: Path) -> dict | None:
    try:
        meta = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _remove(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:  # fail-soft: прибере наступне прибирання
            _log.warning("uploads: не вдалось видалити %s: %r", p.name, exc)


def _list_user(user_id: int) -> list[dict]:
    """Непрострочені тимчасові файли користувача (прострочені — видаляє)."""
    d = _user_dir(user_id)
    if not d.is_dir():
        return []
    now = utcnow()
    out: list[dict] = []
    for mp in d.glob("up_*.json"):
        meta = _read_meta(mp)
        bp = mp.with_suffix(".bin")
        exp = _parse_iso((meta or {}).get("expires_at", ""))
        if meta is None or exp is None or exp <= now or not bp.is_file():
            _remove(mp, bp)
            continue
        if meta.get("user_id") != int(user_id):
            continue
        out.append(meta)
    out.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    return out


def get_staged(user_id: int, upload_id: str) -> tuple[dict, Path] | None:
    """Тимчасовий файл користувача → (meta, шлях до байтів) або None.
    Чужий, неіснуючий і прострочений upload_id дають однаковий None."""
    if not UPLOAD_ID_RE.match(upload_id or ""):
        return None
    d = _user_dir(user_id)
    mp, bp = d / f"{upload_id}.json", d / f"{upload_id}.bin"
    meta = _read_meta(mp) if mp.is_file() else None
    if meta is None or meta.get("user_id") != int(user_id) or not bp.is_file():
        return None
    exp = _parse_iso(meta.get("expires_at", ""))
    if exp is None or exp <= utcnow():
        _remove(mp, bp)
        return None
    return meta, bp


def delete_staged(user_id: int, upload_id: str) -> bool:
    found = get_staged(user_id, upload_id)
    if found is None:
        return False
    _meta, bp = found
    _remove(bp.with_suffix(".json"), bp)
    return True


def _orphan_part_bytes(user_id: int) -> int:
    """Розмір недописаних `.part` користувача. Викликається під його замком,
    тож «живих» потоків у цей момент немає — це сироти після збою."""
    d = _user_dir(user_id)
    total = 0
    if d.is_dir():
        for p in d.glob("up_*.part"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


# ---- глобальний облік staging: розмір каталогу (кеш ~30 с) + байти «в польоті»
_disk_lock = threading.Lock()
_disk_total: int | None = None
_disk_total_at = 0.0
_DISK_CACHE_TTL = 30.0
_inflight_bytes = 0


def _scan_staging_bytes() -> int:
    root = staging_root()
    total = 0
    if root.is_dir():
        for p in root.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    return total


def _staging_total() -> int:
    """Поточний розмір staging (кешований; без байтів «в польоті»)."""
    global _disk_total, _disk_total_at
    with _disk_lock:
        if _disk_total is not None and time.monotonic() - _disk_total_at < _DISK_CACHE_TTL:
            return _disk_total
    total = _scan_staging_bytes()
    with _disk_lock:
        _disk_total, _disk_total_at = total, time.monotonic()
    return total


def _invalidate_staging_total() -> None:
    global _disk_total
    with _disk_lock:
        _disk_total = None


def _add_staging_total(n: int) -> None:
    global _disk_total
    with _disk_lock:
        if _disk_total is not None:
            _disk_total += int(n)


def _free_disk_bytes() -> int | None:
    probe = staging_root()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _global_headroom() -> int:
    """Скільки ще байтів можна прийняти в staging глобально: менше з ліміту
    MAX_TOTAL_STAGED_BYTES і вільного місця понад MIN_FREE_DISK_BYTES,
    з урахуванням байтів, зарезервованих запитами, що вже йдуть."""
    total = _staging_total()
    free = _free_disk_bytes()
    with _disk_lock:
        inflight = _inflight_bytes
    left = MAX_TOTAL_STAGED_BYTES - total - inflight
    if free is not None:
        left = min(left, free - MIN_FREE_DISK_BYTES - inflight)
    return left


def _reserve(n: int) -> None:
    global _inflight_bytes
    with _disk_lock:
        _inflight_bytes += int(n)


def _release(n: int) -> None:
    global _inflight_bytes
    with _disk_lock:
        _inflight_bytes = max(0, _inflight_bytes - int(n))


def _storage_full() -> ApiError:
    return ApiError(507, "storage_full", "files", "uploads_temporarily_unavailable")


def cleanup_expired() -> dict:
    """Прибрати прострочені квитки (БД) і тимчасові файли (диск).
    Безпечно викликати будь-коли (старт застосунку, періодично)."""
    removed_files = 0
    removed_tickets = 0
    now = utcnow()
    root = staging_root()
    if root.is_dir():
        for udir in root.iterdir():
            if not udir.is_dir():
                continue
            for mp in udir.glob("up_*.json"):
                meta = _read_meta(mp)
                exp = _parse_iso((meta or {}).get("expires_at", ""))
                if meta is None or exp is None or exp <= now:
                    _remove(mp, mp.with_suffix(".bin"))
                    removed_files += 1
            # «сироти»: недописані .part і .bin без .json (збій посеред запиту)
            for p in list(udir.glob("up_*.part")) + list(udir.glob("up_*.bin")):
                if p.suffix == ".bin" and p.with_suffix(".json").exists():
                    continue
                try:
                    age = time.time() - p.stat().st_mtime
                except OSError:
                    continue
                if age > 3600:
                    _remove(p)
            try:
                udir.rmdir()  # лише якщо порожній
            except OSError:
                pass
    db = SessionLocal()
    try:
        removed_tickets = (db.query(UploadTicket)
                           .filter(UploadTicket.expires_at <= now)
                           .delete(synchronize_session=False))
        db.commit()
    except Exception as exc:  # noqa: BLE001 — таблиці ще може не бути
        db.rollback()
        _log.warning("uploads: прибирання квитків не вдалось: %r", exc)
    finally:
        db.close()
    _invalidate_staging_total()  # наступний запит перерахує розмір staging
    return {"files": removed_files, "tickets": removed_tickets}


_cleanup_lock = threading.Lock()
_last_cleanup = 0.0
_CLEANUP_EVERY = 120.0


async def _maybe_cleanup() -> None:
    """Ліниве прибирання не частіше ніж раз на 2 хв (у фоні, без збою запиту)."""
    global _last_cleanup
    now = time.monotonic()
    with _cleanup_lock:
        if now - _last_cleanup < _CLEANUP_EVERY:
            return
        _last_cleanup = now
    try:
        await asyncio.to_thread(cleanup_expired)
    except Exception as exc:  # noqa: BLE001
        _log.warning("uploads: lazy cleanup: %r", exc)


# ------------------------------------------------------------------ квитки


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def _upload_url(secret: str) -> str:
    from app.services import links  # лінивий імпорт: важкий модуль
    # mapi.<domain>, НЕ <domain>: там фронт, POST віддав би HTML (200)
    return f"{links.api_base_url()}/api/uploads/t/{secret}"


def _examples(url: str) -> dict:
    return {
        "curl_multipart": f'curl -sS -F "file=@report.pdf" -F "file=@photo.jpg" "{url}"',
        "curl_raw": f'curl -sS --data-binary "@report.pdf" "{url}?name=report.pdf"',
        "python_requests": (
            "import requests\n"
            f'url = "{url}"\n'
            "with open('report.pdf', 'rb') as f:\n"
            "    r = requests.post(url, files=[('file', ('report.pdf', f))], timeout=300)\n"
            "r.raise_for_status()\n"
            "print([x['upload_id'] for x in r.json()['data']['items']])"),
        "python_httpx": (
            "import httpx\n"
            f'url = "{url}"\n'
            "data = open('report.pdf', 'rb').read()\n"
            "r = httpx.post(url, params={'name': 'report.pdf'}, content=data, timeout=300)\n"
            "r.raise_for_status()\n"
            "print(r.json()['data']['items'][0]['upload_id'])"),
    }


def ticket_view(secret: str, row: UploadTicket) -> dict:
    url = _upload_url(secret)
    return {
        "upload_url": url,
        "expires_at": _iso(row.expires_at),
        "expires_in": max(0, int((row.expires_at - utcnow()).total_seconds())),
        "max_file_bytes": MAX_FILE_BYTES,
        "max_total_bytes": MAX_TICKET_BYTES,
        "max_files": MAX_TICKET_FILES,
        "staging_ttl_seconds": int(STAGING_TTL.total_seconds()),
        "how": ("POST the bytes to upload_url from code: multipart/form-data (any "
                "field name, several files allowed) or a raw body with ?name=<file "
                "name>; non-ASCII names: percent-encode ?name= (or send multipart "
                "with a filename). The response data.items[] has upload_id for each file; pass "
                "{\"upload_id\": \"up_...\"} in the `files` of an M1 tool. No auth "
                "header needed: the URL itself is the credential - do not share it."),
        "examples": _examples(url),
    }


@router.post("/tickets", dependencies=[rate_limit_user(times=30, per_seconds=600,
                                                       name="upload_tickets")])
async def tickets_create(request: Request,
                         user: User = Depends(get_current_user),
                         db: Session = Depends(get_db)) -> dict:
    """Видати квиток на завантаження (діє 30 хв). Секрет повертається один
    раз — у `upload_url`; у БД лишається тільки його sha256."""
    await _maybe_cleanup()
    note = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            note = str(body.get("note") or "")[:200]
    except Exception:  # noqa: BLE001 — тіло необов'язкове
        pass
    now = utcnow()
    active = (db.query(UploadTicket)
              .filter(UploadTicket.user_id == user.id, UploadTicket.expires_at > now)
              .order_by(UploadTicket.created_at.desc(), UploadTicket.id.desc()).all())
    for old in active[MAX_ACTIVE_TICKETS - 1:]:  # найстаріші понад ліміт — геть
        db.delete(old)
    source = "mcp" if (request.scope.get("extensions") or {}).get(MCP_SCOPE_KEY) else "web"
    secret = SECRET_PREFIX + secrets.token_urlsafe(32)
    row = UploadTicket(user_id=user.id, token_hash=_hash(secret),
                       expires_at=now + TICKET_TTL, created_at=now,
                       used_bytes=0, files_count=0, source=source, note=note)
    db.add(row)
    db.commit()
    return ok(ticket_view(secret, row))


def _find_ticket(db: Session, secret: str) -> UploadTicket:
    """Квиток за секретом. Пошук — за sha256 (індекс), тож час відповіді не
    залежить від збігу префікса секрету; усі відмови — однакова 404."""
    row = None
    if _SECRET_RE.match(secret or ""):
        h = _hash(secret)
        row = db.query(UploadTicket).filter(UploadTicket.token_hash == h).first()
        if row is not None and not secrets.compare_digest(row.token_hash, h):
            row = None
    if row is None or row.expires_at <= utcnow():
        raise ApiError(404, "not_found", "ticket", "ticket_not_found_or_expired")
    return row


# ------------------------------------------------------------------ потоковий прийом


class _Staged:
    """Один файл, що пишеться на диск: розмір, sha256, тимчасовий .part."""

    def __init__(self, user_id: int, name: str):
        self.upload_id = "up_" + secrets.token_urlsafe(16)
        self.name = safe_name(name)
        self.dir = _user_dir(user_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.part = self.dir / f"{self.upload_id}.part"
        self.fh = open(self.part, "wb")  # noqa: SIM115 — закриваємо в close()
        self.size = 0
        self.sha = hashlib.sha256()

    def write(self, data: bytes) -> None:
        self.fh.write(data)
        self.sha.update(data)
        self.size += len(data)

    def close(self) -> None:
        if not self.fh.closed:
            self.fh.close()

    def discard(self) -> None:
        self.close()
        _remove(self.part)


class _Limits:
    """Ліміти одного запиту з урахуванням уже використаного квитком, квоти
    користувача (разом із сиротами `.part`) і глобального запасу диска."""

    def __init__(self, ticket: UploadTicket, staged: list[dict],
                 orphan_bytes: int = 0, global_left: int | None = None):
        ticket_left = MAX_TICKET_BYTES - int(ticket.used_bytes or 0)
        user_left = (MAX_USER_STAGED_BYTES - int(orphan_bytes)
                     - sum(int(m.get("size") or 0) for m in staged))
        self.bytes_left = min(ticket_left, user_left)
        self.reason = "quota" if user_left < ticket_left else "ticket"
        if global_left is not None and global_left < self.bytes_left:
            self.bytes_left = global_left
            self.reason = "global"
        self.files_left = min(MAX_TICKET_FILES - int(ticket.files_count or 0),
                              MAX_USER_STAGED_FILES - len(staged))

    def too_large_total(self) -> ApiError:
        if self.reason == "global":
            return _storage_full()
        if self.reason == "quota":
            return ApiError(413, "quota_exceeded", "files",
                            "staged_uploads_quota_200mb_exceeded")
        return ApiError(413, "payload_too_large", "files", "ticket_total_max_60mb")


def _file_too_large(name: str) -> ApiError:
    return ApiError(413, "file_too_large", "files", f"{name}: max_25mb")


async def _receive_raw(request: Request, user_id: int, name: str,
                       lim: _Limits) -> list[_Staged]:
    if lim.files_left < 1:
        raise ApiError(413, "too_many_files", "files", "ticket_max_files_reached")
    st = _Staged(user_id, name or "upload.bin")
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            st.write(chunk)
            if st.size > MAX_FILE_BYTES:
                raise _file_too_large(st.name)
            if st.size > lim.bytes_left:
                raise lim.too_large_total()
        st.close()
        return [st]
    except BaseException:
        st.discard()
        raise


_FNAME_STAR_RE = re.compile(rb'filename\*\s*=\s*("[^"]*"|[^;\s]+)', re.I)


def _rfc2231_filename(disposition: bytes) -> bytes | None:
    """`filename*=UTF-8''%D0%97...` (RFC 5987/2231): python-multipart його
    ігнорує. Повертає ім'я як UTF-8 байти або None."""
    m = _FNAME_STAR_RE.search(disposition or b"")
    if not m:
        return None
    val = m.group(1).strip(b'"').decode("latin-1")
    charset, _lang, text = decode_rfc2231(val)
    try:
        name = urllib.parse.unquote(text, encoding=charset or "utf-8", errors="replace")
    except LookupError:  # невідоме кодування
        name = urllib.parse.unquote(text, errors="replace")
    return name.encode("utf-8") if name else None


async def _receive_multipart(request: Request, user_id: int, boundary: bytes,
                             lim: _Limits) -> list[_Staged]:
    """Потоковий розбір multipart (python-multipart) з записом файлів одразу
    на диск. Частини без filename (звичайні поля) ігноруються."""
    from python_multipart.multipart import MultipartParser, parse_options_header

    events: list[tuple[str, bytes]] = []

    def _cb(kind: str):
        def f(data: bytes | None = None, start: int = 0, end: int = 0) -> None:
            events.append((kind, bytes(data[start:end]) if data is not None else b""))
        return f

    parser = MultipartParser(boundary, {
        "on_part_begin": lambda: events.append(("part_begin", b"")),
        "on_part_data": _cb("part_data"),
        "on_part_end": lambda: events.append(("part_end", b"")),
        "on_header_field": _cb("header_field"),
        "on_header_value": _cb("header_value"),
        "on_header_end": lambda: events.append(("header_end", b"")),
        "on_headers_finished": lambda: events.append(("headers_finished", b"")),
        "on_end": lambda: events.append(("end", b"")),
    })

    done: list[_Staged] = []
    cur: _Staged | None = None
    hdr_field = bytearray()
    hdr_value = bytearray()
    headers: dict[bytes, bytes] = {}
    total = 0
    raw_total = 0
    ended = False
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            raw_total += len(chunk)
            if raw_total > lim.bytes_left + _MULTIPART_OVERHEAD:
                raise lim.too_large_total()
            try:
                parser.write(chunk)
            except Exception as exc:  # noqa: BLE001 — битий multipart
                raise ApiError(422, "bad_multipart", "files", "malformed_multipart") from exc
            for kind, data in events:
                if kind == "part_begin":
                    headers = {}
                    hdr_field.clear()
                    hdr_value.clear()
                    cur = None
                elif kind == "header_field":
                    hdr_field += data
                elif kind == "header_value":
                    hdr_value += data
                elif kind == "header_end":
                    headers[bytes(hdr_field).lower()] = bytes(hdr_value)
                    hdr_field.clear()
                    hdr_value.clear()
                elif kind == "headers_finished":
                    _disp, opts = parse_options_header(
                        headers.get(b"content-disposition", b""))
                    fname = opts.get(b"filename")
                    if fname is None:
                        fname = _rfc2231_filename(headers.get(b"content-disposition", b""))
                    if fname is not None:
                        if len(done) + 1 > lim.files_left:
                            raise ApiError(413, "too_many_files", "files",
                                           f"max_{MAX_TICKET_FILES}_files_per_ticket")
                        cur = _Staged(user_id, fname.decode("utf-8", "replace"))
                elif kind == "part_data":
                    if cur is not None:
                        cur.write(data)
                        total += len(data)
                        if cur.size > MAX_FILE_BYTES:
                            raise _file_too_large(cur.name)
                        if total > lim.bytes_left:
                            raise lim.too_large_total()
                elif kind == "part_end":
                    if cur is not None:
                        cur.close()
                        if cur.size == 0:
                            cur.discard()  # порожнє поле <input type=file> — пропускаємо
                        else:
                            done.append(cur)
                        cur = None
                elif kind == "end":
                    ended = True
            events.clear()
        try:
            parser.finalize()
        except Exception:  # noqa: BLE001
            pass
        if not ended:
            raise ApiError(422, "bad_multipart", "files", "incomplete_multipart")
        return done
    except BaseException:
        if cur is not None:
            cur.discard()
        for st in done:
            st.discard()
        raise


# Замок на КОРИСТУВАЧА (не на квиток): інакше паралельні аплоади за різними
# квитками бачать однаковий знімок квоти й разом її перевищують.
_user_locks: dict[int, asyncio.Lock] = {}
_user_locks_guard = threading.Lock()


def _user_lock(user_id: int) -> asyncio.Lock:
    with _user_locks_guard:
        if len(_user_locks) > 1000:  # прибираємо невикористані
            for k in [k for k, v in _user_locks.items() if not v.locked()]:
                _user_locks.pop(k, None)
        lock = _user_locks.get(user_id)
        if lock is None:
            lock = _user_locks[user_id] = asyncio.Lock()
        return lock


@router.post("/t/{secret}", dependencies=[rate_limit(times=60, per_seconds=60,
                                                     name="upload_ticket_post")])
async def ticket_upload(secret: str, request: Request, name: str = "",
                        db: Session = Depends(get_db)) -> dict:
    """Завантажити файл(и) за квитком (без сесії — квиток і є доступом).

    multipart/form-data: усі частини з filename стають окремими файлами;
    будь-який інший Content-Type: тіло = один файл, ім'я — `?name=`.
    Відповідь: `items` = [{upload_id, name, size, mime, sha256, expires_at}]."""
    await _maybe_cleanup()
    ticket = _find_ticket(db, secret)
    async with _user_lock(ticket.user_id):
        db.refresh(ticket)
        if ticket.expires_at <= utcnow():
            raise ApiError(404, "not_found", "ticket", "ticket_not_found_or_expired")
        staged = await asyncio.to_thread(_list_user, ticket.user_id)
        orphans = await asyncio.to_thread(_orphan_part_bytes, ticket.user_id)
        global_left = await asyncio.to_thread(_global_headroom)
        if global_left <= 0:
            raise _storage_full()
        lim = _Limits(ticket, staged, orphans, global_left)
        if lim.files_left <= 0:
            raise ApiError(413, "too_many_files", "files",
                           "ticket_or_quota_max_files_reached")
        if lim.bytes_left <= 0:
            raise lim.too_large_total()
        cl = request.headers.get("content-length")
        cl_n = int(cl) if cl and cl.isascii() and cl.isdigit() else None
        if cl_n is not None and cl_n > lim.bytes_left + _MULTIPART_OVERHEAD:
            raise lim.too_large_total()
        # Резервуємо глобальний запас на час потоку, щоб паралельні запити
        # інших користувачів його бачили; корисних байтів не більше за тіло.
        reserved = lim.bytes_left if cl_n is None else min(lim.bytes_left, cl_n)
        _reserve(reserved)
        try:
            out = await _accept(request, ticket, name, lim, db)
        finally:
            _release(reserved)
    return ok({"items": out,
               "ticket": {"used_bytes": ticket.used_bytes, "files_count": ticket.files_count,
                          "expires_at": _iso(ticket.expires_at)}})


async def _accept(request: Request, ticket: UploadTicket, name: str,
                  lim: _Limits, db: Session) -> list[dict]:
    """Прийом тіла і фіксація файлів; викликається під замком користувача."""
    ctype = request.headers.get("content-type", "")
    if ctype.lower().startswith("multipart/form-data"):
        from python_multipart.multipart import parse_options_header
        _ct, params = parse_options_header(ctype)
        boundary = params.get(b"boundary")
        if not boundary:
            raise ApiError(422, "bad_multipart", "files", "missing_boundary")
        items = await _receive_multipart(request, ticket.user_id, boundary, lim)
    else:
        raw_name = (normalize_raw_name(name) if name else
                    normalize_raw_name(request.headers.get("x-file-name", ""),
                                       from_header=True))
        items = await _receive_raw(request, ticket.user_id, raw_name, lim)

    if not items:
        raise ApiError(422, "file_required", "files",
                       "no file parts: send files with a filename "
                       "(curl -F \"file=@path\") or a raw body with ?name=")
    if any(st.size == 0 for st in items):
        for st in items:
            st.discard()
        raise ApiError(422, "file_required", "files", "empty_file")

    now = utcnow()
    exp = now + STAGING_TTL
    out: list[dict] = []
    try:
        for st in items:
            meta = {
                "upload_id": st.upload_id, "user_id": int(ticket.user_id),
                "name": st.name, "size": st.size, "mime": guess_mime(st.name),
                "sha256": st.sha.hexdigest(), "created_at": _iso(now),
                "expires_at": _iso(exp), "ticket_id": ticket.id,
            }
            os.replace(st.part, st.part.with_suffix(".bin"))
            st.part.with_suffix(".json").write_text(
                json.dumps(meta, ensure_ascii=False), "utf-8")
            out.append(_public_meta(meta))
        ticket.used_bytes = int(ticket.used_bytes or 0) + sum(st.size for st in items)
        ticket.files_count = int(ticket.files_count or 0) + len(items)
        db.commit()
    except BaseException:
        for st in items:
            _remove(st.part, st.part.with_suffix(".bin"), st.part.with_suffix(".json"))
        raise
    _add_staging_total(sum(st.size for st in items))
    return out


# ------------------------------------------------------------------ мої тимчасові файли


@router.get("")
async def uploads_list(user: User = Depends(get_current_user)) -> dict:
    """Мої тимчасові файли (ще не прострочені), новіші першими."""
    await _maybe_cleanup()
    items = await asyncio.to_thread(_list_user, user.id)
    return ok({"items": [_public_meta(m) for m in items],
               "total_bytes": sum(int(m.get("size") or 0) for m in items),
               "quota_bytes": MAX_USER_STAGED_BYTES})


@router.delete("/{upload_id}")
async def uploads_delete(upload_id: str, user: User = Depends(get_current_user)) -> dict:
    """Видалити тимчасовий файл. Чужий і неіснуючий — однакова 404."""
    if not await asyncio.to_thread(delete_staged, user.id, upload_id):
        raise ApiError(404, "not_found", "upload_id", "upload_not_found")
    return ok({"deleted": True})

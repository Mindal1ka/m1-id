"""Редагування здачі ДЗ ПІСЛЯ здачі («Змінити здачу» / «Замінити роботу»).

Два шляхи:

1. M1 Provider (у ДЗ є активне коротке посилання користувача): змінюємо
   ЦІЛЬ того самого посилання /api/v1/files/<slug> — новий файл(и) або URL.
   MyStat не чіпаємо взагалі: у filename здачі вже лежить наше посилання,
   тож вчитель одразу бачить новий вміст. Кожна зміна пишеться в історію
   версій (таблиця `m1_link_versions` у links.db, до HISTORY_MAX записів
   на посилання) — студент бачить попередні варіанти й може повернути
   будь-який (restore створює НОВУ версію-копію, історія лінійна).

2. Пряма здача (itstep), статус 2 «на перевірці»: `replace_submission`
   — одна дія «видалити здачу → здати нову». Увесь вміст валідується ДО
   видалення; якщо після видалення MyStat не прийняв нову здачу — чесна
   помилка `hw_replace_resubmit_required` (робота знята з перевірки, її
   треба здати ще раз; фронт зберігає вибрані файли/текст для повтору).

Ліміти як у здачі: 25 МБ на файл, 60 МБ сумарно, 50 файлів.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import threading
import zipfile
from datetime import datetime
from urllib.parse import unquote, urlsplit

from sqlalchemy import Column, DateTime, Integer, String, Text, text

from app.core.clock import utc_to_kyiv
from app.core.responses import ApiError
from app.services import links

_log = logging.getLogger("m1id.submission_edit")

MAX_FILE_SIZE = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 60 * 1024 * 1024
MAX_FILES = 50
MAX_URL_LEN = 2048
HISTORY_MAX = 20
# паузи між повторами здачі, якщо MyStat після видалення ще віддає status 2
RESUBMIT_RETRY_DELAYS: tuple[float, ...] = (1.5, 3.0)

_IMAGE_EXT = ("png", "jpg", "jpeg")
_MEDIA_EXT = ("png", "jpg", "jpeg", "webp", "mp4", "webm")


# ================================================================ схема БД

class LinkVersion(links.LinkBase):
    """Версія цілі короткого посилання (історія змін здачі).

    Остання (найбільший `version`) — поточний стан посилання.
    media_json — маніфест галереї, що діяв у цій версії ('' = редирект);
    manifest_json — маніфест, ЯКЩО галерея для цього вмісту можлива
    (для перемикача «відкривати в браузері» без повторного завантаження)."""

    __tablename__ = "m1_link_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    slug = Column(String(16), index=True, nullable=False)
    user_id = Column(Integer, index=True, default=0)
    version = Column(Integer, default=1)
    kind = Column(String(8), default="url")
    target_url = Column(Text, default="")
    media_json = Column(Text, default="")
    manifest_json = Column(Text, default="")
    label = Column(String(255), default="")
    size = Column(Integer, default=0)
    source = Column(String(16), default="replace")
    restored_from = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=links.utcnow)


# Легка міграція: колонки, яких може не бути у старішій таблиці
# (ALTER TABLE ADD COLUMN, якщо відсутні). Нові колонки додавати сюди.
_EXTRA_COLUMNS: dict[str, str] = {
    "manifest_json": "TEXT DEFAULT ''",
    "restored_from": "INTEGER",
    "size": "INTEGER DEFAULT 0",
}

_schema_ready = False
_schema_lock = threading.Lock()


def ensure_schema() -> None:
    """Створити таблицю версій (checkfirst) і докинути відсутні колонки.
    Ідемпотентно; виконується один раз на процес."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        eng = links.get_engine()
        LinkVersion.__table__.create(eng, checkfirst=True)
        with eng.begin() as conn:
            have = {r[1] for r in conn.execute(
                text("PRAGMA table_info(m1_link_versions)"))}
            for col, ddl in _EXTRA_COLUMNS.items():
                if col not in have:
                    conn.execute(text(
                        f"ALTER TABLE m1_link_versions ADD COLUMN {col} {ddl}"))
        _schema_ready = True


# ================================================================ helpers

_slug_locks: dict[str, asyncio.Lock] = {}


def _lock_for(slug: str) -> asyncio.Lock:
    lk = _slug_locks.get(slug)
    if lk is None:
        if len(_slug_locks) > 2048:
            _slug_locks.clear()
        lk = _slug_locks[slug] = asyncio.Lock()
    return lk


def _iso(dt: datetime | None) -> str | None:
    return utc_to_kyiv(dt).isoformat() if dt else None


def _name_from_url(url: str) -> str:
    try:
        p = urlsplit(url or "")
    except ValueError:
        return ""
    seg = [s for s in unquote(p.path).split("/") if s]
    return (seg[-1] if seg else (p.hostname or ""))[:255]


def _label_for(row: links.M1Link) -> str:
    """Підпис поточного вмісту для історії: ім'я з маніфесту або з URL."""
    if row.kind == "file":
        try:
            from app.services.m1_files_bridge import parts_from_manifest
            name, _parts = parts_from_manifest(row.media_json)
        except Exception:
            name = ""
        return name or _name_from_url(row.target_url) or "Файл"
    return (row.target_url or "")[:255]


def _purge_media_cache(slug: str) -> None:
    """Скинути кеш медіа галереї цього посилання (вміст змінився)."""
    try:
        with links._media_lock:
            for k in [k for k in links._media_cache if k.startswith(f"{slug}:")]:
                _ts, data, _ct = links._media_cache.pop(k)
                links._media_cache_bytes -= len(data)
    except Exception:
        _log.debug("media cache purge failed for %s", slug, exc_info=True)


def _load_owned(db, slug: str, user_id: int, *, need_active: bool = True
                ) -> links.M1Link:
    row = db.get(links.M1Link, slug)
    if row is None:
        raise ApiError(404, "link_not_found", "slug", "посилання не знайдено")
    if int(row.user_id or 0) != int(user_id):
        raise ApiError(403, "forbidden", "slug", "not_your_link")
    if need_active and not row.active:
        raise ApiError(409, "link_inactive", "slug", "link_revoked")
    return row


def _versions(db, slug: str) -> list[LinkVersion]:
    return (db.query(LinkVersion).filter(LinkVersion.slug == slug)
            .order_by(LinkVersion.version.desc()).all())


def _seed_original(db, row: links.M1Link) -> None:
    """Перша зміна посилання: зберегти початковий стан як версію 1."""
    if db.query(LinkVersion.id).filter(LinkVersion.slug == row.slug).first():
        return
    db.add(LinkVersion(
        slug=row.slug, user_id=row.user_id, version=1, kind=row.kind,
        target_url=row.target_url or "", media_json=row.media_json or "",
        manifest_json=row.media_json or "", label=_label_for(row), size=0,
        source="submit", created_at=row.created_at or links.utcnow()))
    db.flush()


def _record(db, row: links.M1Link, *, source: str, label: str, size: int = 0,
            manifest: list[dict] | None = None,
            restored_from: int | None = None) -> LinkVersion:
    """Записати ПОТОЧНИЙ стан row новою версією + обрізати історію."""
    last = (db.query(LinkVersion).filter(LinkVersion.slug == row.slug)
            .order_by(LinkVersion.version.desc()).first())
    v = LinkVersion(
        slug=row.slug, user_id=row.user_id,
        version=(last.version + 1) if last else 1, kind=row.kind,
        target_url=row.target_url or "", media_json=row.media_json or "",
        manifest_json=json.dumps(manifest, ensure_ascii=False) if manifest else "",
        label=(label or "")[:255], size=max(0, int(size or 0)), source=source,
        restored_from=restored_from, created_at=links.utcnow())
    db.add(v)
    db.flush()
    old = (db.query(LinkVersion).filter(LinkVersion.slug == row.slug)
           .order_by(LinkVersion.version.desc()).offset(HISTORY_MAX).all())
    for o in old:
        db.delete(o)
    if old:
        # обрізана версія могла бути єдиним посиланням на знімок нотатки
        db.flush()
        try:
            from app.services import note_submit
            links.ensure_note_schema()
            note_submit.prune_note_snapshots(db, row.slug, row.target_url or "")
        except Exception:
            _log.warning("prune note snapshots failed for %s", row.slug,
                         exc_info=True)
    return v


def version_view(v: LinkVersion, current: bool) -> dict:
    return {
        "version": v.version,
        "kind": v.kind,
        "target_url": v.target_url,
        "label": v.label,
        "size": v.size or 0,
        "gallery": bool(v.media_json),
        "gallery_possible": bool(v.manifest_json or v.media_json),
        "source": v.source,
        "restored_from": v.restored_from,
        "created_at": _iso(v.created_at),
        "current": current,
    }


def edit_view(db, row: links.M1Link) -> dict:
    """link_view + історія версій + що зараз здано (для модалки редагування)."""
    vs = _versions(db, row.slug)
    out = links.link_view(row)
    cur = vs[0] if vs else None
    out["history"] = [version_view(v, i == 0) for i, v in enumerate(vs)]
    out["current_label"] = (cur.label if cur else "") or _label_for(row)
    out["current_size"] = (cur.size if cur else 0) or 0
    out["gallery_possible"] = row.kind == "file" and bool(
        row.media_json or (cur and (cur.manifest_json or cur.media_json))
        or links.is_supported_name(out["current_label"]))
    out["updated_at"] = _iso(cur.created_at) if cur else out.get("created_at")
    out["account_seq"] = row.account_seq
    return out


# ================================================================ файли

def validate_files(files: list[tuple[str, bytes, str]], *,
                   field: str = "files") -> None:
    """Ліміти як у здачі: ≤50 файлів, ≤25 МБ кожен, ≤60 МБ разом, не порожні."""
    if not files:
        raise ApiError(422, "hw_file_required", field, "at_least_one_file")
    if len(files) > MAX_FILES:
        raise ApiError(422, "hw_too_many_files", field, "max_50_files")
    total = 0
    for n, d, _ct in files:
        if not d:
            raise ApiError(422, "file_required", field, f"empty_file:{n}"[:200])
        if len(d) > MAX_FILE_SIZE:
            raise ApiError(422, "hw_file_too_large", field, (n or "file")[:200])
        total += len(d)
    if total > MAX_TOTAL_BYTES:
        raise ApiError(413, "hw_payload_too_large", field,
                       "total_files_size_exceeds_60mb")


def _base_name(account, homework_id: int) -> str:
    bad = '\\/:*?"<>|'

    def clean(s: str) -> str:
        return "".join(ch for ch in s if ch not in bad).strip(".")

    parts = (getattr(account, "fio", "") or "").split()
    surname = clean(parts[0]) if parts else ""
    firstname = clean(parts[1]) if len(parts) > 1 else ""
    return "_".join(p for p in (surname, firstname) if p) or f"homework-{homework_id}"


def pack_files(files: list[tuple[str, bytes, str]], *, base: str,
               rename: bool = True, compress_level: int = 6,
               force_zip: bool = False
               ) -> tuple[str, bytes, str, list[str]]:
    """Файли → один файл для fs: (ім'я, байти, тип, імена всередині zip).

    • один файл лишається як є (за rename — «Прізвище_Ім'я.ext»);
    • кілька → один .zip «Прізвище_Ім'я.zip», всередині — перейменовані
      (або оригінальні, якщо rename=False) з лічильником для повторів типу.
    • force_zip=True — архів навіть для одного файлу (пробне пакування
      перед «Замінити роботу», як це робить app_data.submit_homework).
    Архів > 25 МБ → hw_file_too_large."""
    from app.services.app_data import _safe_filename

    files = [(_safe_filename(n), d, ct) for n, d, ct in files]
    if len(files) == 1 and not force_zip:
        n, d, ct = files[0]
        if rename:
            dot = n.rfind(".")
            n = f"{base}{n[dot:].lower() if dot >= 0 else ''}"
        return n, d, ct or "application/octet-stream", []
    counts: dict[str, int] = {}
    for n, _d, _ct in files:
        e = n.rsplit(".", 1)[-1].lower() if "." in n else ""
        counts[e] = counts.get(e, 0) + 1
    seen: dict[str, int] = {}
    used: set[str] = set()
    inner_names: list[str] = []
    buf = io.BytesIO()
    level = max(0, min(int(compress_level), 9))
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=level or None) as zf:
        for n, d, _ct in files:
            dot = n.rfind(".")
            ext = (n[dot:] if dot >= 0 else "").lower()
            key = ext.lstrip(".")
            k = seen.get(key, 0) + 1
            seen[key] = k
            if rename:
                inner = f"{base}{ext}" if counts.get(key, 0) == 1 else f"{base}_{k}{ext}"
            else:
                inner = n
            # дублікати імен (rename=False) → суфікс, щоб не затерти в архіві
            stem, i = inner, 2
            while inner.lower() in used:
                sdot = stem.rfind(".")
                inner = (f"{stem[:sdot]}_{i}{stem[sdot:]}" if sdot > 0
                         else f"{stem}_{i}")
                i += 1
            used.add(inner.lower())
            inner_names.append(inner)
            zf.writestr(inner, d)
    data = buf.getvalue()
    if len(data) > MAX_FILE_SIZE:
        raise ApiError(422, "hw_file_too_large", "files", f"{base}.zip")
    return f"{base}.zip", data, "application/zip", inner_names


async def _check_url(url: str, field: str = "url") -> str:
    url = (url or "").strip()
    if not url:
        raise ApiError(422, "link_invalid", field, "url_required")
    if len(url) > MAX_URL_LEN:
        raise ApiError(422, "link_invalid", field, "url_too_long")
    try:
        await links.assert_public_url(url)
    except links.UnsafeUrl:
        raise ApiError(422, "link_invalid", field,
                       "must_be_public_http_or_https_url")
    return url


# ================================================================ M1 Provider

def link_for_homework(user_id: int, account_id: int, homework_id: int
                      ) -> dict | None:
    """Найновіше АКТИВНЕ посилання ДЗ користувача (з історією) або None."""
    ensure_schema()
    db = links.new_session()
    try:
        row = (db.query(links.M1Link)
               .filter(links.M1Link.user_id == user_id,
                       links.M1Link.account_id == account_id,
                       links.M1Link.homework_id == homework_id,
                       links.M1Link.active.is_(True))
               .order_by(links.M1Link.created_at.desc()).first())
        return edit_view(db, row) if row is not None else None
    finally:
        db.close()


def get_edit_view(user_id: int, slug: str) -> dict:
    ensure_schema()
    db = links.new_session()
    try:
        row = _load_owned(db, slug, user_id, need_active=False)
        return edit_view(db, row)
    finally:
        db.close()


def check_owned_active(user_id: int, slug: str) -> links.M1Link:
    """Перевірка власності/активності ДО важкої роботи (аплоаду у fs)."""
    db = links.new_session()
    try:
        return _load_owned(db, slug, user_id)
    finally:
        db.close()


async def replace_link_files(user_id: int, slug: str,
                             files: list[tuple[str, bytes, str]], *,
                             account, gallery: bool | None = None,
                             rename: bool = True) -> dict:
    """Замінити вміст посилання файлом(ами). gallery=None — лишити як було
    (якщо раніше галерея була ввімкнена і новий вміст її підтримує)."""
    ensure_schema()
    validate_files(files)
    row0 = check_owned_active(user_id, slug)
    base = _base_name(account, row0.homework_id)
    name, data, ctype, parts = pack_files(files, base=base, rename=rename)
    orig_name = name
    manifest = links.build_media_manifest([(name, data, ctype)])
    want_gallery = bool(row0.media_json) if gallery is None else bool(gallery)
    async with _lock_for(slug):
        fs_link = await links.upload_fs_file(account, name, data, ctype)
        db = links.new_session()
        try:
            row = _load_owned(db, slug, user_id)
            _seed_original(db, row)
            row.kind = "file"
            row.target_url = fs_link
            row.media_json = (json.dumps(manifest) if (want_gallery and manifest)
                              else "")
            _record(db, row, source="file", label=orig_name, size=len(data),
                    manifest=manifest)
            db.commit()
            _purge_media_cache(slug)
            try:
                from app.services import m1_files_bridge
                m1_files_bridge.add_from_link(
                    row, name=orig_name, orig_name=orig_name, size=len(data),
                    content_type=ctype or "", parts=parts,
                    account_id=getattr(account, "id", None))
            except Exception:
                _log.warning("M1 Files: не вдалося додати новий файл %s", slug,
                             exc_info=True)
            out = edit_view(db, row)
            out["gallery_unsupported"] = bool(want_gallery and not manifest)
            return out
        finally:
            db.close()


async def replace_link_url(user_id: int, slug: str, url: str) -> dict:
    """Замінити вміст посилання зовнішнім URL (редирект)."""
    ensure_schema()
    url = await _check_url(url)
    check_owned_active(user_id, slug)
    async with _lock_for(slug):
        db = links.new_session()
        try:
            row = _load_owned(db, slug, user_id)
            _seed_original(db, row)
            row.kind = "url"
            row.target_url = url
            row.media_json = ""
            _record(db, row, source="url", label=url)
            db.commit()
            _purge_media_cache(slug)
            return edit_view(db, row)
        finally:
            db.close()


async def set_gallery(user_id: int, slug: str, enabled: bool) -> dict:
    """Перемикач «відкривати в браузері (галерея)» для файлового посилання.
    Не створює нової версії — оновлює поточну."""
    ensure_schema()
    async with _lock_for(slug):
        db = links.new_session()
        try:
            row = _load_owned(db, slug, user_id)
            if not enabled:
                row.media_json = ""
            else:
                if row.kind != "file":
                    raise ApiError(422, "link_gallery_unsupported", "enabled",
                                   "gallery_only_for_files")
                _seed_original(db, row)
                cur = _versions(db, slug)[0]
                manifest = None
                for src in (cur.manifest_json, cur.media_json, row.media_json):
                    try:
                        manifest = json.loads(src) if src else None
                    except ValueError:
                        manifest = None
                    if manifest:
                        break
                if not manifest:
                    name = cur.label or _name_from_url(row.target_url)
                    if not links.is_supported_name(name):
                        raise ApiError(422, "link_gallery_unsupported", "enabled",
                                       "unsupported_file_type")
                    try:
                        data, ctype = await links.fetch_bytes(row.target_url)
                    except Exception:
                        raise ApiError(502, "mystat_unavailable", "__all__",
                                       "file_fetch_failed")
                    manifest = links.build_media_manifest([(name, data, ctype)])
                    if not manifest:
                        raise ApiError(422, "link_gallery_unsupported", "enabled",
                                       "unsupported_file_type")
                    cur.manifest_json = json.dumps(manifest, ensure_ascii=False)
                row.media_json = json.dumps(manifest)
            vs = _versions(db, slug)
            if vs:
                vs[0].media_json = row.media_json or ""
            db.commit()
            _purge_media_cache(slug)
            return edit_view(db, row)
        finally:
            db.close()


async def restore_version(user_id: int, slug: str, version: int) -> dict:
    """Повернути попередню версію: її вміст стає поточним (новою версією)."""
    ensure_schema()
    async with _lock_for(slug):
        db = links.new_session()
        try:
            row = _load_owned(db, slug, user_id)
            v = (db.query(LinkVersion)
                 .filter(LinkVersion.slug == slug,
                         LinkVersion.version == int(version)).first())
            if v is None:
                raise ApiError(404, "link_version_not_found", "version",
                               "version_not_found")
            vs = _versions(db, slug)
            if vs and vs[0].version == v.version:
                return edit_view(db, row)  # уже поточна — нічого не робимо
            row.kind = v.kind or "url"
            row.target_url = v.target_url or ""
            row.media_json = v.media_json or ""
            manifest = None
            try:
                manifest = json.loads(v.manifest_json) if v.manifest_json else None
            except ValueError:
                manifest = None
            _record(db, row, source="restore", label=v.label, size=v.size or 0,
                    manifest=manifest, restored_from=v.version)
            db.commit()
            _purge_media_cache(slug)
            if row.kind == "file":
                try:
                    from app.services import m1_files_bridge
                    m1_files_bridge.add_from_link(
                        row, name=v.label, orig_name=v.label, size=v.size or 0)
                except Exception:
                    pass
            return edit_view(db, row)
        finally:
            db.close()


def history(user_id: int, slug: str) -> dict:
    ensure_schema()
    db = links.new_session()
    try:
        row = _load_owned(db, slug, user_id, need_active=False)
        vs = _versions(db, slug)
        if not vs:
            # ще не редагувалось — показуємо початковий стан «віртуальною» v1
            return {"slug": slug, "items": [{
                "version": 1, "kind": row.kind, "target_url": row.target_url,
                "label": _label_for(row), "size": 0,
                "gallery": bool(row.media_json),
                "gallery_possible": bool(row.media_json), "source": "submit",
                "restored_from": None, "created_at": _iso(row.created_at),
                "current": True}]}
        return {"slug": slug,
                "items": [version_view(v, i == 0) for i, v in enumerate(vs)]}
    finally:
        db.close()


# ================================================================ itstep: заміна

def _would_zip(files: list[tuple[str, bytes, str]], zip_mode: str) -> bool:
    """Чи запакує app_data.submit_homework ці файли в .zip. Дзеркалить його
    правило: архів завжди, крім одного png/jpg без zip_mode="always"
    (zip_mode="off" submit_homework не враховує)."""
    if not files:
        return False
    if zip_mode == "always" or len(files) > 1:
        return True
    ext = (files[0][0] or "").rsplit(".", 1)[-1].lower()
    return ext not in _IMAGE_EXT


async def replace_submission(db, account, homework_id: int, *, comment: str,
                             files: list[tuple[str, bytes, str]], link: str = "",
                             provider: str = "itstep", open_in_browser: bool = False,
                             zip_mode: str = "auto", zip_name: str = "",
                             compress_level: int = 6, rename: bool = True) -> dict:
    """«Замінити роботу» (status 2): видалити поточну здачу і здати нову
    однією дією. Валідація вмісту — ДО видалення."""
    from app.services import app_data

    comment = comment or ""
    link = (link or "").strip()
    # 1) вміст — без жодних запитів у MyStat
    if not files and not comment.strip() and not link:
        raise ApiError(422, "hw_file_required", "files",
                       "at_least_one_file_or_comment")
    if files:
        validate_files(files)
    if link and not link.lower().startswith(("http://", "https://")):
        raise ApiError(422, "hw_link_invalid", "link", "must_be_http_or_https_url")
    if len(link) > MAX_URL_LEN:
        raise ApiError(422, "hw_link_invalid", "link", "url_too_long")
    if provider not in ("itstep", "m1"):
        raise ApiError(422, "hw_provider_invalid", "provider", "must_be_itstep_or_m1")
    if zip_mode not in ("auto", "always", "off"):
        raise ApiError(422, "hw_zip_mode_invalid", "zip_mode", "must_be_auto_always_off")
    if zip_mode == "off" and len(files) > 1:
        raise ApiError(422, "hw_zip_required", "files", "several_files_need_zip")
    if _would_zip(files, zip_mode):
        # пробне пакування (справжній zip і для одного файлу): архів >25 МБ
        # мусить впасти ДО видалення здачі
        pack_files(files, base="probe", rename=False,
                   compress_level=compress_level, force_zip=True)

    # 2) стан ДЗ
    card = await app_data.homework_card(db, account, homework_id)
    st = card.get("status")
    if app_data._is_academic_holiday(card):
        raise ApiError(409, "hw_academic_holiday", "__all__", "academic_holiday")
    if st == 1:
        raise ApiError(409, "hw_replace_checked", "__all__",
                       "already_checked_use_retake")
    if st != 2 or not (card.get("homework_stud") or {}).get("id"):
        raise ApiError(409, "hw_replace_not_submitted", "__all__",
                       "not_under_review_use_submit")
    if app_data._autotest_kind(card) == "essay" and (files or link):
        raise ApiError(422, "hw_essay_text_only", "files", "essay_accepts_text_only")

    # 3) видалення поточної здачі
    deleted = await app_data.delete_submission(db, account, homework_id)

    # 4) нова здача; MyStat може ще кілька секунд віддавати status 2
    last_exc: ApiError | None = None
    for attempt in range(len(RESUBMIT_RETRY_DELAYS) + 1):
        try:
            out = await app_data.submit_homework(
                db, account, homework_id, comment, files, zip_mode=zip_mode,
                zip_name=zip_name, compress_level=compress_level, rename=rename,
                link=link, provider=provider, open_in_browser=open_in_browser)
            out["replaced"] = True
            out["previous_submission_id"] = deleted.get("submission_id")
            return out
        except ApiError as exc:
            last_exc = exc
            if exc.code == "hw_under_review" and attempt < len(RESUBMIT_RETRY_DELAYS):
                await asyncio.sleep(RESUBMIT_RETRY_DELAYS[attempt])
                continue
            break
        except Exception as exc:  # noqa: BLE001 — будь-який збій після delete
            _log.warning("replace: submit після delete впав (hw %s)", homework_id,
                         exc_info=True)
            last_exc = ApiError(502, "mystat_unavailable", "__all__", str(exc)[:200])
            break
    reason = last_exc.code if last_exc else "unknown"
    # 401/422 тут — не «сесія M1 ID», а відмова MyStat: віддаємо 409/502,
    # щоб фронт не плутав це з виходом із сесії
    raise ApiError(502 if (last_exc is None or last_exc.status_code >= 500)
                   else 409,
                   "hw_replace_resubmit_required", "__all__",
                   f"removed_from_review_resubmit_needed:{reason}")

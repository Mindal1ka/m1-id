"""Міст «M1 Provider → M1 Файли».

Файли, здані через M1 Provider (короткі посилання `/api/v1/files/<slug>`,
`kind == "file"`), лежать у fs itstep. Щоб користувач бачив їх у вкладці
«Нотатки» → «Файли», міст створює запис `NoteFile` з ПРЯМИМ fs-посиланням
(не з нашим коротким).

Що тут є:
  • `add_note_file(...)` — ідемпотентна вставка за парою (user_id, url);
  • `add_from_link(row, ...)` — те саме, але з рядка `M1Link`;
  • `startup_migrate()` — одноразове перенесення всіх наявних M1-посилань
    із файлами (маркер `m1links_to_files_v1` у `notes_meta`) + фонове
    best-effort доповнення метаданих (ім'я/розмір/тип) з fs itstep.

Усі виклики fail-soft: будь-яка помилка лише логуються (warning) і НІКОЛИ
не ламає здачу ДЗ чи старт бекенду.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import string
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy import func

from app.db.notes_db import NoteFile, NoteMeta, new_notes_session

_log = logging.getLogger("m1id.m1_files_bridge")

MIGRATION_KEY = "m1links_to_files_v1"
# фонове доповнення метаданих: не більше стількох fs-запитів за старт
ENRICH_MAX = 300
ENRICH_CONCURRENCY = 3
ENRICH_TIMEOUT = 15.0

_ALPHABET = string.ascii_letters + string.digits
_bg_tasks: set[asyncio.Task] = set()


def _max_user_files() -> int:
    try:
        from app.routers.notefiles import MAX_USER_FILES
        return int(MAX_USER_FILES)
    except Exception:
        return 500


def _new_token(db) -> str:
    for _ in range(10):
        t = "".join(secrets.choice(_ALPHABET) for _ in range(16))
        if db.query(NoteFile.id).filter(NoteFile.token == t).first() is None:
            return t
    raise RuntimeError("token_generation_failed")


def is_fs_url(url: str) -> bool:
    """Пряме посилання fs itstep (http(s), хост *.itstep.org)."""
    try:
        pu = urlparse((url or "").strip())
        host = (pu.hostname or "").lower()
        return pu.scheme in ("http", "https") and (
            host == "itstep.org" or host.endswith(".itstep.org"))
    except Exception:
        return False


def _human_title(subject: str, title: str) -> str:
    subject, title = (subject or "").strip(), (title or "").strip()
    if subject and title:
        return f"{subject} — {title}"
    return subject or title or "Домашнє завдання"


def describe_prefix() -> str:
    return "Здача ДЗ через M1 Provider: "


def describe(subject: str, title: str, short_url: str = "") -> str:
    """Опис запису: «Здача ДЗ через M1 Provider: <предмет> — <тема>»."""
    d = describe_prefix() + _human_title(subject, title)
    if short_url:
        d += f"\nПосилання: {short_url}"
    return d[:2000]


def parts_from_manifest(media_json: str | None) -> tuple[str, list[str]]:
    """З маніфесту галереї M1Link → (ім'я архіву або файлу, імена в zip)."""
    try:
        media = json.loads(media_json or "") if media_json else []
    except ValueError:
        media = []
    if not isinstance(media, list):
        return "", []
    zip_name = ""
    parts: list[str] = []
    single = ""
    for m in media:
        if not isinstance(m, dict):
            continue
        if m.get("zip"):
            zip_name = zip_name or str(m["zip"])
            parts.append(str(m.get("name") or ""))
        elif not single:
            single = str(m.get("name") or "")
    parts = [p for p in parts if p]
    return (zip_name or single), parts


def _insert(db, *, user_id: int, url: str, name: str, description: str,
            orig_name: str, size: int, content_type: str, kind: str,
            parts: list[str] | None, account_id: int,
            created_at: datetime | None = None) -> tuple[NoteFile | None, bool]:
    """Без commit. → (рядок, створено_зараз). None — ліміт файлів вичерпано.
    created_at — справжня дата (напр. здачі ДЗ при міграції); None → зараз."""
    existing = (db.query(NoteFile)
                .filter(NoteFile.user_id == user_id, NoteFile.url == url)
                .first())
    if existing is not None:
        return existing, False
    cnt = db.query(func.count(NoteFile.id)).filter(
        NoteFile.user_id == user_id).scalar() or 0
    if cnt >= _max_user_files():
        _log.info("M1 Files: ліміт %s файлів у user %s — пропускаю %s",
                  _max_user_files(), user_id, url)
        return None, False
    parts = [p for p in (parts or []) if p]
    if kind not in ("file", "zip"):
        kind = "file"
    if kind == "zip" and len(parts) < 2 and not (orig_name or "").lower().endswith(".zip"):
        kind = "file"
    row = NoteFile(
        user_id=int(user_id), token=_new_token(db),
        name=(name or orig_name or "Файл")[:200],
        description=(description or "")[:2000], orig_name=(orig_name or "")[:255],
        size=max(0, int(size or 0)), content_type=(content_type or "")[:120],
        kind=kind, parts_json=json.dumps(parts, ensure_ascii=False),
        url=url[:600], account_id=int(account_id or 0))
    if created_at is not None:
        # NoteFile — DateTime(timezone=True); naive значення вважаємо UTC
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        row.created_at = created_at
    db.add(row)
    db.flush()
    return row, True


def add_note_file(*, user_id: int, url: str, name: str = "",
                  description: str = "", orig_name: str = "", size: int = 0,
                  content_type: str = "", kind: str = "file",
                  parts: list[str] | None = None,
                  account_id: int = 0) -> NoteFile | None:
    """Ідемпотентно додає файл у M1 Файли користувача: якщо (user_id, url)
    вже є — повертає наявний запис. Fail-soft: помилка → warning і None."""
    url = (url or "").strip()
    if not user_id or not url:
        return None
    db = None
    try:
        db = new_notes_session()
        row, _created = _insert(
            db, user_id=user_id, url=url, name=name, description=description,
            orig_name=orig_name, size=size, content_type=content_type,
            kind=kind, parts=parts, account_id=account_id)
        db.commit()
        return row
    except Exception:
        _log.warning("M1 Files: не вдалося додати %s для user %s", url, user_id,
                     exc_info=True)
        try:
            if db is not None:
                db.rollback()
        except Exception:
            pass
        return None
    finally:
        try:
            if db is not None:
                db.close()
        except Exception:
            pass


def add_from_link(link_row, *, name: str = "", orig_name: str = "",
                  size: int = 0, content_type: str = "",
                  parts: list[str] | None = None,
                  account_id: int | None = None) -> NoteFile | None:
    """Додає файл M1-посилання (`kind == "file"`, fs-ціль) у M1 Файли.
    name/orig_name/size/content_type/parts — що відомо викликачу (імена
    реально залитих файлів); решта — з маніфесту й метаданих ДЗ.
    account_id — акаунт, який реально залив fs-файл (None → акаунт посилання)."""
    try:
        if link_row is None or getattr(link_row, "kind", "") != "file":
            return None
        url = (getattr(link_row, "target_url", "") or "").strip()
        if not is_fs_url(url):
            return None
        m_name, m_parts = parts_from_manifest(getattr(link_row, "media_json", ""))
        # parts=None → беремо з маніфесту; [] → явно «без частин»
        parts = [p for p in (m_parts if parts is None else parts) if p]
        orig = orig_name or m_name
        kind = "zip" if (orig.lower().endswith(".zip") or len(parts) > 1) else "file"
        short = ""
        try:
            from app.services import links as m1links
            short = m1links.public_url(link_row)
        except Exception:
            pass
        human = _human_title(getattr(link_row, "hw_subject", ""),
                             getattr(link_row, "hw_title", ""))
        return add_note_file(
            user_id=int(getattr(link_row, "user_id", 0) or 0), url=url,
            name=name or orig or human,
            description=describe(getattr(link_row, "hw_subject", ""),
                                 getattr(link_row, "hw_title", ""), short),
            orig_name=orig, size=size,
            content_type=content_type or ("application/zip" if kind == "zip" else ""),
            kind=kind, parts=parts,
            account_id=int(account_id if account_id is not None
                           else (getattr(link_row, "account_id", 0) or 0)))
    except Exception:
        _log.warning("M1 Files: add_from_link впав", exc_info=True)
        return None


# ------------------------------------------------------------------ міграція

def _marker_set(db) -> bool:
    return db.get(NoteMeta, MIGRATION_KEY) is not None


def migrate_links_sync() -> list[int]:
    """Синхронна частина міграції (лише локальні БД, без мережі).
    → id створених NoteFile (для фонового доповнення з fs). Повторний
    виклик після маркера — no-op (повертає [])."""
    from app.services import links as m1links

    try:
        db = new_notes_session()
    except Exception:
        _log.warning("M1 Files: notes.db недоступна — міграцію пропущено",
                     exc_info=True)
        return []
    try:
        if _marker_set(db):
            return []
        ldb = m1links.new_session()
        try:
            rows = (ldb.query(m1links.M1Link)
                    .filter(m1links.M1Link.kind == "file")
                    # лише активні: як і live-шлях (лише після успішної
                    # здачі) — відхилені MyStat/вилучені посилання не переносимо
                    .filter(m1links.M1Link.active.is_(True))
                    .order_by(m1links.M1Link.created_at.asc())
                    .all())
        finally:
            ldb.close()

        created: list[int] = []
        seen: set[tuple[int, str]] = set()
        for r in rows:
            url = (r.target_url or "").strip()
            uid = int(r.user_id or 0)
            if not uid or not is_fs_url(url) or (uid, url) in seen:
                continue
            seen.add((uid, url))
            m_name, m_parts = parts_from_manifest(r.media_json)
            kind = "zip" if (m_name.lower().endswith(".zip") or len(m_parts) > 1) else "file"
            row, is_new = _insert(
                db, user_id=uid, url=url,
                name=m_name or _human_title(r.hw_subject, r.hw_title),
                description=describe(r.hw_subject, r.hw_title, m1links.public_url(r)),
                orig_name=m_name, size=0,
                content_type="application/zip" if kind == "zip" else "",
                kind=kind, parts=m_parts, account_id=int(r.account_id or 0),
                created_at=r.created_at)
            if row is not None and is_new:
                created.append(row.id)
        # маркер — у ТІЙ САМІЙ транзакції: або все, або нічого
        db.add(NoteMeta(key=MIGRATION_KEY, value=str(len(created))))
        db.commit()
        if created:
            _log.info("M1 Files: перенесено %s файлів із M1 Provider", len(created))
            print(f"[M1 ID] M1 Provider → M1 Файли: перенесено {len(created)} файлів")
        return created
    except Exception as exc:
        # інший воркер міг встигнути першим (IntegrityError на маркері /
        # SQLITE_BUSY) — відкочуємось; дублікатів немає, бо все в одній транзакції
        try:
            db.rollback()
        except Exception:
            pass
        try:
            if _marker_set(db):
                return []
        except Exception:
            pass
        _log.warning("M1 Files: міграція M1 Provider не вдалася (%s) — "
                     "повторю при наступному старті", exc, exc_info=True)
        return []
    finally:
        db.close()


async def enrich_rows(ids: list[int]) -> int:
    """Best-effort: для записів без розміру/імені тягне метадані з fs itstep
    (`links.fs_file_info`). Обмежена конкурентність і загальний ліміт.
    → кількість оновлених записів."""
    from app.db.base import SessionLocal
    from app.db.models import MystatAccount
    from app.services import links as m1links

    ids = list(ids)[:ENRICH_MAX]
    if not ids:
        return 0
    sem = asyncio.Semaphore(ENRICH_CONCURRENCY)
    updated = 0

    async def _one(fid: int) -> None:
        nonlocal updated
        async with sem:
            try:
                ndb = new_notes_session()
                try:
                    f = ndb.get(NoteFile, fid)
                    if f is None or not f.account_id or f.size:
                        return
                    url, acc_id, uid = f.url, f.account_id, f.user_id
                finally:
                    ndb.close()
                mdb = SessionLocal()
                try:
                    # лише акаунт ВЛАСНИКА файлу (id у SQLite можуть
                    # перевикористовуватись після відв'язки акаунта)
                    acc = (mdb.query(MystatAccount)
                           .filter(MystatAccount.id == acc_id,
                                   MystatAccount.user_id == uid)
                           .first())
                    if acc is None:
                        return
                    info = await asyncio.wait_for(
                        m1links.fs_file_info(acc, url), ENRICH_TIMEOUT)
                finally:
                    mdb.close()
                if not isinstance(info, dict):
                    return
                cname = str(info.get("client_name") or info.get("name") or "")
                ctype = str(info.get("type") or info.get("mime") or "")
                try:
                    size = int(info.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                ndb = new_notes_session()
                try:
                    f = ndb.get(NoteFile, fid)
                    if f is None:
                        return
                    if cname and not f.orig_name:
                        # ім'я-заглушку «предмет — тема» замінюємо реальним
                        first = (f.description or "").split("\n", 1)[0]
                        if first == describe_prefix() + f.name:
                            f.name = cname[:200]
                        f.orig_name = cname[:255]
                    if ctype and not f.content_type:
                        f.content_type = ctype[:120]
                    if size and not f.size:
                        f.size = size
                    if cname.lower().endswith(".zip") and f.kind != "zip":
                        f.kind = "zip"
                    ndb.commit()
                    updated += 1
                finally:
                    ndb.close()
            except Exception:
                _log.debug("M1 Files: enrich %s не вдався", fid, exc_info=True)

    await asyncio.gather(*(_one(i) for i in ids))
    return updated


async def startup_migrate() -> None:
    """Викликати з lifespan після `init_notes_db()` і `init_links_db()`.
    Синхронна частина швидка (лише SQLite); мережеве доповнення з fs
    запускається фоновою задачею — функція повертається одразу.
    Ніколи не кидає винятків."""
    try:
        created = await asyncio.to_thread(migrate_links_sync)
    except Exception:
        _log.warning("M1 Files: startup_migrate впав", exc_info=True)
        return
    if not created:
        return
    try:
        task = asyncio.create_task(_enrich_bg(created))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    except Exception:
        _log.warning("M1 Files: не вдалося запустити фонове доповнення",
                     exc_info=True)


async def _enrich_bg(ids: list[int]) -> None:
    try:
        n = await enrich_rows(ids)
        _log.info("M1 Files: метадані з fs доповнено для %s/%s", n, len(ids))
    except Exception:
        _log.warning("M1 Files: фонове доповнення впало", exc_info=True)

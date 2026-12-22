"""Публічні сторінки M1 Provider для вчителів (серверний HTML, не SvelteKit).

Вчитель відкриває коротке посилання https://<domain>/api/v1/files/<slug>
з MyStat і бачить одну з цих сторінок. Тут лише РЕНДЕРИНГ: логіка
відкриття (статистика, сповіщення, редіректи) живе в app.services.links.

Контракт модуля (стабільний API для інших частин бекенду)
--------------------------------------------------------

page(title, body_html, *, status=200, ctx=None, script=None, wide=False,
     img_src="'self' data:", media_src=None, extra_css="") -> HTMLResponse
    Спільний layout: <meta viewport>, світла/темна тема через
    prefers-color-scheme, системний шрифт, wordmark M1 ID, картка
    контексту ДЗ (якщо передано ctx), футер. `title` екранується тут;
    `body_html` — ВЖЕ безпечний HTML (відповідальність того, хто викликає).
    `script` — інлайн JS (вбудовується з CSP nonce). Без `script` сторінка
    не виконує жодного JS (script-src не дозволено).

error_page(title, msg, *, icon="error", status=502, ctx=None) -> HTMLResponse
    Помилка / вилучене / не знайдене посилання. title і msg екрануються.
    icon: "error" | "lock" | "search" | "warning" | "link" (або emoji з
    links.py — мапиться на ці ж іконки).

interstitial_page(target_url, *, ctx=None) -> HTMLResponse
    «Ви переходите на зовнішній сайт»: хост, повна адреса, кнопка «Перейти».
    target_url має бути ВЖЕ перевірений (http/https) викликачем.

gallery_page(*, slug, items, ctx=None) -> HTMLResponse
    Сітка зображень/відео + перегляд на весь екран (зум, поворот, свайп),
    кнопки «Скачати» для кожного елемента й для оригіналу.
    items: [{"name": str, "ext": "png|jpg|jpeg|webp|mp4|webm", "zip"?: str}]
    (рівно маніфест M1Link.media_json; індекс у списку = /media/{i}).

file_page(*, name, size=None, open_url, download_url=None, ctx=None)
    Картка одного файла (іконка типу, ім'я, розмір, «Відкрити»/«Завантажити»).
    Поки не підключена до маршрутів — заготовка без зміни семантики роутів.

note_page(*, link_ctx, title, body_html, files, updated_at) -> HTMLResponse
    Здана як ДЗ нотатка. body_html — ВЖЕ санітизований HTML (наприклад,
    з markdown_to_safe_html). files: [{"name": str, "size": int|None,
    "url": str, "mime"?: str}] — url лише http(s) або відносний "/…",
    інакше файл показується без посилання. updated_at — ISO-рядок або
    None («Оновлено dd.mm.yyyy о HH:MM»). На сторінці дозволені зовнішні
    https/http-зображення (img-src), скриптів немає.

markdown_to_safe_html(md, *, resolve_file=None) -> str
    Серверний Markdown → безпечний HTML (сирий HTML НІКОЛИ не пропускається:
    спершу екранується весь текст). Підтримка: заголовки #–######,
    **жирний**/__жирний__, *курсив*, ~~закреслений~~, `код`, блоки ```код```,
    списки (-, *, +, 1.), чекбокси (- [ ] / - [x]), цитати (>), лінії (---),
    таблиці (GFM), посилання [текст](url) і голі https://… (лише http/https,
    target=_blank rel="noopener noreferrer nofollow"), зображення
    ![alt](url) (лише http/https), екранування \\*, а також `file:<token>`
    (16 символів, як у клієнтському md.ts) → чип файла через
    resolve_file(token) -> {"name", "size", "url"} | None.

Ключі link_ctx / ctx (усі необов'язкові, усі рядки екрануються):
    subject  — назва предмета («Математика»)
    title    — назва ДЗ
    due      — дедлайн: "YYYY-MM-DD…", ISO datetime або "dd.mm.yyyy"
               (показується як dd.mm.yyyy; нерозпізнане — як є)
    kind     — "url" | "file" | "gallery" | "note" (тип зданої роботи → бейдж)
    teacher  — ім'я викладача (необов'язково)
    student  — ім'я студента, якщо власник дозволив показ (необов'язково)

Заголовки безпеки (кожна відповідь): CSP з `default-src 'none'`, style
лише через nonce (`style-src 'nonce-…'`, без 'unsafe-inline'), script лише
через nonce і лише коли є `script`, `base-uri 'none'`, `form-action 'none'`,
`frame-ancestors 'none'`; X-Content-Type-Options: nosniff;
Referrer-Policy: no-referrer; X-Frame-Options: DENY;
X-Robots-Tag: noindex, nofollow; Cache-Control: no-store.
"""
from __future__ import annotations

import html as _html
import re
import secrets
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit

from fastapi.responses import HTMLResponse

__all__ = [
    "page", "error_page", "interstitial_page", "gallery_page", "file_page",
    "note_page", "markdown_to_safe_html", "fmt_date", "fmt_size",
]


def esc(value) -> str:
    """Екранування будь-якого динамічного значення для HTML (і атрибутів)."""
    return _html.escape("" if value is None else str(value), quote=True)


# ------------------------------------------------------------------ формати

_DATE_ISO = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})")
_DATE_UA = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")


def fmt_date(value) -> str:
    """Дата → dd.mm.yyyy. Приймає YYYY-MM-DD…, ISO, dd.mm.yyyy, datetime."""
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    s = str(value)
    m = _DATE_ISO.match(s)
    if m:
        return f"{m.group(3)}.{m.group(2)}.{m.group(1)}"
    m = _DATE_UA.match(s)
    if m:
        return f"{int(m.group(1)):02d}.{int(m.group(2)):02d}.{m.group(3)}"
    return s.strip()[:32]


def fmt_datetime(value) -> str:
    """ISO datetime → «dd.mm.yyyy о HH:MM» (або лише дата)."""
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y о %H:%M")
    s = str(value).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if len(s) <= 10:
            return dt.strftime("%d.%m.%Y")
        return dt.strftime("%d.%m.%Y о %H:%M")
    except ValueError:
        return fmt_date(s)


def fmt_size(size) -> str:
    """Байти → «12,3 КБ» (українські одиниці)."""
    try:
        n = int(size)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    if n < 1024:
        return f"{n} Б"
    for unit in ("КБ", "МБ", "ГБ"):
        n /= 1024
        if n < 1024 or unit == "ГБ":
            txt = f"{n:.1f}" if n < 10 else f"{n:.0f}"
            return f"{txt.replace('.', ',')} {unit}"
    return ""


def safe_href(url, *, allow_relative: bool = False) -> str | None:
    """Повертає URL, якщо це http(s) (або відносний "/…" за дозволом).

    Значення спершу декодується з HTML-entities і очищується від керуючих
    символів/пробілів — так «java&#x09;script:» та подібні обходи не пройдуть.
    Результат треба ще екранувати при вставці в атрибут (esc)."""
    if not url:
        return None
    raw = _html.unescape(str(url)).strip()
    probe = re.sub(r"[\x00-\x20\x7f]", "", raw)
    if allow_relative and probe.startswith("/") and not probe.startswith("//") \
            and "\\" not in probe:
        return raw
    try:
        parts = urlsplit(probe)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    # будь-які керуючі символи (зокрема маркери «схованки» \x01) — відмова
    if re.search(r"[\x00-\x1f\x7f]", raw):
        return None
    return raw


# ------------------------------------------------------------------ іконки

def _svg(path: str, size: int = 24, cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return (f'<svg{c} width="{size}" height="{size}" viewBox="0 0 24 24" '
            f'fill="none" stroke="currentColor" stroke-width="1.8" '
            f'stroke-linecap="round" stroke-linejoin="round" '
            f'aria-hidden="true">{path}</svg>')


_ICONS = {
    "error": '<circle cx="12" cy="12" r="9"/><path d="M9.5 9.5l5 5M14.5 9.5l-5 5"/>',
    "lock": '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>',
    "warning": '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17.2v.1"/>',
    "link": '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/>'
            '<path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
    "external": '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    "download": '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
    "file": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
    "image": '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><circle cx="9" cy="10" r="1.6"/><path d="M20 16l-5-5-8 8"/>',
    "video": '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M10 9.5v5l4.5-2.5z"/>',
    "archive": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M12 3v2M12 7v2M12 11v2"/><rect x="10.5" y="14" width="3" height="4" rx="1"/>',
    "doc": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h6"/>',
    "note": '<path d="M5 4h14v16H5z"/><path d="M9 8h6M9 12h6M9 16h3"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "calendar": '<rect x="4" y="5" width="16" height="15" rx="2"/><path d="M4 10h16M9 3v4M15 3v4"/>',
    "shield": '<path d="M12 3l8 3v6c0 4.5-3.4 8.2-8 9-4.6-.8-8-4.5-8-9V6z"/><path d="M8.5 12l2.5 2.5 4.5-5"/>',
    "close": '<path d="M6 6l12 12M18 6L6 18"/>',
    "prev": '<path d="M15 5l-7 7 7 7"/>',
    "next": '<path d="M9 5l7 7-7 7"/>',
    "zin": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2M8 11h6M11 8v6"/>',
    "zout": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2M8 11h6"/>',
    "rotate": '<path d="M20 11a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/>',
    "reset": '<path d="M4 9V4h5M20 15v5h-5M4 4l6 6M20 20l-6-6"/>',
    "play": '<path d="M8 5.5v13l11-6.5z" fill="currentColor"/>',
}

# emoji, які історично передає links.py → іконка
_EMOJI_ICON = {"🔒": "lock", "⚠️": "warning", "⚠": "warning", "🔍": "search",
               "😕": "error", "🔗": "link"}


def icon(name: str, size: int = 24, cls: str = "") -> str:
    return _svg(_ICONS.get(name, _ICONS["file"]), size, cls)


_WORDMARK = (
    '<svg class="logo" width="28" height="28" viewBox="0 0 512 512" '
    'aria-hidden="true"><rect width="512" height="512" rx="112" '
    'fill="#0b0e14"/><circle cx="256" cy="256" r="150" fill="none" '
    'stroke="#6c7cff" stroke-width="36"/><circle cx="256" cy="256" r="56" '
    'fill="#22d3ee"/></svg>')


_EXT_KIND = {
    "png": "image", "jpg": "image", "jpeg": "image", "webp": "image",
    "gif": "image", "svg": "image", "heic": "image", "bmp": "image",
    "mp4": "video", "webm": "video", "mov": "video", "mkv": "video",
    "zip": "archive", "rar": "archive", "7z": "archive", "tar": "archive",
    "gz": "archive",
    "pdf": "doc", "doc": "doc", "docx": "doc", "txt": "doc", "md": "doc",
    "odt": "doc", "rtf": "doc", "ppt": "doc", "pptx": "doc", "xls": "doc",
    "xlsx": "doc", "csv": "doc",
}


def kind_of(name: str) -> str:
    ext = (name or "").rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    return _EXT_KIND.get(ext, "file")


def ext_label(name: str) -> str:
    if "." not in (name or ""):
        return "ФАЙЛ"
    return (name.rsplit(".", 1)[-1][:5] or "ФАЙЛ").upper()


# ------------------------------------------------------------------- стилі

_BASE_CSS = """
:root{color-scheme:light dark;
--bg:#f5f6fa;--bg2:#eceef5;--panel:#ffffff;--panel2:#f7f8fc;
--border:rgba(16,24,40,.09);--border2:rgba(16,24,40,.16);
--text:#121826;--dim:#5b6478;--faint:#6b7386;
--accent:#4f5df0;--accent2:#22b8d6;--accent-soft:rgba(79,93,240,.10);
--on-accent:#fff;--ok:#0f7a4f;--ok-soft:rgba(15,122,79,.10);
--warn:#c27a06;--warn-soft:rgba(234,160,20,.12);
--bad:#d64545;--bad-soft:rgba(214,69,69,.10);
--code-bg:#f1f3f9;--shadow:0 1px 2px rgba(16,24,40,.05),0 8px 28px rgba(16,24,40,.07);
--r:18px;--r2:12px;
--font:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,"Noto Sans",sans-serif;
--mono:ui-monospace,SFMono-Regular,"Cascadia Mono","Segoe UI Mono",Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{
--bg:#0b0e14;--bg2:#10141c;--panel:#141922;--panel2:#1a202b;
--border:rgba(255,255,255,.07);--border2:rgba(255,255,255,.14);
--text:#e8eaf0;--dim:#9aa1b2;--faint:#6d7486;
--accent:#7b89ff;--accent2:#22d3ee;--accent-soft:rgba(123,137,255,.14);
--on-accent:#0b0e14;--ok:#3ccf8e;--ok-soft:rgba(60,207,142,.12);
--warn:#f2b441;--warn-soft:rgba(242,180,65,.12);
--bad:#ff6b6b;--bad-soft:rgba(255,107,107,.12);
--code-bg:#0f131a;--shadow:0 1px 2px rgba(0,0,0,.3),0 10px 30px rgba(0,0,0,.25)}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;min-height:100dvh;display:flex;flex-direction:column;
background:var(--bg);color:var(--text);font:15px/1.55 var(--font);
-webkit-font-smoothing:antialiased;-webkit-tap-highlight-color:transparent}
body::before{content:"";position:fixed;inset:0 0 auto 0;height:320px;z-index:-1;
pointer-events:none;background:radial-gradient(60% 100% at 20% 0,var(--accent-soft),transparent 70%),
radial-gradient(40% 80% at 90% 0,rgba(34,211,238,.08),transparent 70%)}
a{color:var(--accent)}
.wrap{width:100%;max-width:760px;margin:0 auto;padding:0 16px}
.wrap.wide{max-width:1120px}
.top{padding:18px 0 6px}
.top .wrap{display:flex;align-items:center;gap:10px}
.brand{display:inline-flex;align-items:center;gap:9px;color:var(--text);
text-decoration:none;font-weight:700;letter-spacing:-.01em;font-size:16px}
.brand .logo{border-radius:8px;flex-shrink:0}
.brand small{font-weight:600;color:var(--faint);font-size:12px;letter-spacing:.04em;
text-transform:uppercase;padding:2px 8px;border:1px solid var(--border2);border-radius:999px}
.top .sp{flex:1}
.secure{display:inline-flex;align-items:center;gap:6px;color:var(--dim);font-size:12.5px}
.secure svg{color:var(--ok)}
main{flex:1;padding:12px 0 28px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
box-shadow:var(--shadow)}
.ctx{padding:18px 20px;margin-bottom:16px;display:flex;gap:16px;align-items:flex-start}
.ctx .ic{width:44px;height:44px;border-radius:13px;display:grid;place-items:center;
background:var(--accent-soft);color:var(--accent);flex-shrink:0}
.ctx .body{min-width:0;flex:1}
.ctx .subj{color:var(--dim);font-size:12.5px;font-weight:600;letter-spacing:.03em;
text-transform:uppercase;margin-bottom:2px;overflow-wrap:anywhere}
.ctx h1{font-size:19px;line-height:1.3;margin:0 0 8px;font-weight:700;
letter-spacing:-.01em;overflow-wrap:anywhere}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;font-weight:600;
padding:4px 10px;border-radius:999px;background:var(--panel2);color:var(--dim);
border:1px solid var(--border)}
.chip svg{width:14px;height:14px}
.chip.ok{background:var(--ok-soft);color:var(--ok);border-color:transparent}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;
padding:12px 20px;border-radius:var(--r2);font:inherit;font-weight:650;font-size:15px;
text-decoration:none;cursor:pointer;border:1px solid transparent;
transition:filter .12s,background .12s,transform .06s;min-height:46px}
.btn:active{transform:translateY(1px)}
.btn.pri{background:var(--accent);color:var(--on-accent);
box-shadow:0 6px 18px -6px var(--accent)}
.btn.pri:hover{filter:brightness(1.08)}
.btn.sec{background:var(--panel2);color:var(--text);border-color:var(--border2)}
.btn.sec:hover{background:var(--bg2)}
.btn svg{width:18px;height:18px}
.btn:focus-visible,a:focus-visible,button:focus-visible{outline:3px solid var(--accent);
outline-offset:2px}
.state{padding:40px 24px;text-align:center}
.state .big{width:64px;height:64px;border-radius:20px;margin:0 auto 16px;display:grid;
place-items:center;background:var(--accent-soft);color:var(--accent)}
.state .big svg{width:30px;height:30px}
.state .big.bad{background:var(--bad-soft);color:var(--bad)}
.state .big.warn{background:var(--warn-soft);color:var(--warn)}
.state h2{margin:0 0 6px;font-size:20px;letter-spacing:-.01em}
.state p{margin:0 auto;color:var(--dim);max-width:440px}
.actions{display:flex;flex-wrap:wrap;gap:10px;justify-content:center;margin-top:22px}
.foot{padding:18px 0 calc(22px + env(safe-area-inset-bottom));color:var(--faint);
font-size:12.5px;text-align:center}
.foot p{margin:2px 0}
.foot b{color:var(--dim);font-weight:600}
@media (max-width:560px){
 body{font-size:14.5px}
 .ctx{padding:16px;gap:12px}.ctx .ic{width:38px;height:38px;border-radius:11px}
 .ctx h1{font-size:17px}
 .secure span{display:none}
 .state{padding:32px 18px}
 .actions .btn{flex:1 1 100%}
}
"""

_INTERSTITIAL_CSS = """
.host{display:inline-flex;align-items:center;gap:8px;margin:14px auto 6px;
padding:8px 14px;border-radius:999px;background:var(--panel2);border:1px solid var(--border2);
font-weight:700;font-size:16px;max-width:100%;overflow-wrap:anywhere}
.host svg{color:var(--warn);flex-shrink:0}
.url{margin:12px auto 0;max-width:560px;padding:10px 12px;border-radius:10px;
background:var(--code-bg);border:1px solid var(--border);font:12.5px/1.5 var(--mono);
color:var(--dim);text-align:left;word-break:break-all;max-height:7.5em;overflow:auto}
.hint{margin-top:16px!important;font-size:13px}
"""

_FILE_CSS = """
.fcard{padding:28px 24px;text-align:center}
.fbadge{width:76px;height:88px;margin:0 auto 14px;border-radius:14px;position:relative;
display:grid;place-items:center;background:var(--accent-soft);color:var(--accent)}
.fbadge svg{width:34px;height:34px}
.fbadge span{position:absolute;bottom:-8px;left:50%;transform:translateX(-50%);
background:var(--accent);color:var(--on-accent);font-size:11px;font-weight:800;
letter-spacing:.04em;padding:2px 8px;border-radius:6px}
.fname{font-size:18px;font-weight:700;margin:12px 0 2px;overflow-wrap:anywhere}
.fmeta{color:var(--dim);font-size:13.5px}
"""

_GALLERY_CSS = """
.ghead{display:flex;align-items:center;justify-content:space-between;gap:12px;
flex-wrap:wrap;margin:4px 2px 12px}
.ghead h2{margin:0;font-size:15px;font-weight:650;color:var(--dim)}
.ghead h2 b{color:var(--text)}
.group{margin-bottom:18px}
.glabel{display:flex;align-items:center;gap:7px;color:var(--dim);font-size:13px;
font-weight:600;margin:0 2px 8px}
.glabel svg{width:16px;height:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px}
.tile{margin:0;min-width:0;position:relative;border-radius:14px;overflow:hidden;background:var(--panel);
border:1px solid var(--border);box-shadow:var(--shadow)}
.tile button.open{all:unset;display:block;width:100%;aspect-ratio:4/3;cursor:zoom-in;
background:var(--panel2);position:relative}
.tile button.open:focus-visible{outline:3px solid var(--accent);outline-offset:-3px}
.tile img{position:absolute;inset:0;display:block;width:100%;height:100%;object-fit:cover;
transition:transform .25s ease}
.tile:hover img{transform:scale(1.03)}
.tile .ph{position:absolute;inset:0;display:grid;place-items:center;color:var(--faint)}
.tile .ph svg{width:30px;height:30px}
.tile .vid{position:absolute;inset:0;display:grid;place-items:center;
background:linear-gradient(135deg,#1b2030,#0f1219);color:#fff}
.tile .vid i{width:54px;height:54px;border-radius:50%;display:grid;place-items:center;
background:rgba(255,255,255,.16);backdrop-filter:blur(4px)}
.tile .vid svg{width:24px;height:24px;margin-left:3px}
.tile.err .ph{color:var(--bad)}
.tile .cap{display:flex;align-items:center;gap:8px;padding:8px 8px 8px 12px;
border-top:1px solid var(--border)}
.tile .cap span{flex:1;min-width:0;font-size:12.5px;color:var(--dim);white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.tile .cap a{display:grid;place-items:center;width:32px;height:32px;border-radius:9px;
color:var(--dim);flex-shrink:0}
.tile .cap a:hover{background:var(--panel2);color:var(--accent)}
.tile .cap a svg{width:17px;height:17px}
@media (max-width:560px){.grid{grid-template-columns:repeat(2,1fr);gap:8px}
 .ghead .btn{flex:1 1 100%}}

/* перегляд на весь екран — завжди темний */
.lb{position:fixed;inset:0;z-index:50;display:flex;flex-direction:column;
background:rgba(6,8,12,.96);color:#e8eaf0}
.lb[hidden]{display:none}
.lbtop{display:flex;align-items:center;gap:10px;padding:10px 12px;
padding-top:calc(10px + env(safe-area-inset-top))}
.lbtop .nm{flex:1;min-width:0;font-size:14px;font-weight:600;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.lbtop .cnt{color:#9aa1b2;font-size:13px;font-variant-numeric:tabular-nums}
.ib{display:inline-grid;place-items:center;width:42px;height:42px;border-radius:12px;
border:0;background:rgba(255,255,255,.08);color:#e8eaf0;cursor:pointer;
text-decoration:none;flex-shrink:0;transition:background .12s}
.ib:hover{background:rgba(255,255,255,.16)}
.ib:disabled{opacity:.25;cursor:default}
.ib.on{color:#7b89ff;background:rgba(123,137,255,.18)}
.ib svg{width:20px;height:20px}
.lbmid{flex:1;min-height:0;display:flex;align-items:center;gap:8px;padding:0 10px}
.stage{position:relative;flex:1;height:100%;min-width:0;display:flex;align-items:center;
justify-content:center;overflow:hidden;touch-action:none}
.stage img,.stage video{display:block;max-width:100%;max-height:100%;object-fit:contain;
user-select:none;-webkit-user-drag:none;transform-origin:center;
transition:transform .12s ease-out,opacity .2s;border-radius:6px}
.stage.load img{opacity:0}
.stage::after{content:"";position:absolute;inset:0;margin:auto;width:30px;height:30px;
border-radius:50%;border:3px solid rgba(123,137,255,.2);border-top-color:#7b89ff;
animation:spin .8s linear infinite;opacity:0;pointer-events:none;transition:opacity .15s}
.stage.load::after{opacity:1}
@keyframes spin{to{transform:rotate(360deg)}}
.lbbar{display:flex;justify-content:center;gap:8px;padding:10px 12px;
padding-bottom:calc(12px + env(safe-area-inset-bottom))}
@media (max-width:560px){.lbmid .ib{display:none}.lbmid{padding:0 4px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""

_GALLERY_JS = r"""
(function(){
var tiles=[].slice.call(document.querySelectorAll('.tile'));
var items=tiles.map(function(t){return{i:+t.dataset.i,ext:t.dataset.ext,
  name:t.dataset.name,src:t.dataset.src}});
var lb=document.getElementById('lb'),stage=document.getElementById('stage'),
  nm=document.getElementById('nm'),cnt=document.getElementById('cnt'),
  dl=document.getElementById('lbdl'),prev=document.getElementById('prev'),
  next=document.getElementById('next'),rotb=document.getElementById('rot');
var media=null,cur=0,scale=1,rot=0,px=0,py=0,lastFocus=null;
function isVid(it){return it.ext==='mp4'||it.ext==='webm';}
tiles.forEach(function(t,k){
  var img=t.querySelector('img');
  if(img){
    var ok=function(){t.classList.add('ok');};
    var bad=function(){t.classList.add('err');img.remove();};
    if(img.complete&&img.naturalWidth)ok();else{img.addEventListener('load',ok);img.addEventListener('error',bad);}
  }
  t.querySelector('button.open').addEventListener('click',function(){open(k);});
});
function apply(){if(media)media.style.transform=
  'translate('+px+'px,'+py+'px) scale('+scale+') rotate('+rot+'deg)';}
function reset(){scale=1;rot=0;px=0;py=0;rotb.classList.remove('on');apply();}
function show(k){
  cur=Math.max(0,Math.min(items.length-1,k));var it=items[cur];
  stage.textContent='';
  if(isVid(it)){media=document.createElement('video');media.controls=true;
    media.playsInline=true;media.autoplay=true;}
  else{media=document.createElement('img');media.alt=it.name;stage.classList.add('load');
    media.addEventListener('load',function(){stage.classList.remove('load');});
    media.addEventListener('error',function(){stage.classList.remove('load');});}
  media.src=it.src;stage.appendChild(media);bindPan();reset();
  nm.textContent=it.name;cnt.textContent=(cur+1)+' / '+items.length;
  dl.href=it.src;dl.setAttribute('download',it.name);
  prev.disabled=cur===0;next.disabled=cur===items.length-1;
}
function open(k){lastFocus=document.activeElement;lb.hidden=false;
  document.documentElement.style.overflow='hidden';show(k);
  document.getElementById('close').focus();}
function close(){lb.hidden=true;stage.textContent='';media=null;
  document.documentElement.style.overflow='';if(lastFocus)lastFocus.focus();}
function bindPan(){var drag=null;
  media.addEventListener('dblclick',function(){if(scale>1)reset();else{scale=2.4;apply();}});
  media.addEventListener('pointerdown',function(e){if(scale<=1)return;
    drag={x:e.clientX-px,y:e.clientY-py};media.setPointerCapture(e.pointerId);});
  media.addEventListener('pointermove',function(e){if(!drag)return;
    px=e.clientX-drag.x;py=e.clientY-drag.y;apply();});
  media.addEventListener('pointerup',function(){drag=null;});
  media.addEventListener('wheel',function(e){e.preventDefault();
    scale=Math.min(8,Math.max(1,scale*(e.deltaY<0?1.15:0.87)));
    if(scale===1)reset();else apply();},{passive:false});}
document.getElementById('close').onclick=close;
prev.onclick=function(){show(cur-1);};next.onclick=function(){show(cur+1);};
document.getElementById('zin').onclick=function(){scale=Math.min(8,scale*1.3);apply();};
document.getElementById('zout').onclick=function(){scale=Math.max(1,scale/1.3);
  if(scale<=1)reset();else apply();};
rotb.onclick=function(){rot=(rot+90)%360;rotb.classList.toggle('on',rot!==0);apply();};
document.getElementById('rst').onclick=reset;
var pinch=null,sx=null,sy=null;
stage.addEventListener('touchstart',function(e){
  if(e.touches.length===2){pinch={d:Math.hypot(e.touches[0].clientX-e.touches[1].clientX,
    e.touches[0].clientY-e.touches[1].clientY),s:scale};sx=null;}
  else if(e.touches.length===1){pinch=null;sx=e.touches[0].clientX;sy=e.touches[0].clientY;}
},{passive:true});
stage.addEventListener('touchmove',function(e){if(pinch&&e.touches.length===2){
  var d=Math.hypot(e.touches[0].clientX-e.touches[1].clientX,e.touches[0].clientY-e.touches[1].clientY);
  scale=Math.min(8,Math.max(1,pinch.s*d/pinch.d));apply();}},{passive:true});
stage.addEventListener('touchend',function(e){if(sx===null||scale>1)return;
  var dx=e.changedTouches[0].clientX-sx,dy=e.changedTouches[0].clientY-sy;
  if(Math.abs(dx)>50&&Math.abs(dx)>Math.abs(dy)*1.5)show(cur+(dx<0?1:-1));sx=null;},{passive:true});
addEventListener('keydown',function(e){if(lb.hidden)return;
  if(e.key==='Escape')close();else if(e.key==='ArrowLeft')show(cur-1);
  else if(e.key==='ArrowRight')show(cur+1);else if(e.key==='0')reset();});
})();
"""

_PROSE_CSS = """
.note{padding:26px 28px}
.note .nh{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;
padding-bottom:14px;margin-bottom:18px;border-bottom:1px solid var(--border)}
.note .nh h2{margin:0;font-size:24px;line-height:1.25;letter-spacing:-.02em;
overflow-wrap:anywhere}
.note .upd{color:var(--faint);font-size:12.5px;white-space:nowrap;padding-top:6px}
.prose{font-size:15.5px;line-height:1.7;overflow-wrap:anywhere}
.prose>:first-child{margin-top:0}.prose>:last-child{margin-bottom:0}
.prose h1,.prose h2,.prose h3,.prose h4,.prose h5,.prose h6{line-height:1.3;
margin:1.5em 0 .5em;letter-spacing:-.01em}
.prose h1{font-size:1.55em}.prose h2{font-size:1.32em}.prose h3{font-size:1.15em}
.prose h4,.prose h5,.prose h6{font-size:1em}
.prose p{margin:.7em 0}
.prose ul,.prose ol{margin:.6em 0;padding-left:1.5em}
.prose li{margin:.25em 0}
.prose li::marker{color:var(--faint)}
.prose li.task{list-style:none;margin-left:-1.4em;display:flex;gap:.55em;align-items:flex-start}
.prose li.task input,.prose li.task .tcheck{flex-shrink:0;width:18px;height:18px;margin:.28em 0 0;
border-radius:5px;border:2px solid var(--border2);background:var(--panel);
accent-color:var(--accent);display:inline-block}
.prose li.task.done .tcheck{background:var(--accent);border-color:var(--accent)}
.prose li.task.done>span.t{color:var(--faint);text-decoration:line-through}
.prose a{color:var(--accent);text-decoration:underline;text-decoration-thickness:1px;
text-underline-offset:2px}
.prose strong{font-weight:700}
.prose del{color:var(--faint)}
.prose code{font:.88em/1.5 var(--mono);background:var(--code-bg);border:1px solid var(--border);
padding:.1em .38em;border-radius:6px}
.prose pre{background:var(--code-bg);border:1px solid var(--border);border-radius:12px;
padding:14px 16px;overflow:auto;margin:1em 0;line-height:1.55}
.prose pre code{background:none;border:0;padding:0;font-size:13.5px;white-space:pre}
.prose blockquote{margin:1em 0;padding:.4em 1em;border-left:3px solid var(--accent);
background:var(--accent-soft);border-radius:0 10px 10px 0;color:var(--dim)}
.prose blockquote p{margin:.3em 0}
.prose hr{border:0;border-top:1px solid var(--border2);margin:1.6em 0}
.prose img{max-width:100%;height:auto;border-radius:10px;display:block;margin:.8em 0}
.prose .tbl{overflow-x:auto;margin:1em 0;border:1px solid var(--border);border-radius:12px}
.prose table{border-collapse:collapse;width:100%;font-size:14px}
.prose th,.prose td{padding:8px 12px;border-bottom:1px solid var(--border);text-align:left;
vertical-align:top}
.prose th{background:var(--panel2);font-weight:650}
.prose tr:last-child td{border-bottom:0}
.prose .al-c{text-align:center}.prose .al-r{text-align:right}
.prose .fchip{display:inline-flex;align-items:center;gap:6px;max-width:100%;
padding:2px 10px 2px 4px;border-radius:8px;background:var(--panel2);
border:1px solid var(--border2);font-size:.9em;text-decoration:none;color:var(--text);
vertical-align:baseline}
.prose .fchip .fx{font:700 10px/1 var(--font);padding:4px 5px;border-radius:5px;
background:var(--accent-soft);color:var(--accent)}
.prose .fchip .fs{color:var(--faint);font-size:.88em}
.prose .fchip.missing{color:var(--faint);font-style:italic;padding-left:10px}
.att{margin-top:16px;padding:18px 20px}
.att h3{margin:0 0 10px;font-size:14px;color:var(--dim);font-weight:650;
display:flex;align-items:center;gap:8px}
.att h3 span{background:var(--panel2);border:1px solid var(--border);border-radius:999px;
font-size:12px;padding:1px 8px}
.att ul{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.att li{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:12px;
border:1px solid var(--border);background:var(--panel2)}
.att .fi{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;
background:var(--accent-soft);color:var(--accent);flex-shrink:0}
.att .fi svg{width:19px;height:19px}
.att .meta{flex:1;min-width:0}
.att .meta b{display:block;font-weight:600;font-size:14px;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.att .meta small{color:var(--faint);font-size:12px}
.att a.go{display:inline-flex;align-items:center;gap:6px;padding:8px 12px;border-radius:10px;
background:var(--panel);border:1px solid var(--border2);color:var(--text);
text-decoration:none;font-weight:600;font-size:13px;flex-shrink:0}
.att a.go:hover{border-color:var(--accent);color:var(--accent)}
.att a.go svg{width:16px;height:16px}
@media (max-width:560px){.note{padding:20px 16px}.note .nh{flex-direction:column;gap:2px}
 .note .nh h2{font-size:20px}.note .upd{padding:0}.att{padding:16px}
 .att a.go span{display:none}}
"""


# ------------------------------------------------------------------- layout

_KIND_LABEL = {
    "url": ("link", "Посилання"),
    "file": ("file", "Файл"),
    "gallery": ("image", "Фото та відео"),
    "note": ("note", "Нотатка"),
}


def _ctx_card(ctx: dict | None) -> str:
    """Картка контексту ДЗ: предмет, назва, дедлайн, «Здано через M1 ID»."""
    if not ctx:
        return ""
    subject = (ctx.get("subject") or "").strip()
    title = (ctx.get("title") or "").strip()
    due = fmt_date(ctx.get("due"))
    kind = ctx.get("kind") or ""
    if not (subject or title or due):
        return ""
    ic_name, kind_label = _KIND_LABEL.get(kind, ("file", ""))
    chips = [f'<span class="chip ok">{icon("check", 14)}Здано через M1 ID</span>']
    if due:
        chips.append(f'<span class="chip">{icon("calendar", 14)}'
                     f'Дедлайн {esc(due)}</span>')
    if kind_label:
        chips.append(f'<span class="chip">{icon(ic_name, 14)}{esc(kind_label)}</span>')
    if ctx.get("student"):
        chips.append(f'<span class="chip">Студент: {esc(ctx["student"])}</span>')
    if ctx.get("teacher"):
        chips.append(f'<span class="chip">Викладач: {esc(ctx["teacher"])}</span>')
    subj_html = f'<div class="subj">{esc(subject)}</div>' if subject else ""
    title_html = f"<h1>{esc(title or 'Домашнє завдання')}</h1>"
    return (f'<section class="card ctx" aria-label="Домашнє завдання">'
            f'<div class="ic">{icon(ic_name, 22)}</div><div class="body">'
            f'{subj_html}{title_html}<div class="chips">{"".join(chips)}</div>'
            f"</div></section>")


def _csp(nonce: str, *, script: bool, img_src: str, media_src: str | None) -> str:
    parts = ["default-src 'none'",
             f"style-src 'nonce-{nonce}'",
             f"img-src {img_src}"]
    if script:
        parts.append(f"script-src 'nonce-{nonce}'")
    if media_src:
        parts.append(f"media-src {media_src}")
    parts += ["base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'"]
    return "; ".join(parts)


def security_headers(csp: str) -> dict:
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Robots-Tag": "noindex, nofollow",
        "Cache-Control": "no-store",
    }


def page(title: str, body_html: str, *, status: int = 200,
         ctx: dict | None = None, script: str | None = None,
         wide: bool = False, img_src: str = "'self' data:",
         media_src: str | None = None, extra_css: str = "") -> HTMLResponse:
    """Спільний layout. `title` екранується; `body_html` — уже безпечний HTML."""
    nonce = secrets.token_urlsafe(16)
    wrap = "wrap wide" if wide else "wrap"
    script_html = (f'<script nonce="{nonce}">{script}</script>' if script else "")
    doc = f"""<!doctype html>
<html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<meta name="referrer" content="no-referrer">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#f5f6fa" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0b0e14" media="(prefers-color-scheme: dark)">
<title>{esc(title)} · M1 ID</title>
<style nonce="{nonce}">{_BASE_CSS}{extra_css}</style></head>
<body>
<header class="top"><div class="{wrap}">
<span class="brand">{_WORDMARK}M1 ID<small>Provider</small></span>
<span class="sp"></span>
<span class="secure">{icon("shield", 16)}<span>Захищене посилання</span></span>
</div></header>
<main><div class="{wrap}">{_ctx_card(ctx)}{body_html}</div></main>
<footer class="foot"><div class="{wrap}">
<p><b>M1 ID</b> — сервіс для студентів IT STEP. Роботу здано через M1 Provider.</p>
<p>Вміст надав студент; M1 ID не перевіряє файли та сторонні сайти.</p>
</div></footer>{script_html}
</body></html>"""
    return HTMLResponse(doc, status_code=status, headers=security_headers(
        _csp(nonce, script=bool(script), img_src=img_src, media_src=media_src)))


# ------------------------------------------------------------------ сторінки

def error_page(title: str, msg: str, *, icon_name: str = "error",
               status: int = 502, ctx: dict | None = None) -> HTMLResponse:
    """Помилка / вилучене / не знайдене. title та msg екрануються."""
    name = _EMOJI_ICON.get(icon_name, icon_name)
    if name not in _ICONS:
        name = "error"
    tone = ("warn" if name == "warning"
            else "" if name in ("lock", "search", "link") else "bad")
    body = (f'<section class="card state" role="alert">'
            f'<div class="big {tone}">{icon(name, 30)}</div>'
            f"<h2>{esc(title)}</h2><p>{esc(msg)}</p></section>")
    return page(title, body, status=status, ctx=ctx)


def interstitial_page(target_url: str, *, ctx: dict | None = None) -> HTMLResponse:
    """Попередження перед переходом на зовнішній (недовірений) сайт."""
    try:
        host = urlsplit(target_url).hostname or ""
    except ValueError:
        host = ""
    href = esc(target_url)
    body = f"""<section class="card state">
<div class="big warn">{icon("external", 30)}</div>
<h2>Ви переходите на зовнішній сайт</h2>
<p>Студент додав до домашнього завдання посилання на інший ресурс.
M1 ID не контролює його вміст.</p>
<div class="host">{icon("link", 18)}{esc(host) or "невідомий хост"}</div>
<div class="url">{href}</div>
<div class="actions">
<a class="btn pri" rel="noopener noreferrer nofollow" href="{href}">Перейти на сайт{icon("external", 18)}</a>
</div>
<p class="hint">Переконайтеся, що адреса виглядає очікувано, перш ніж вводити будь-які дані.</p>
</section>"""
    return page("Перехід на зовнішній сайт", body, ctx=ctx,
                extra_css=_INTERSTITIAL_CSS)


def gallery_page(*, slug: str, items: list[dict],
                 ctx: dict | None = None) -> HTMLResponse:
    """Галерея: сітка + перегляд на весь екран. items — маніфест посилання."""
    base = f"/api/v1/files/{esc(slug)}"
    groups: list[tuple[str, list[str]]] = []
    n_img = n_vid = 0
    for i, it in enumerate(items):
        name = str(it.get("name") or f"файл {i + 1}")
        ext = str(it.get("ext") or "").lower()
        is_vid = ext in ("mp4", "webm")
        n_vid += is_vid
        n_img += not is_vid
        src = f"{base}/media/{i}"
        if is_vid:
            inner = f'<span class="vid"><i>{icon("play", 24)}</i></span>'
        else:
            inner = (f'<span class="ph">{icon("image", 30)}</span>'
                     f'<img src="{src}" alt="{esc(name)}" loading="lazy" '
                     f'decoding="async">')
        tile = (f'<figure class="tile" data-i="{i}" data-ext="{esc(ext)}" '
                f'data-name="{esc(name)}" data-src="{src}">'
                f'<button class="open" type="button" '
                f'aria-label="Відкрити {esc(name)}">{inner}</button>'
                f'<figcaption class="cap"><span title="{esc(name)}">{esc(name)}'
                f'</span><a href="{src}" download="{esc(name)}" '
                f'title="Скачати" aria-label="Скачати {esc(name)}">'
                f'{icon("download", 17)}</a></figcaption></figure>')
        label = str(it.get("zip") or "")
        if groups and groups[-1][0] == label:
            groups[-1][1].append(tile)
        else:
            groups.append((label, [tile]))
    parts = []
    for label, tiles in groups:
        head = (f'<div class="glabel">{icon("archive", 16)}З архіву '
                f'{esc(label)}</div>' if label else "")
        parts.append(f'<section class="group">{head}<div class="grid">'
                     f'{"".join(tiles)}</div></section>')
    stats = []
    if n_img:
        stats.append(f"<b>{n_img}</b> фото")
    if n_vid:
        stats.append(f"<b>{n_vid}</b> відео")
    has_zip = any(it.get("zip") for it in items)
    dl_label = "Скачати архів" if has_zip else "Скачати оригінал"
    body = f"""<div class="ghead"><h2>{" · ".join(stats) or "Порожньо"}</h2>
<a class="btn pri" href="{base}/download">{icon("download", 18)}{dl_label}</a></div>
{"".join(parts)}
<div class="lb" id="lb" hidden role="dialog" aria-modal="true" aria-label="Перегляд">
<div class="lbtop"><span class="nm" id="nm"></span><span class="cnt" id="cnt"></span>
<a class="ib" id="lbdl" href="#" title="Скачати" aria-label="Скачати">{icon("download", 20)}</a>
<button class="ib" id="close" type="button" title="Закрити" aria-label="Закрити">{icon("close", 20)}</button></div>
<div class="lbmid"><button class="ib" id="prev" type="button" aria-label="Попереднє">{icon("prev", 20)}</button>
<div class="stage" id="stage"></div>
<button class="ib" id="next" type="button" aria-label="Наступне">{icon("next", 20)}</button></div>
<div class="lbbar"><button class="ib" id="zin" type="button" title="Збільшити" aria-label="Збільшити">{icon("zin", 20)}</button>
<button class="ib" id="zout" type="button" title="Зменшити" aria-label="Зменшити">{icon("zout", 20)}</button>
<button class="ib" id="rot" type="button" title="Повернути" aria-label="Повернути">{icon("rotate", 20)}</button>
<button class="ib" id="rst" type="button" title="Скинути" aria-label="Скинути">{icon("reset", 20)}</button></div>
</div>"""
    title = (ctx or {}).get("title") or "Розв'язок"
    ctx2 = dict(ctx or {})
    ctx2.setdefault("kind", "gallery")
    return page(title, body, ctx=ctx2, script=_GALLERY_JS, wide=True,
                img_src="'self' data:", media_src="'self'",
                extra_css=_GALLERY_CSS)


def file_page(*, name: str, size: int | None = None, open_url: str,
              download_url: str | None = None,
              ctx: dict | None = None) -> HTMLResponse:
    """Картка одного файла з кнопками «Відкрити» / «Завантажити»."""
    kind = kind_of(name)
    meta = " · ".join(x for x in (ext_label(name), fmt_size(size)) if x)
    btns = []
    ou = safe_href(open_url, allow_relative=True)
    du = safe_href(download_url, allow_relative=True) if download_url else None
    if ou:
        btns.append(f'<a class="btn pri" href="{esc(ou)}" rel="noopener noreferrer">'
                    f'{icon("external", 18)}Відкрити</a>')
    if du:
        btns.append(f'<a class="btn sec" href="{esc(du)}" download '
                    f'rel="noopener noreferrer">{icon("download", 18)}Завантажити</a>')
    body = (f'<section class="card fcard"><div class="fbadge">{icon(kind, 34)}'
            f'<span>{esc(ext_label(name))}</span></div>'
            f'<div class="fname">{esc(name)}</div><div class="fmeta">{esc(meta)}</div>'
            f'<div class="actions">{"".join(btns)}</div></section>')
    ctx2 = dict(ctx or {})
    ctx2.setdefault("kind", "file")
    return page(name or "Файл", body, ctx=ctx2, extra_css=_FILE_CSS)


def note_page(*, link_ctx: dict, title: str, body_html: str,
              files: list[dict], updated_at: str | None) -> HTMLResponse:
    """Здана нотатка. body_html — ВЖЕ санітизований HTML від викликача."""
    ctx = dict(link_ctx or {})
    ctx.setdefault("kind", "note")
    upd = fmt_datetime(updated_at)
    upd_html = f'<span class="upd">Оновлено {esc(upd)}</span>' if upd else ""
    note_title = (title or "").strip() or "Без назви"
    rows = []
    for f in files or []:
        fname = str(f.get("name") or "файл")
        meta = " · ".join(x for x in (ext_label(fname), fmt_size(f.get("size"))) if x)
        href = safe_href(f.get("url"), allow_relative=True)
        link = (f'<a class="go" href="{esc(href)}" target="_blank" '
                f'rel="noopener noreferrer nofollow">{icon("download", 16)}'
                f'<span>Відкрити</span></a>' if href else "")
        rows.append(f'<li><span class="fi">{icon(kind_of(fname), 19)}</span>'
                    f'<span class="meta"><b title="{esc(fname)}">{esc(fname)}</b>'
                    f'<small>{esc(meta)}</small></span>{link}</li>')
    att = (f'<section class="card att"><h3>{icon("file", 18)}Вкладення'
           f'<span>{len(rows)}</span></h3><ul>{"".join(rows)}</ul></section>'
           if rows else "")
    body = (f'<article class="card note"><div class="nh"><h2>{esc(note_title)}</h2>'
            f'{upd_html}</div><div class="prose">{body_html}</div></article>{att}')
    return page(note_title, body, ctx=ctx, img_src="'self' data: https: http:",
                extra_css=_PROSE_CSS)


# ----------------------------------------------------------------- Markdown

_FILE_REF = re.compile(r"(^|[^A-Za-z0-9])file:([A-Za-z0-9]{16})(?![A-Za-z0-9])")
_PH = "\x01"
_LINK_ATTRS = 'target="_blank" rel="noopener noreferrer nofollow"'


def _chip(token: str, resolve_file: Callable[[str], dict | None] | None) -> str:
    info = None
    if resolve_file:
        try:
            info = resolve_file(token)
        except Exception:
            info = None
    if not info:
        return '<span class="fchip missing">файл недоступний</span>'
    name = str(info.get("name") or "файл")
    inner = (f'<span class="fx">{esc(ext_label(name))}</span>'
             f'<span class="fn">{esc(name)}</span>')
    sz = fmt_size(info.get("size"))
    if sz:
        inner += f'<span class="fs">{esc(sz)}</span>'
    href = safe_href(info.get("url"), allow_relative=True)
    if href:
        return (f'<a class="fchip" href="{esc(href)}" title="{esc(name)}" '
                f'{_LINK_ATTRS}>{inner}</a>')
    return f'<span class="fchip" title="{esc(name)}">{inner}</span>'


def _emph(t: str) -> str:
    # тіло не перетинає власний маркер — кожна стартова позиція відпадає
    # за O(довжини сегмента), без квадратичного перебору на непарних маркерах
    t = re.sub(r"\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![\w_])__(?=\S)([^_\n]+?)(?<=\S)__(?![\w_])",
               r"<strong>\1</strong>", t)
    t = re.sub(r"(^|[^*\w])\*([^*\s](?:[^*]*[^*\s])?)\*(?!\*)",
               r"\1<em>\2</em>", t)
    t = re.sub(r"~~(?=\S)([^~\n]+?)(?<=\S)~~", r"<del>\1</del>", t)
    return t


def _inline(src: str, resolve_file) -> str:
    """Інлайн-розмітка: екранування ПЕРШИМ, далі власні теги через «схованку»."""
    stash: list[str] = []

    def put(h: str) -> str:
        stash.append(h)
        return f"{_PH}{len(stash) - 1}{_PH}"

    t = src.replace(_PH, "")
    t = re.sub(r"\\([\\`*_~\[\]#>+\-.!|])", lambda m: put(esc(m.group(1))), t)
    t = esc(t)
    t = re.sub(r"`([^`]+)`", lambda m: put(f"<code>{m.group(1)}</code>"), t)
    t = _FILE_REF.sub(lambda m: m.group(1) + put(_chip(m.group(2), resolve_file)), t)

    def _img(m):
        # alt іде в атрибут: прибираємо схованки (чипи містять лапки)
        alt = re.sub(_PH + r"\d+" + _PH, "", m.group(1))
        url = m.group(2)
        # маркер схованки в URL розгорнувся б у сирий HTML всередині атрибута
        href = None if _PH in url else safe_href(url)
        if not href:
            return alt
        return put(f'<img src="{esc(href)}" alt="{alt}" loading="lazy" '
                   f'referrerpolicy="no-referrer">')

    t = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", _img, t)

    def _link(m):
        text, url = m.group(1), m.group(2)
        href = None if _PH in url else safe_href(url)
        if not href:
            return text
        return put(f'<a href="{esc(href)}" {_LINK_ATTRS}>{_emph(text)}</a>')

    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link, t)

    def _auto(m):
        pre, url = m.group(1), m.group(2)
        trail = ""
        while url and url[-1] in ".,;:!?":
            trail = url[-1] + trail
            url = url[:-1]
        href = safe_href(url)
        if not href:
            return m.group(0)
        return pre + put(f'<a href="{esc(href)}" {_LINK_ATTRS}>{url}</a>') + trail

    t = re.sub(r"(^|[\s(])(https?://[^\s<)\x01]+)", _auto, t)
    t = _emph(t)
    for _ in range(4):  # вкладені схованки (посилання з кодом усередині тощо)
        if _PH not in t:
            break
        t = re.sub(f"{_PH}(\\d+){_PH}",
                   lambda m: stash[int(m.group(1))] if int(m.group(1)) < len(stash)
                   else "", t)
    return t.replace(_PH, "")


_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, buf, i = [], "", 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            buf += "\\|"
            i += 2
            continue
        if s[i] == "|":
            cells.append(buf.strip())
            buf = ""
        else:
            buf += s[i]
        i += 1
    cells.append(buf.strip())
    return cells


def markdown_to_safe_html(md: str, *,
                          resolve_file: Callable[[str], dict | None] | None = None
                          ) -> str:
    """Markdown → безпечний HTML. Сирий HTML ніколи не проходить (екранується)."""
    lines = (md or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    para: list[str] = []
    quote: list[str] = []
    lst: dict | None = None
    inl = lambda s: _inline(s, resolve_file)  # noqa: E731

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(inl(x) for x in para) + "</p>")
            para.clear()

    def flush_quote():
        if quote:
            out.append("<blockquote><p>" + "<br>".join(inl(x) for x in quote)
                       + "</p></blockquote>")
            quote.clear()

    def flush_list():
        nonlocal lst
        if lst:
            out.append(f"<{lst['tag']}>{''.join(lst['items'])}</{lst['tag']}>")
        lst = None

    def flush_all():
        flush_para()
        flush_quote()
        flush_list()

    i = 0
    while i < len(lines):
        line = lines[i]

        fence = re.match(r"^\s*(```|~~~)\s*([\w+#.-]{0,20})", line)
        if fence:
            flush_all()
            marker = fence.group(1)
            lang = re.sub(r"[^\w+#-]", "", fence.group(2) or "")
            buf = []
            i += 1
            while i < len(lines) and not lines[i].lstrip().startswith(marker):
                buf.append(lines[i])
                i += 1
            i += 1
            cls = f' class="language-{esc(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{esc(chr(10).join(buf))}</code></pre>")
            continue

        if not line.strip():
            flush_all()
            i += 1
            continue

        # лінійний розбір (без лінивого «.*?» перед «\s*#*\s*$» — кубічний ReDoS)
        h = re.match(r"^(#{1,6})(?:[ \t]+(.*))?$", line)
        if h:
            flush_all()
            n = len(h.group(1))
            text = (h.group(2) or "").rstrip()
            # закривальні «###» за CommonMark: лише після пробілу або весь текст
            # (рядкові операції, без регекспа — лінійно на довгих пробілах)
            bare = text.rstrip("#")
            if bare != text and (not bare or bare[-1] in " \t"):
                text = bare.rstrip()
            out.append(f"<h{n}>{inl(text)}</h{n}>")
            i += 1
            continue

        if re.match(r"^\s*([-*_])(\s*\1){2,}\s*$", line):
            flush_all()
            out.append("<hr>")
            i += 1
            continue

        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) \
                and "-" in lines[i + 1]:
            flush_all()
            head = _split_row(line)
            aligns = []
            for c in _split_row(lines[i + 1]):
                c = c.strip()
                if c.startswith(":") and c.endswith(":"):
                    aligns.append(' class="al-c"')
                elif c.endswith(":"):
                    aligns.append(' class="al-r"')
                else:
                    aligns.append("")
            ncol = len(head)
            aligns = (aligns + [""] * ncol)[:ncol]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                cells = (_split_row(lines[i]) + [""] * ncol)[:ncol]
                rows.append("<tr>" + "".join(
                    f"<td{aligns[k]}>{inl(c)}</td>" for k, c in enumerate(cells))
                    + "</tr>")
                i += 1
            thead = "<tr>" + "".join(
                f"<th{aligns[k]}>{inl(c)}</th>" for k, c in enumerate(head)) + "</tr>"
            out.append(f'<div class="tbl"><table><thead>{thead}</thead>'
                       f'<tbody>{"".join(rows)}</tbody></table></div>')
            continue

        q = re.match(r"^\s{0,3}>\s?(.*)$", line)
        if q:
            flush_para()
            flush_list()
            quote.append(q.group(1))
            i += 1
            continue

        li = re.match(r"^\s*([-*+]|\d{1,9}[.)])\s+(.*)$", line)
        if li:
            flush_para()
            flush_quote()
            tag = "ol" if li.group(1)[0].isdigit() else "ul"
            if lst and lst["tag"] != tag:
                flush_list()
            if lst is None:
                lst = {"tag": tag, "items": []}
            task = re.match(r"^\[( |x|X)\]\s+(.*)$", li.group(2))
            if task:
                done = task.group(1) != " "
                chk = " checked" if done else ""
                lst["items"].append(
                    f'<li class="task{" done" if done else ""}">'
                    f'<input type="checkbox" disabled{chk} '
                    f'aria-label="{"виконано" if done else "не виконано"}">'
                    f'<span class="t">{inl(task.group(2))}</span></li>')
            else:
                lst["items"].append(f"<li>{inl(li.group(2))}</li>")
            i += 1
            continue

        flush_quote()
        flush_list()
        para.append(line)
        i += 1
    flush_all()
    return "".join(out)

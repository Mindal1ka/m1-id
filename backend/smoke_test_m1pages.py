"""Smoke-test сторінок для вчителів (app/services/m1_pages.py + обгортки в
app/services/links.py): помилки, проміжна сторінка зовнішнього переходу,
галерея, картка файла, здана нотатка та серверний Markdown → безпечний HTML.

Перевіряє екранування (XSS у назвах ДЗ/предметі/іменах файлів/Markdown),
відкидання javascript:/data: посилань, наявність темної теми, CSP з nonce.
Офлайновий: тимчасова SQLite, жодних звернень до MyStat.

Запуск:  python smoke_test_m1pages.py   (з папки backend, venv активний)
Необов'язково: M1PAGES_SAMPLES_DIR=<тека> — зберегти приклади сторінок.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="m1id_m1pages_")
os.environ["M1ID_DB_URL"] = f"sqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["M1ID_SECRET_KEY"] = "m1pages-secret-key-0123456789abcdef-0123"
os.environ["M1ID_TOKEN_ENC_KEY"] = "m1pages-test-enc-key"
os.environ["M1ID_TELEGRAM_BOT_TOKEN"] = ""
os.environ["M1ID_EMAIL_MX_CHECK"] = "false"
os.environ["M1ID_DEBUG"] = "1"

sys.path.insert(0, str(Path(__file__).parent))

from app.services import m1_pages as P  # noqa: E402

FAILS: list[str] = []
XSS = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


def check(cond, label: str) -> None:
    if cond:
        print("  ok  ", label)
    else:
        print("  FAIL", label)
        FAILS.append(label)


def text(resp) -> str:
    return resp.body.decode("utf-8")


def no_xss(html: str, label: str) -> None:
    # Жодного «живого» тегу з payload: лише заекрановані варіанти.
    # Справжні <script nonce=…> layout'у дозволені, без nonce — ні.
    scripts = re.findall(r"<script(?![^>]*\bnonce=)[^>]*>", html)
    check(not scripts, f"{label}: немає <script> без nonce")
    check("alert(1)</script>" not in html, f"{label}: payload <script> заекрановано")
    check("<img src=x" not in html, f"{label}: payload <img onerror> заекрановано")
    bare = re.sub(r'"[^"]*"', '""', html)  # значення атрибутів не рахуються
    check(not re.search(r"<[^>]+\sonerror=", bare), f"{label}: немає onerror-атрибутів")
    check("javascript:" not in html.lower(), f"{label}: немає javascript:")


def csp_ok(resp, label: str, *, script: bool) -> None:
    csp = resp.headers.get("content-security-policy", "")
    check("default-src 'none'" in csp, f"{label}: CSP default-src 'none'")
    check("frame-ancestors 'none'" in csp and "base-uri 'none'" in csp,
          f"{label}: CSP frame-ancestors/base-uri")
    check("unsafe-inline" not in csp, f"{label}: CSP без 'unsafe-inline'")
    m = re.search(r"style-src 'nonce-([^']+)'", csp)
    check(bool(m) and f'<style nonce="{m.group(1)}">' in text(resp),
          f"{label}: style nonce збігається")
    check(("script-src 'nonce-" in csp) == script, f"{label}: script-src={script}")
    check(resp.headers.get("x-content-type-options") == "nosniff", f"{label}: nosniff")
    check(resp.headers.get("referrer-policy") == "no-referrer", f"{label}: no-referrer")
    check(resp.headers.get("x-frame-options") == "DENY", f"{label}: X-Frame-Options")
    check("noindex" in resp.headers.get("x-robots-tag", ""), f"{label}: noindex")
    h = text(resp)
    check("prefers-color-scheme:dark" in h, f"{label}: темна тема")
    check('name="viewport"' in h, f"{label}: viewport")
    check('lang="uk"' in h, f"{label}: lang=uk")


def test_helpers() -> None:
    print("helpers")
    check(P.fmt_date("2026-11-12 23:59:00") == "12.11.2026", "fmt_date ISO")
    check(P.fmt_date("2026-11-12T10:00:00+02:00") == "12.11.2026", "fmt_date ISO tz")
    check(P.fmt_date("5.3.2026") == "05.03.2026", "fmt_date dd.mm.yyyy")
    check(P.fmt_date("") == "", "fmt_date empty")
    check(P.fmt_size(512) == "512 Б" and P.fmt_size(1536) == "1,5 КБ",
          "fmt_size")
    check(P.fmt_size(5 * 1024 * 1024) == "5,0 МБ", "fmt_size МБ")
    check(P.safe_href("javascript:alert(1)") is None, "safe_href javascript")
    check(P.safe_href("java\tscript:alert(1)") is None, "safe_href tab-обхід")
    check(P.safe_href("jav&#x09;ascript:alert(1)") is None, "safe_href entity-обхід")
    check(P.safe_href("data:text/html,x") is None, "safe_href data:")
    check(P.safe_href("//evil.example/x") is None, "safe_href protocol-relative")
    check(P.safe_href("/api/x", allow_relative=True) == "/api/x", "safe_href relative")
    check(P.safe_href("/api/x") is None, "safe_href relative вимкнено")
    check(P.safe_href("https://ok.example/a?b=1&c=2") == "https://ok.example/a?b=1&c=2",
          "safe_href https")
    check(P.safe_href("https://x.com/\x011\x01") is None, "safe_href керуючі символи")
    # маркери «схованки» в URL не розгортаються в HTML всередині атрибута
    _rf = lambda t: {"name": "a.pdf", "size": 3, "url": "https://fs.itstep.org/a"}  # noqa: E731
    for src in ("[a](https://x.com/file:ABCDEFGHIJKLMNOP)",
                "![a](https://x.com/file:ABCDEFGHIJKLMNOP)",
                "[a](https://x.com/`co`)"):
        h = P.markdown_to_safe_html(src, resolve_file=_rf)
        check('="https://x.com/<' not in h and "x.com/<" not in h,
              f"схованка в URL не ламає атрибут: {src}")
    # ReDoS: заголовок із довгими пробілами та непарні маркери акцентів
    import time as _t
    for label, src in (("заголовок", "# a" + " " * 20000 + "b"),
                       ("**", "**a " * 50000), ("__", "__a " * 50000),
                       ("~~", "~~a " * 50000)):
        t0 = _t.perf_counter()
        P.markdown_to_safe_html(src)
        dt = _t.perf_counter() - t0
        check(dt < 1.0, f"лінійний рендер ({label}): {dt:.2f} с")
    check(P.markdown_to_safe_html("## Назва ##") == "<h2>Назва</h2>",
          "закривальні # заголовка")
    check(P.markdown_to_safe_html("# C#") == "<h1>C#</h1>", "C# у заголовку лишається")


def test_error_pages() -> list:
    print("error_page")
    r = P.error_page(XSS, XSS, icon_name="🔒", status=410)
    check(r.status_code == 410, "status 410")
    no_xss(text(r), "error")
    csp_ok(r, "error", script=False)
    r2 = P.error_page("Не знайдено", "Такого елемента немає.", icon_name="🔍",
                      status=404, ctx={"subject": XSS, "title": XSS, "due": XSS})
    no_xss(text(r2), "error+ctx")
    r3 = P.error_page("Помилка", "Не вдалося отримати файл.", icon_name="⚠️")
    check(r3.status_code == 502 and "Помилка" in text(r3), "502 з текстом")
    return [("error-revoked.html", P.error_page(
        "Посилання вилучено", "Власник деактивував це посилання.",
        icon_name="🔒", status=410)), ("error-media.html", r3)]


def test_interstitial() -> list:
    print("interstitial_page")
    ctx = {"subject": "Веб-дизайн", "title": "Лендінг " + XSS,
           "due": "2026-11-20", "kind": "url"}
    url = 'https://evil.example/path?q="><script>alert(1)</script>'
    r = P.interstitial_page(url, ctx=ctx)
    h = text(r)
    no_xss(h, "interstitial")
    csp_ok(r, "interstitial", script=False)
    check("Ви переходите на зовнішній сайт" in h, "заголовок попередження")
    check("evil.example" in h, "хост показано")
    check('rel="noopener noreferrer nofollow"' in h, "rel на кнопці")
    check("20.11.2026" in h and "Здано через M1 ID" in h, "картка ДЗ з дедлайном")
    good = P.interstitial_page("https://www.youtube.com/watch?v=abc&t=10",
                               ctx={"subject": "Англійська мова",
                                    "title": "Відео-презентація про себе",
                                    "due": "2026-11-14 23:59:00", "kind": "url"})
    check('href="https://www.youtube.com/watch?v=abc&amp;t=10"' in text(good),
          "href з &amp;")
    return [("interstitial.html", good)]


def test_gallery() -> list:
    print("gallery_page")
    items = [{"name": "photo1.jpg", "ext": "jpg"},
             {"name": XSS + ".png", "ext": "png"},
             {"name": "demo.mp4", "ext": "mp4"},
             {"name": "scan1.png", "ext": "png", "zip": "скани" + XSS + ".zip"},
             {"name": "scan2.png", "ext": "png", "zip": "скани" + XSS + ".zip"}]
    r = P.gallery_page(slug="AbCd1234", items=items,
                       ctx={"subject": XSS, "title": "Фото ДЗ", "due": "2026-11-12"})
    h = text(r)
    no_xss(h, "gallery")
    csp_ok(r, "gallery", script=True)
    csp = r.headers["content-security-policy"]
    check("media-src 'self'" in csp and "img-src 'self' data:" in csp, "gallery img/media-src")
    check("/api/v1/files/AbCd1234/media/4" in h, "посилання на /media/{i}")
    check("/api/v1/files/AbCd1234/download" in h and "Скачати" in h, "кнопка Скачати")
    check("З архіву" in h, "група архіву")
    check(h.count('class="tile"') == 5, "5 плиток")
    check(" style=" not in h.replace("<style nonce", ""), "немає style-атрибутів (CSP)")
    nice = P.gallery_page(slug="Gal12345", items=[
        {"name": "1.jpg", "ext": "jpg"}, {"name": "2.jpg", "ext": "jpg"},
        {"name": "відео.mp4", "ext": "mp4"},
        {"name": "крок-1.png", "ext": "png", "zip": "кроки.zip"},
        {"name": "крок-2.png", "ext": "png", "zip": "кроки.zip"}],
        ctx={"subject": "Фізика", "title": "Лабораторна робота №3",
             "due": "2026-11-12 23:59:00"})
    return [("gallery.html", nice)]


def test_file_page() -> list:
    print("file_page")
    r = P.file_page(name=XSS + ".pdf", size=245760,
                    open_url="javascript:alert(1)", download_url="/api/v1/files/x/download",
                    ctx={"title": XSS})
    h = text(r)
    no_xss(h, "file")
    check("Відкрити</a>" not in h, "javascript: open_url відкинуто")
    check("Завантажити" in h and "240 КБ" in h, "кнопка Завантажити + розмір")
    good = P.file_page(name="Курсова_робота.docx", size=1834000,
                       open_url="https://fs.itstep.org/api/v1/files/abc",
                       download_url="https://fs.itstep.org/api/v1/files/abc",
                       ctx={"subject": "Бази даних", "title": "Курсова робота",
                            "due": "2026-12-01"})
    return [("file.html", good)]


def test_markdown() -> None:
    print("markdown_to_safe_html")
    md = P.markdown_to_safe_html
    out = md(XSS)
    check("<script" not in out and "&lt;script&gt;" in out, "сирий HTML екранується")
    out = md("<b>bold</b> **ok**")
    check("&lt;b&gt;" in out and "<strong>ok</strong>" in out, "inline HTML екранується")
    out = md("[клік](javascript:alert(1)) [data](data:text/html,x)")
    check("javascript:" not in out and "<a" not in out and "клік" in out,
          "javascript:/data: посилання відкинуто")
    out = md('[x](https://a.example/"onmouseover="alert(1))')
    check('"onmouseover' not in out and 'onmouseover="' not in out,
          "лапки в URL не ламають атрибут")
    out = md("[сайт](https://example.com/a?b=1&c=2)")
    check('<a href="https://example.com/a?b=1&amp;c=2" target="_blank" '
          'rel="noopener noreferrer nofollow">сайт</a>' in out, "посилання + rel")
    out = md("див. https://example.com/x.")
    check('href="https://example.com/x"' in out and "</a>." in out, "голий URL")
    out = md("![фото](https://img.example/a.png) ![x](javascript:alert(1))")
    check('<img src="https://img.example/a.png" alt="фото"' in out, "зображення https")
    check(out.count("<img") == 1, "javascript: зображення відкинуто")
    out = md("# H1\n## H2\n###### H6")
    check("<h1>H1</h1>" in out and "<h2>H2</h2>" in out and "<h6>H6</h6>" in out,
          "заголовки")
    out = md("*курсив* і **жирний** і ~~закр~~ і `a<b`")
    check("<em>курсив</em>" in out and "<strong>жирний</strong>" in out
          and "<del>закр</del>" in out and "<code>a&lt;b</code>" in out, "інлайн")
    out = md("```python\nprint('<x>')\n**not bold**\n```")
    check('<pre><code class="language-python">' in out and "&lt;x&gt;" in out
          and "<strong>" not in out, "fenced code")
    out = md("- один\n- два\n\n1. перший\n2. другий")
    check("<ul><li>один</li><li>два</li></ul>" in out
          and "<ol><li>перший</li><li>другий</li></ol>" in out, "списки")
    out = md("- [ ] зробити\n- [x] готово")
    check('<li class="task"><input type="checkbox" disabled' in out
          and 'class="task done"' in out and "checked" in out, "чекбокси")
    out = md("> цитата\n> рядок 2")
    check("<blockquote><p>цитата<br>рядок 2</p></blockquote>" in out, "цитата")
    out = md("| A | B | C |\n|:--|:-:|--:|\n| 1 | **2** | 3 |\n| x | y |")
    check("<table>" in out and "<th>A</th>" in out and '<th class="al-c">B</th>' in out
          and '<td class="al-r">3</td>' in out and "<strong>2</strong>" in out,
          "таблиця з вирівнюванням")
    check(out.count("<tr>") == 3, "таблиця: 3 рядки")
    out = md("---")
    check(out == "<hr>", "лінія")
    out = md(r"\*не курсив\*")
    check("<em>" not in out and "*не курсив*" in out, "екранування \\*")
    out = md("файл: file:ABCDEFGHijklmnop і file:ZZZZZZZZZZZZZZZZ",
             resolve_file=lambda t: {"name": "звіт<x>.pdf", "size": 2048,
                                     "url": "https://fs.example/f"}
             if t == "ABCDEFGHijklmnop" else None)
    check('class="fchip"' in out and "звіт&lt;x&gt;.pdf" in out
          and "2,0 КБ" in out, "file:-чип")
    check("файл недоступний" in out, "невідомий file:-токен")
    out = md("![file:ABCDEFGHijklmnop](https://img.example/a.png)",
             resolve_file=lambda t: {"name": 'a"b', "url": "https://x.example"})
    check(out.count('"') % 2 == 0 and 'alt="' in out and "fchip" not in out,
          "чип не потрапляє в alt")
    out = md("\x01" + "0" + "\x01 test")
    check("\x01" not in out, "службові символи вирізано")
    out = md("[**жирне** посилання](https://e.example)")
    check("<strong>жирне</strong> посилання</a>" in out, "форматування в тексті посилання")
    check(md("") == "", "порожній Markdown")


SAMPLE_MD = """## Мета роботи

Реалізувати **REST API** для бібліотеки на *FastAPI* та покрити його тестами.
Документація: https://fastapi.tiangolo.com/

### Хід виконання

1. Створено моделі `Book` та `Author`
2. Додано ендпоінти CRUD
3. Написано тести (`pytest`, 94% покриття)

- [x] Моделі та міграції
- [x] Ендпоінти
- [ ] Деплой на сервер

```python
@app.get("/books/{book_id}")
async def get_book(book_id: int) -> Book:
    return await repo.get(book_id)
```

> Примітка: пагінацію реалізовано через `limit`/`offset`.

| Ендпоінт | Метод | Статус |
|:--|:-:|--:|
| /books | GET | 200 |
| /books | POST | 201 |
| /books/{id} | DELETE | 204 |

Звіт у додатку: file:ABCDEFGHijklmnop

---

~~Стара версія~~ — замінено новою.
"""


def test_note_page() -> list:
    print("note_page")
    files = [{"name": XSS + ".pdf", "size": 1000, "url": "javascript:alert(1)"},
             {"name": "ok.zip", "size": 3 * 1024 * 1024, "url": "https://fs.example/z"}]
    r = P.note_page(link_ctx={"subject": XSS, "title": XSS, "due": "2026-11-12"},
                    title=XSS, body_html=P.markdown_to_safe_html(XSS),
                    files=files, updated_at="2026-11-10T14:05:00")
    h = text(r)
    no_xss(h, "note")
    csp_ok(r, "note", script=False)
    check("Оновлено 10.11.2026 о 14:05" in h, "updated_at")
    check("Вкладення" in h and "3,0 МБ" in h and 'href="https://fs.example/z"' in h,
          "вкладення")
    check(h.count('class="go"') == 1, "javascript: url вкладення без посилання")
    check(".prose table" in h and ".prose pre" in h and ".prose blockquote" in h
          and ".prose img{max-width:100%" in h and "li.task" in h, "типографіка prose")
    check("https:" in r.headers["content-security-policy"], "note: img-src https:")
    r0 = P.note_page(link_ctx={}, title="", body_html="<p>x</p>", files=[],
                     updated_at=None)
    check("Без назви" in text(r0) and "Вкладення" not in text(r0), "мінімальна нотатка")
    sample = P.note_page(
        link_ctx={"subject": "Python", "title": "Практична робота: REST API",
                  "due": "2026-11-15 23:59:00", "kind": "note"},
        title="REST API для бібліотеки",
        body_html=P.markdown_to_safe_html(SAMPLE_MD, resolve_file=lambda t: {
            "name": "Звіт.pdf", "size": 482133, "url": "https://fs.example/r"}),
        files=[{"name": "Звіт.pdf", "size": 482133, "url": "https://fs.example/r"},
               {"name": "screenshot.png", "size": 190000, "url": "https://fs.example/s"},
               {"name": "project.zip", "size": 7340032, "url": "https://fs.example/p"}],
        updated_at="2026-11-10T14:05:00")
    return [("note.html", sample)]


def test_routes() -> None:
    """Через справжні маршрути: галерея, вилучене посилання, зовнішній сайт."""
    print("routes")
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import links as L

    L.init_links_db()
    client = TestClient(app)
    g = L.create_link(kind="file", target_url="https://fs.example/x.zip",
                      homework_id=7, hw_title="Фото " + XSS, hw_subject="Фізика",
                      hw_due="2026-11-12 23:59:00",
                      media=[{"name": "a.png", "ext": "png"},
                             {"name": "b.png", "ext": "png", "zip": "x.zip"}])
    resp = client.get(f"/api/v1/files/{g.slug}", follow_redirects=False)
    check(resp.status_code == 200 and "12.11.2026" in resp.text
          and "Скачати" in resp.text, "route: галерея з контекстом ДЗ")
    no_xss(resp.text, "route gallery")
    u = L.create_link(target_url="https://example.org/page", hw_title="Посилання",
                      hw_subject="Англійська")
    resp = client.get(f"/api/v1/files/{u.slug}", follow_redirects=False)
    check(resp.status_code == 200 and "Ви переходите на зовнішній сайт" in resp.text
          and "example.org" in resp.text and "Англійська" in resp.text,
          "route: interstitial з контекстом")
    db = L.new_session()
    row = db.get(L.M1Link, u.slug)
    row.active = False
    db.commit()
    db.close()
    resp = client.get(f"/api/v1/files/{u.slug}", follow_redirects=False)
    check(resp.status_code == 410 and "Посилання вилучено" in resp.text
          and "Англійська" not in resp.text, "route: вилучене (без контексту ДЗ)")
    resp = client.get(f"/api/v1/files/{g.slug}/media/99")
    check(resp.status_code == 404 and "Не знайдено" in resp.text, "route: media 404")


def main() -> int:
    samples = []
    test_helpers()
    samples += test_error_pages()
    samples += test_interstitial()
    samples += test_gallery()
    samples += test_file_page()
    test_markdown()
    samples += test_note_page()
    test_routes()
    out_dir = os.environ.get("M1PAGES_SAMPLES_DIR")
    if out_dir:
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        for name, resp in samples:
            (d / name).write_bytes(resp.body)
        print("samples →", d)
    if FAILS:
        print(f"smoke_test_m1pages: FAIL ({len(FAILS)})")
        for f in FAILS:
            print("   -", f)
        return 1
    print("smoke_test_m1pages: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

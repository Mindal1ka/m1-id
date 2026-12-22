"""M1 ID backend — нативний лаунчер (заміна start_host_backend.bat і backend\\start.bat).

    python start.py prepare   venv + залежності (pip лише коли змінився requirements.txt);
                              це pre_start для M1 Control
    python start.py [start]   prepare + прод-сервер на M1ID_BIND_HOST:4174 (за замовч. 0.0.0.0)
    python start.py dev       prepare + дев-сервер 127.0.0.1:8080 з --reload,
                              M1ID_DEBUG=1 і M1ID_DEMO_SCHEDULE=1 (демо-розклад — лише дев!)

Запускати можна з будь-якої теки й будь-яким Python 3.11+ (venv створюється ним же).
"""
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
VPY = VENV / "Scripts" / "python.exe" if os.name == "nt" else VENV / "bin" / "python"
REQ = HERE / "requirements.txt"
# хеш requirements.txt, з яким востаннє успішно пройшов pip (живе у venv:
# новий venv = порожній штамп = повне встановлення)
STAMP = VENV / ".m1-requirements.sha256"
PROD_PORT = 4174
DEV_PORT = 8080


def say(msg: str) -> None:
    print(f"[M1 ID] {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def run(argv: list, **kw) -> int:
    return subprocess.run(argv, cwd=HERE, **kw).returncode


def venv_ok() -> bool:
    try:
        return run([str(VPY), "-c", "pass"], capture_output=True) == 0
    except OSError:
        return False


def prepare() -> None:
    # venv, скопійований з іншої машини, мертвий: у Scripts\*.exe зашитий шлях
    # до старого python.exe. Батник його видаляв; тут — відсуваємо вбік
    # (.venv.broken-<час>), щоб нічого не зникало мовчки.
    if VENV.exists() and not venv_ok():
        aside = VENV.with_name(f".venv.broken-{time.strftime('%Y%m%d_%H%M%S')}")
        say(f"broken .venv (moved from another machine?) -> {aside.name}, recreating")
        os.replace(VENV, aside)
    if not VENV.exists():
        say("creating virtual environment...")
        if run([sys.executable, "-m", "venv", str(VENV)]) != 0 or not VPY.exists():
            fail("python -m venv failed")

    # Залежності — БЕЗ --upgrade: версії не мають «плисти» на кожному рестарті.
    want = hashlib.sha256(REQ.read_bytes()).hexdigest()
    have = STAMP.read_text().strip() if STAMP.exists() else ""
    if want != have:
        say("installing dependencies (requirements.txt changed)...")
        if run([str(VPY), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                "-r", str(REQ)]) != 0:
            fail("pip install -r requirements.txt failed")
        STAMP.write_text(want)


def read_domain() -> str:
    """M1ID_DOMAIN з .env (як у батнику), інакше з оточення, інакше m1id.xyz."""
    domain = os.environ.get("M1ID_DOMAIN") or "m1id.xyz"
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            key, sep, val = line.partition("=")
            if sep and not line.lstrip().startswith("#") and key.strip().upper() == "M1ID_DOMAIN":
                domain = val.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", domain):
        fail('M1ID_DOMAIN in .env is invalid: allowed are letters, digits, "." and "-" only')
    return domain


def serve(argv: list, env: dict) -> int:
    """Сервер на передньому плані; Ctrl+C отримує і він сам — чекаємо на його вихід."""
    proc = subprocess.Popen(argv, cwd=HERE, env=env)
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            pass


def server_argv(host: str, port: int, dev: bool) -> list:
    # python -m (а не exe з venv\Scripts): не залежить від зашитих у лаунчери шляхів.
    # Granian (Rust HTTP) на ~15-25% швидший за uvicorn; якщо його нема — fallback на uvicorn.
    has_granian = run([str(VPY), "-c", "import granian"], capture_output=True) == 0
    if has_granian:
        say("HTTP-server: granian")
        argv = [str(VPY), "-m", "granian", "--interface", "asgi", "app.main:app",
                "--host", host, "--port", str(port)]
        return argv + (["--reload", "--reload-paths", "app"] if dev else [])
    say("HTTP-server: uvicorn (granian is not installed)")
    argv = [str(VPY), "-m", "uvicorn", "app.main:app", "--host", host, "--port", str(port)]
    return argv + (["--reload", "--reload-dir", "app", "--reload-delay", "1"] if dev else [])


def start(dev: bool) -> int:
    prepare()
    env = dict(os.environ)
    if dev:
        # дев: link-token, Swagger /docs, гучні попередження + ДЕМО-розклад
        env["M1ID_DEBUG"] = "1"
        env["M1ID_DEMO_SCHEDULE"] = "1"
        host, port = "127.0.0.1", DEV_PORT
        print()
        say(f"Swagger UI:  http://127.0.0.1:{port}/docs")
        say(f"Health:      http://127.0.0.1:{port}/api/health")
        print()
    else:
        domain = read_domain()
        env["M1ID_DOMAIN"] = domain
        # 0.0.0.0 за замовчуванням; якщо Caddy на цій же машині — M1ID_BIND_HOST=127.0.0.1
        host = env.get("M1ID_BIND_HOST") or "0.0.0.0"
        if not re.fullmatch(r"[0-9A-Za-z.:-]+", host):
            fail("M1ID_BIND_HOST is invalid (expected an IP address or host name)")
        # бекенд завжди за Caddy (+ Cloudflare): без цього кожен запит — 127.0.0.1
        # (QR-логін, rate-limit, список сесій). 0 — лише якщо бекенд виставлено напряму.
        env.setdefault("M1ID_TRUSTED_PROXY", "1")
        port = PROD_PORT
        print()
        say(f"backend serving on http://{host}:{port}")
        say(f"api      : https://mapi.{domain}")
        say(f"frontend : https://m.{domain}")
        say(f"docs     : http://127.0.0.1:{port}/docs")
        say(f"health   : http://127.0.0.1:{port}/api/health")
        say("press Ctrl+C to stop")
        print()
    code = serve(server_argv(host, port, dev), env)
    say(f"backend stopped (exit code {code}).")
    return code


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "start"
    if mode == "prepare":
        prepare()
        return 0
    if mode in ("start", "dev"):
        return start(dev=mode == "dev")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())

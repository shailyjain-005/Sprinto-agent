"""Running online (Railway): login, sign-in files, first start, and making sure only one copy is active.

On a laptop nothing changes: no login, only this computer can open the dashboard.

    .venv/bin/python -m scraper.host export    # copy the settings Railway needs to the clipboard (Mac)
    .venv/bin/python -m scraper.host status    # which copy is active: this computer or the online one?
    .venv/bin/python -m scraper.host release   # make this computer the active copy again (stop Railway first)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import os
import sys
import threading
import time
from pathlib import Path

from . import cloud
from . import google as gg
from . import zoho as zz

MIN_PASSWORD = 12
COOKIE = "sprinto_session"
SESSION_DAYS = 7
SIGN_INS = {"GOOGLE_TOKEN_B64": gg.TOKEN_FILE, "ZOHO_TOKEN_B64": zz.TOKEN_FILE}
log = logging.getLogger("scraper")


def hosted() -> bool:
    return bool(os.environ.get("RAILWAY_PROJECT_ID") or os.environ.get("RAILWAY_ENVIRONMENT_NAME"))


# ── start-up ─────────────────────────────────────────────────────────────
def prepare() -> None:
    """Online only: keep the database on the volume and write the Google/Zoho sign-ins from the variables."""
    if not hosted():
        return
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    if volume:
        os.environ.setdefault("DB_PATH", str(Path(volume) / "leads.db"))
    for var, path in SIGN_INS.items():
        value = os.environ.get(var, "").strip()
        if value:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(base64.b64decode(value))
            path.chmod(0o600)


def first_start(db_path: Path, make_schema) -> None:
    """No database yet: rebuild it from Supabase. It is built next to the real file and moved into place only
    when complete, so a failed start can never leave an empty database that then overwrites Supabase."""
    if db_path.exists() or not cloud.enabled():
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name("first-start.db")
    for old in db_path.parent.glob("first-start*"):
        old.unlink()
    make_schema(tmp)
    cloud.restore(tmp)
    os.replace(tmp, db_path)
    for old in db_path.parent.glob("first-start*"):
        old.unlink()
    log.info("First start: database rebuilt from Supabase")


# ── one active copy ──────────────────────────────────────────────────────
ACTIVE = {"known": True, "online_url": None}      # online_url set = the online copy is active, this one rests


def standby() -> bool:
    return ACTIVE["online_url"] is not None


def may_work() -> bool:
    """May this copy answer customers and write to Supabase?"""
    return ACTIVE["known"] and not standby()


def claim(db_path: Path) -> None:
    """The online copy marks itself as the active one. If a laptop was active until now, the database left on
    the volume is out of date: it is set aside first, so first_start() rebuilds it from Supabase."""
    with cloud.connect() as pg:
        if cloud.online_copy(pg) is None and db_path.exists():
            old = db_path.with_name(f"{db_path.stem}.old-{int(time.time())}.db")
            for end in ("-wal", "-shm", ""):          # the main file last: until then nothing is lost
                f = Path(f"{db_path}{end}")
                if f.exists():
                    f.rename(f"{old}{end}")
        pg.execute("CREATE TABLE IF NOT EXISTS agent_host (id INT PRIMARY KEY, url TEXT, since TIMESTAMPTZ DEFAULT now())")
        pg.execute("ALTER TABLE agent_host ENABLE ROW LEVEL SECURITY")
        domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
        pg.execute("INSERT INTO agent_host (id, url) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET url=excluded.url",
                   (f"https://{domain}" if domain else "",))


def check_active() -> None:
    """On a laptop: has the online copy taken over? If Supabase can't be asked, keep the last answer."""
    if hosted() or not cloud.enabled():
        return
    try:
        with cloud.connect() as pg:
            ACTIVE["online_url"] = cloud.online_copy(pg)
        ACTIVE["known"] = True
    except cloud.CloudError as e:
        log.warning("%s", e)


def release() -> None:
    with cloud.connect() as pg:
        pg.execute("DROP TABLE IF EXISTS agent_host")


# ── login ────────────────────────────────────────────────────────────────
_KEYS: dict[str, bytes] = {}
_FAILS: dict[str, list[float]] = {}
_FAIL_LOCK = threading.Lock()


def password() -> str:
    return os.environ.get("APP_PASSWORD", "").strip()


def needs_login() -> bool:
    """LOGIN=off opens the dashboard to anyone with the link, who can then read everything and send emails.
    It has to be set on purpose: a missing password alone never opens the site."""
    if os.environ.get("LOGIN", "").strip().lower() == "off":
        return False
    return hosted() or bool(password())


def misconfigured() -> bool:
    return needs_login() and len(password()) < MIN_PASSWORD


def _key() -> bytes:
    p = password()
    if p not in _KEYS:
        _KEYS.clear()
        _KEYS[p] = hashlib.scrypt(p.encode(), salt=b"sprinto-session", n=2 ** 14, r=8, p=1)
    return _KEYS[p]


def _sign(until: str) -> str:
    return hmac.new(_key(), until.encode(), hashlib.sha256).hexdigest()


def new_cookie() -> str:
    until = str(int(time.time()) + SESSION_DAYS * 86400)
    return (f"{COOKIE}={until}.{_sign(until)}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Strict"
            + ("; Secure" if hosted() else ""))


def logged_in(cookie_header: str) -> bool:
    if misconfigured():
        return False
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        until, _, sig = value.partition(".")
        if name == COOKIE and until.isascii() and until.isdigit() and sig.isascii():
            if hmac.compare_digest(sig, _sign(until)) and int(until) > time.time():
                return True
    return False


def try_password(given: str, who: str) -> str:
    """'' when right, otherwise the message to show. 8 wrong tries per address = 15 minutes' wait."""
    now = time.time()
    with _FAIL_LOCK:
        for k in [k for k, v in _FAILS.items() if v[-1] < now - 900]:
            del _FAILS[k]
        if len(_FAILS.get(who, [])) >= 8:
            return "Too many wrong tries. Wait 15 minutes and try again."
        if not misconfigured() and hmac.compare_digest(given.strip().encode(), password().encode()):
            _FAILS.pop(who, None)
            return ""
        _FAILS.setdefault(who, []).append(now)
    time.sleep(1)
    return "Wrong password."


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sprinto Assistant</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f6f9;color:#1c1c24;
font:15px/1.5 -apple-system,"Segoe UI",Inter,sans-serif}main{background:#fff;border:1px solid #e6e6ee;border-radius:16px;padding:28px;
width:min(340px,calc(100vw - 80px));box-shadow:0 10px 30px rgba(30,30,60,.08)}h1{font-size:20px;margin:0 0 4px}p{margin:0 0 16px;color:#6b6b7b}
label{font-weight:600;font-size:13px}input{width:100%%;box-sizing:border-box;font:inherit;padding:10px 12px;border:1px solid #d9d9e3;
border-radius:10px;margin:6px 0 12px}button,a.b{display:block;width:100%%;box-sizing:border-box;text-align:center;text-decoration:none;border:0;
border-radius:10px;padding:11px;background:#5b4fe0;color:#fff;font:inherit;font-weight:600;cursor:pointer}.e{color:#c4332f;margin:0 0 10px}
</style></head><body><main><h1>%s</h1>%s</main></body></html>"""


def page(title: str, inner: str) -> bytes:
    return (_PAGE % (html.escape(title), inner)).encode()


def login_page(error: str = "") -> bytes:
    return page("Sprinto Assistant", "<p>Log in to open the dashboard.</p>"
                + (f'<div class="e" role="alert">{html.escape(error)}</div>' if error else "")
                + '<form method="post" action="/login"><label for="p">Password</label>'
                  '<input id="p" name="password" type="password" autocomplete="current-password" autofocus required>'
                  "<button>Log in</button></form>")


def setup_page() -> bytes:
    return page("Almost ready", f"<p>Add a variable named <b>APP_PASSWORD</b> ({MIN_PASSWORD} characters or more) "
                                "in Railway, then redeploy. The dashboard stays closed until then.</p>")


def standby_page() -> bytes:
    url = ACTIVE["online_url"] or ""
    link = f'<a class="b" href="{html.escape(url)}">Open the online dashboard</a>' if url.startswith("https://") else ""
    return page("The agent runs online now", "<p>This computer is resting, so customers never get two replies.</p>" + link)


# ── commands ─────────────────────────────────────────────────────────────
EXPORT = ["GEMINI_API_KEY", "GEMINI_MODEL", "HUNTER_API_KEY", "TEST_RECIPIENT", "ALLOWED_RECIPIENTS", "SENDER_EMAIL",
          "SENDER_NAME", "RESEND_API_KEY", "RESEND_FROM", "DATABASE_URL"]


def export_text(app_password: str) -> tuple[str, list[str]]:
    values = {k: os.environ.get(k, "").strip() for k in EXPORT}
    values |= {var: base64.b64encode(p.read_bytes()).decode() for var, p in SIGN_INS.items() if p.exists()}
    values["APP_PASSWORD"] = app_password
    values = {k: v for k, v in values.items() if v}
    return "\n".join(f'{k}="{v}"' for k, v in values.items()) + "\n", list(values)


def main(argv: list[str]) -> int:
    import getpass
    import subprocess
    from .config import load_env
    load_env()
    cmd = (argv or [""])[0]
    try:
        if cmd == "export":
            print(f"Choose a password for the online dashboard ({MIN_PASSWORD}+ characters, letters and numbers).")
            p = getpass.getpass("Password (hidden while you type): ").strip()
            if len(p) < MIN_PASSWORD or not p.isalnum() or not p.isascii():
                print(f"Use only letters and numbers, {MIN_PASSWORD} or more. Nothing was copied."); return 1
            if getpass.getpass("Type it once more: ").strip() != p:
                print("The two did not match. Nothing was copied."); return 1
            text, names = export_text(p)
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
            print("Copied to the clipboard:", ", ".join(names))
            print("Paste it in Railway > Variables > Raw Editor. It contains your keys: do not paste it anywhere else.")
        elif cmd == "status":
            with cloud.connect() as pg:
                url = cloud.online_copy(pg)
            print("Active copy: this computer" if url is None else f"Active copy: online {url}")
        elif cmd == "release":
            release()
            print("This computer is the active copy again. Get the latest data first: python -m scraper.cloud restore")
        else:
            print(__doc__); return 2
    except cloud.CloudError as e:
        print(e); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

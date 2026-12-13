"""
crash_share.py — Send crash reports to Player Hub, only when the owner opts in.

"Share crash reports with the hub" (sync.share_crash_reports, off by default,
changeable only on the bot's own computer) makes crash_report.capture() also
queue a cleaned copy of each report for the hub: error, traceback frames, bot
version, what the bot was doing, the page path (no query string) and its last
log lines. No page HTML or screenshot is sent.

Everything is scrubbed before it is written to the outbox: the game email,
password, PIN, UI passwords and hub API key from .env/config, the character's
own name, emails, cookies, bearer tokens, key=value secrets and the user's home
folder in file paths.

Reports wait in logs/crash_outbox/ (at most OUTBOX_MAX), so a crash that kills
the bot is still sent after it restarts. A background thread posts them to
POST /api/crash/report with the bot's sync API key and backs off when the hub
can't be reached. Turning the setting off drops anything still queued.

Never raises into the caller: diagnostics must not make a bad situation worse.
"""

import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from datetime import datetime

import paths

OUTBOX_DIR = os.path.join(paths.data_dir(), "logs", "crash_outbox")
OUTBOX_MAX = 50
BATCH = 20
LOG_LINES = 40
IDLE_WAIT = 60.0
MAX_BACKOFF = 30 * 60.0

_lock = threading.Lock()
_wake = threading.Event()
_started = False
_status = {"sent": 0, "last_sent_at": "", "error": ""}

_THIRD_PARTY = {"patchright", "playwright", "flask", "werkzeug", "jinja2", "urllib3", "requests",
                "bs4", "lxml", "greenlet", "websocket", "PyInstaller", "pyimod02_importers",
                "pyimod03_ctypes", "_pyi_rth_utils", "certifi", "charset_normalizer", "idna",
                "markupsafe", "itsdangerous", "click", "blinker", "dotenv", "PIL"}

_SCRUB = [
    (re.compile(r"(?i)\b(authorization|cookie|set-cookie)\s*[:=]\s*[^\n]+"), r"\1: [scrubbed]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [scrubbed]"),
    (re.compile(r"(?i)\b(pass(word|wd)?|pwd|pin|api[_-]?key|token|secret|session(id)?|aspsessionid\w*)"
                r"(['\"]?\s*[:=]\s*)(['\"]?)[^\s'\",;&]+"), r"\1\4\5[scrubbed]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[email]"),
    (re.compile(r"(?i)discord(app)?\.com/api/webhooks/\S+"), "discord.com/api/webhooks/[scrubbed]"),
    (re.compile(r"\b[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}\b"), "[token]"),
]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _sync_cfg() -> dict:
    try:
        import config as cfg
        return cfg.load().get("sync", {}) or {}
    except Exception:
        return {}


def hub() -> "tuple[str, str] | None":
    """(server_url, api_key) when sharing is on and the hub is set up, else None."""
    sc = _sync_cfg()
    if not sc.get("share_crash_reports", False):
        return None
    url = (sc.get("server_url") or "").strip().rstrip("/")
    key = (sc.get("api_key") or "").strip()
    if not url or not key:
        return None
    try:
        import remote_control
        if not remote_control.url_allowed(url):
            return None
    except Exception:
        return None
    return url, key


def status() -> dict:
    with _lock:
        out = dict(_status)
    out["enabled"] = bool(_sync_cfg().get("share_crash_reports", False))
    out["queued"] = len(_outbox())
    return out


# ---------------------------------------------------------------------------
# Scrubbing
# ---------------------------------------------------------------------------

def _secrets() -> list:
    """Exact values that must never leave the bot, longest first."""
    vals = []
    try:
        import config as cfg
        for k in ("MM_EMAIL", "MM_PASSWORD", "UI_PIN", "UI_REMOTE_PASSWORD", "UI_SECRET_KEY"):
            vals.append(cfg.get_env_var(k, ""))
    except Exception:
        pass
    sc = _sync_cfg()
    vals.append(sc.get("api_key", ""))
    try:
        import config as cfg
        wm = cfg.load().get("war_mode", {}) or {}
        vals.append(wm.get("discord_webhook_url", ""))
    except Exception:
        pass
    # Short values (e.g. a 4-digit PIN) would blank out unrelated numbers; the
    # key=value rules still catch them where they're labelled.
    return sorted({v.strip() for v in vals if v and len(v.strip()) >= 6}, key=len, reverse=True)


def _paths_to_hide() -> list:
    out = []
    for p in (paths.resource_dir(), paths.data_dir(), os.path.expanduser("~")):
        if p and len(p) > 3:
            out += [p, p.replace("\\", "/")]
    return sorted(set(out), key=len, reverse=True)


class Scrubber:
    def __init__(self, own_name: str = ""):
        self.secrets = _secrets()
        self.paths = _paths_to_hide()
        self.own_name = (own_name or "").strip()

    def __call__(self, text) -> str:
        s = "" if text is None else str(text)
        for v in self.secrets:
            s = s.replace(v, "[scrubbed]")
        for p in self.paths:
            s = s.replace(p, "~")
        for rx, rep in _SCRUB:
            s = rx.sub(rep, s)
        if len(self.own_name) >= 3:
            s = re.sub(r"\b" + re.escape(self.own_name) + r"\b", "[me]", s)
        return s


# ---------------------------------------------------------------------------
# Building a report
# ---------------------------------------------------------------------------

def _frame_info(filename: str) -> "tuple[str, bool]":
    """(short file name, is it the bot's own code)."""
    f = (filename or "?").replace("\\", "/")
    src = paths.resource_dir().replace("\\", "/").rstrip("/") + "/"
    for marker in ("/site-packages/", "/dist-packages/"):
        if marker in f:
            return f.split(marker, 1)[1], False
    if f.startswith(src):
        rel = f[len(src):]
        return rel, rel.split("/", 1)[0] not in _THIRD_PARTY
    if os.path.isabs(filename or "") or re.match(r"^[A-Za-z]:/", f):
        # Absolute path outside the bot's folder: the standard library or another install.
        parts = f.split("/")
        return "/".join(parts[-2:]), False
    # Frozen (PyInstaller) builds use paths relative to the bundle.
    top = f.split("/", 1)[0]
    mod = top[:-3] if top.endswith(".py") else top
    stdlib = getattr(sys, "stdlib_module_names", ())
    own = not f.startswith("<") and mod not in _THIRD_PARTY and mod not in stdlib
    return f, own


def _frames(error, scrub) -> list:
    tb = getattr(error, "__traceback__", None)
    if tb is None:
        return []
    out = []
    for fs in traceback.extract_tb(tb)[-60:]:
        name, own = _frame_info(fs.filename)
        out.append({"file": name, "func": fs.name, "line": fs.lineno or 0,
                    "code": scrub((fs.line or "")[:300]), "own": own})
    return out


def _page_path(url: str) -> str:
    u = (url or "").split("#", 1)[0].split("?", 1)[0]
    m = re.match(r"^[a-z]+://[^/]+(/.*)?$", u)
    return (m.group(1) or "/") if m else u


def build(kind: str, error, state=None, action: str = "", extra: "dict | None" = None) -> dict:
    own = getattr(state, "own_name", "") if state is not None else ""
    scrub = Scrubber(own)
    if isinstance(error, BaseException):
        exc_type = type(error).__name__
        message = str(error)
        tb_text = "".join(traceback.format_exception(type(error), error, error.__traceback__)) \
            if error.__traceback__ is not None else f"{exc_type}: {message}"
    else:
        exc_type, message, tb_text = "Error", str(error), str(error)
    ctx = {"action": action or ""}
    for k, v in (extra or {}).items():
        ctx[k] = v
    if state is not None:
        ctx.update({
            "task": getattr(state, "current_task", "") or "",
            "logged_in": bool(getattr(state, "logged_in", False)),
            "page": _page_path(getattr(state, "current_url", "")),
            "in_jail": bool(getattr(state, "in_jail", False)),
            "in_hospital": bool(getattr(state, "in_hospital", False)),
        })
    if "page" in ctx:
        ctx["page"] = _page_path(ctx["page"])
    log = list(getattr(state, "log", [])[-LOG_LINES:]) if state is not None else []
    try:
        import remote_control
        version = remote_control._version()
    except Exception:
        version = ""

    def clean(v):
        if isinstance(v, str):
            return scrub(v)[:2000]
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v][:50]
        if isinstance(v, dict):
            return {str(k): clean(x) for k, x in v.items()}
        return v

    return {
        "uid": uuid.uuid4().hex,
        "kind": kind,
        "occurred_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": version,
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "exc_type": exc_type,
        "message": scrub(message)[:4000],
        "frames": _frames(error, scrub),
        "traceback": scrub(tb_text)[-30000:],
        "context": clean(ctx),
        "log": [scrub(x)[:500] for x in log],
    }


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------

def _outbox() -> list:
    try:
        return sorted(n for n in os.listdir(OUTBOX_DIR) if n.endswith(".json"))
    except OSError:
        return []


def _clear_outbox():
    for n in _outbox():
        try:
            os.remove(os.path.join(OUTBOX_DIR, n))
        except OSError:
            pass


def queue(kind: str, error, state=None, action: str = "", extra: "dict | None" = None) -> bool:
    """Queue a report for the hub if the owner opted in. True if queued."""
    try:
        if not hub():
            return False
        rep = build(kind, error, state, action, extra)
        os.makedirs(OUTBOX_DIR, exist_ok=True)
        name = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{rep['uid'][:8]}.json"
        tmp = os.path.join(OUTBOX_DIR, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(OUTBOX_DIR, name))
        for old in _outbox()[:-OUTBOX_MAX]:
            try:
                os.remove(os.path.join(OUTBOX_DIR, old))
            except OSError:
                pass
        _wake.set()
        return True
    except Exception as e:
        print(f"[crash_share] Could not queue report: {e}")
        return False


def _post(url: str, key: str, reports: list) -> dict:
    req = urllib.request.Request(
        url + "/api/crash/report", data=json.dumps({"reports": reports}).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read() or b"{}")


def send_now() -> int:
    """Send what's queued (one batch). Returns how many were delivered."""
    h = hub()
    if not h:
        if not _sync_cfg().get("share_crash_reports", False):
            _clear_outbox()        # opted out: nothing queued may leave later
        return 0
    names = _outbox()[:BATCH]
    if not names:
        return 0
    reports, ok_names = [], []
    for n in names:
        p = os.path.join(OUTBOX_DIR, n)
        try:
            with open(p, encoding="utf-8") as f:
                reports.append(json.load(f))
            ok_names.append(n)
        except (OSError, ValueError):
            try:
                os.remove(p)       # unreadable: drop it rather than retry forever
            except OSError:
                pass
    if not reports:
        return 0
    _post(h[0], h[1], reports)
    for n in ok_names:
        try:
            os.remove(os.path.join(OUTBOX_DIR, n))
        except OSError:
            pass
    with _lock:
        _status["sent"] += len(ok_names)
        _status["last_sent_at"] = datetime.now().isoformat(timespec="seconds")
        _status["error"] = ""
    return len(ok_names)


def _worker():
    backoff = 0.0
    while True:
        _wake.wait(backoff or IDLE_WAIT)
        _wake.clear()
        try:
            while send_now() >= BATCH:
                pass
            backoff = 0.0
        except Exception as e:
            try:
                import hub_errors
                msg = hub_errors.describe(e, (hub() or ("", ""))[0])
            except Exception:
                msg = str(e)
            with _lock:
                _status["error"] = msg
            backoff = min(MAX_BACKOFF, max(60.0, backoff * 2))


def _thread_hook(args):
    """Uncaught exceptions in background threads become crash reports too."""
    try:
        if args.exc_type is not SystemExit and args.exc_value is not None:
            import crash_report
            name = getattr(args.thread, "name", "?")
            crash_report.capture("thread_error", args.exc_value, None, f"thread {name}", with_page=False)
    except Exception:
        pass
    _prev_hook(args)


_prev_hook = threading.excepthook


def start():
    """Start the sender thread and the thread-exception hook (idempotent)."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.excepthook = _thread_hook
    threading.Thread(target=_worker, name="crash-share", daemon=True).start()


def nudge():
    _wake.set()

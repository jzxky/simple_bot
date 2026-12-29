"""
Patchright browser singleton. All bot tasks share one browser page.

Uses a persistent profile so Cloudflare trusts the session over time.
"""

import json
import os
import threading
import time
from contextlib import contextmanager
import paths
from patchright.sync_api import sync_playwright, Page, BrowserContext

PROFILE_DIR = os.path.join(paths.data_dir(), ".browser_profile")
CF_TIMEOUT = 20000

_playwright = None
_context: BrowserContext = None
_page: Page = None
# Optional override so code written against page()/navigate()/current_url()
# can be pointed at a second tab (e.g. the aggravated-crimes tab) without
# threading a `page` argument through every call site. Set via use_page().
# Thread-local so the side-browser worker thread (side_browser.py) can point
# page() at its own tab without redirecting the main thread's navigations.
_local = threading.local()
_main_thread: "threading.Thread | None" = None
# PID of the main browser's patchright driver (node). Chrome runs as its child,
# so killing this process tree always reaches the bot's own Chrome.
_driver_pid: "int | None" = None

_NAV_FAIL_THRESHOLD = 3
_nav_fail_count = 0
_started_at: float = 0.0


def _clear_window_placement(profile_dir: str):
    """Remove saved window bounds from Chrome profile so --start-maximized takes effect."""
    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
    if not os.path.exists(prefs_path):
        return
    try:
        with open(prefs_path, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        if prefs.get("browser", {}).pop("window_placement", None) is not None:
            with open(prefs_path, "w", encoding="utf-8") as f:
                json.dump(prefs, f)
    except Exception:
        pass


def _set_profile_prefs(profile_dir: str):
    """Turn off notification prompts and the save-password bubble in the
    profile itself, instead of with command-line flags (extra flags make
    Chrome look automated to Cloudflare)."""
    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
    try:
        prefs = {}
        if os.path.exists(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = json.load(f)
        before = json.dumps(prefs, sort_keys=True)
        profile = prefs.setdefault("profile", {})
        profile.setdefault("default_content_setting_values", {})["notifications"] = 2
        profile["password_manager_enabled"] = False
        prefs["credentials_enable_service"] = False
        if json.dumps(prefs, sort_keys=True) != before:
            os.makedirs(os.path.dirname(prefs_path), exist_ok=True)
            with open(prefs_path, "w", encoding="utf-8") as f:
                json.dump(prefs, f)
    except Exception:
        pass


def _launch_options(headless: bool) -> "tuple[dict, dict]":
    """(launch options, context options) shared by every browser the bot opens.

    Keep this an ordinary Chrome launch: the game's .com domain is behind
    Cloudflare, and patchright only stays undetected with real Chrome, its own
    default flags, no viewport and no custom headers or user agent. Do not add
    command-line flags, ignore_default_args, timezone/locale overrides or a
    user_agent here without checking them against Cloudflare first."""
    launch = {
        "channel": "chrome",
        "headless": headless,
        # Without this Playwright adds --no-sandbox, itself a giveaway flag.
        "chromium_sandbox": True,
        "args": ["--start-maximized"] if not headless else [],
    }
    if headless:
        ctx = {"viewport": {"width": 1920, "height": 1080}}
    else:
        ctx = {"no_viewport": True}
    return launch, ctx


def launch_context(pw, profile_dir: str, headless: bool = False) -> BrowserContext:
    """Launch the main browser: a persistent Chrome context on `profile_dir`
    with the bot's standard settings."""
    os.makedirs(profile_dir, exist_ok=True)
    _clear_window_placement(profile_dir)
    _set_profile_prefs(profile_dir)
    launch, ctx = _launch_options(headless)
    return pw.chromium.launch_persistent_context(profile_dir, **launch, **ctx)


def launch_ephemeral_context(pw, headless: bool = False):
    """Launch a Chrome with a throwaway profile that leaves nothing on disk,
    for the side browsers (they borrow the main browser's cookies, so they
    have nothing worth keeping). Returns (browser, context); close both."""
    launch, ctx = _launch_options(headless)
    br = pw.chromium.launch(**launch)
    try:
        return br, br.new_context(**ctx)
    except Exception:
        try:
            br.close()
        except Exception:
            pass
        raise


def start(headless: bool = False):
    global _playwright, _context, _page, _main_thread, _started_at, _driver_pid
    _main_thread = threading.current_thread()
    cm = sync_playwright()
    try:
        _playwright = cm.start()
    except Exception as e:
        hint = driver_start_hint()
        if hint:
            raise RuntimeError(f"{e}. {hint}") from e
        raise
    _driver_pid = _driver_pid_of(cm)
    _context = launch_context(_playwright, PROFILE_DIR, headless)
    _page = _context.pages[0] if _context.pages else _context.new_page()
    _prepare_page(_page)
    _context.on("page", _prepare_page)
    global _nav_fail_count
    _nav_fail_count = 0
    _started_at = time.monotonic()
    print("[browser] Browser launched.")


# Windows NTSTATUS a program exits with when it can't even start
# (STATUS_DLL_INIT_FAILED, shown as "0xc0000142" in an error popup).
_WIN_DLL_INIT_FAILED = 0xC0000142


def driver_start_hint() -> str:
    """When patchright's driver didn't start, run its node.exe on its own to
    find out why. Returns a plain-English hint for the log, or "" when node
    starts fine (the problem is somewhere else) or can't be checked.

    On Windows a driver that dies at once only shows up as
    "[WinError 233] No process is on the other end of the pipe", which says
    nothing about the cause."""
    import subprocess
    import sys
    try:
        from patchright._impl._driver import compute_driver_executable
        node = compute_driver_executable()[0]
    except Exception:
        return ""
    if not os.path.exists(node):
        return f"The browser driver is missing ({node}). Reinstall the bot."
    try:
        r = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return f"The browser driver (node) could not be run: {str(e).splitlines()[0][:150]}"
    if r.returncode == 0:
        return ""
    code = r.returncode & 0xFFFFFFFF
    if sys.platform == "win32" and code == _WIN_DLL_INIT_FAILED:
        return ("Windows refused to start the browser driver (node.exe error 0xc0000142, "
                "the same error git.exe can show). This is Windows, not the bot: other "
                "programs started in the background fail the same way. Usual causes are "
                "antivirus blocking node.exe, the bot being started without a normal "
                "desktop (Task Scheduler, a service or SSH), or Windows running out of "
                "desktop memory with many programs open. Start the bot by double-clicking "
                "it while logged in, and allow node.exe in your antivirus")
    return f"The browser driver (node) exits with code 0x{code:08x} when run on its own"


def _driver_pid_of(cm) -> "int | None":
    """PID of the node driver a sync_playwright() context manager started
    (private patchright internals, so None when they change)."""
    try:
        return int(cm._connection._transport._proc.pid)
    except Exception:
        return None


# page.content() raises "Unable to retrieve content because the page is
# navigating and changing the content" when a redirect or a late script
# navigation is still running. That is transient: wait for the new page and
# read it again.
_CONTENT_RETRIES = 3


def _content_with_retry(pg: Page, orig):
    for attempt in range(_CONTENT_RETRIES):
        try:
            html = orig()
            beat()
            return html
        except Exception as e:
            if attempt == _CONTENT_RETRIES - 1 or "is navigating" not in str(e):
                raise
            try:
                pg.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                time.sleep(0.5)


def _patch_content(pg: Page):
    """Make pg.content() retry while the page is mid-navigation, for every
    caller (there are 100+ direct pg.content() calls)."""
    if getattr(pg, "_bot_content_patched", False):
        return
    orig = pg.content
    try:
        pg.content = lambda: _content_with_retry(pg, orig)
        pg._bot_content_patched = True
    except Exception:
        pass


def _prepare_page(pg: Page):
    _patch_content(pg)
    _watch_crashes(pg)
    watch_dead_page(pg)
    watch_cloudflare(pg)


# Cloudflare marks a challenge page with the response header
# "cf-mitigated: challenge". Every page (main browser and side windows)
# records one, so the bot loop can pause even when a side window hit it.
_cf_seen_url = ""
_cf_lock = threading.Lock()


def watch_cloudflare(pg: Page):
    """Flag a Cloudflare challenge served to any page load in pg."""
    if getattr(pg, "_bot_cf_watched", False):
        return

    def on_response(resp):
        global _cf_seen_url
        try:
            if resp.request.resource_type != "document":
                return
            if (resp.headers.get("cf-mitigated") or "").lower() != "challenge":
                return
            with _cf_lock:
                _cf_seen_url = resp.url
        except Exception:
            pass

    try:
        pg.on("response", on_response)
        pg._bot_cf_watched = True
    except Exception:
        pass


def take_cloudflare_seen() -> str:
    """URL of a Cloudflare challenge some page got since the last call ("" if none)."""
    global _cf_seen_url
    with _cf_lock:
        url, _cf_seen_url = _cf_seen_url, ""
    return url


# The game sends a dead character to /dead.asp on any page load. Every page
# (main browser and side tabs) records that the moment it happens, so the bot
# loop can notify and pause even if the action that hit it moved on.
_dead_url = ""
_dead_lock = threading.Lock()


def _is_dead_url(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        return urlparse(url or "").path.lower().rstrip("/").endswith("/dead.asp")
    except Exception:
        return False


def watch_dead_page(pg: Page):
    """Flag a navigation of pg's main frame to dead.asp."""
    if getattr(pg, "_bot_dead_watched", False):
        return

    def on_nav(frame):
        try:
            if frame != pg.main_frame:
                return
            url = frame.url
        except Exception:
            return
        if _is_dead_url(url):
            global _dead_url
            with _dead_lock:
                if not _dead_url:
                    print(f"[browser] Landed on {url} — character is dead.")
                _dead_url = url
    try:
        pg.on("framenavigated", on_nav)
        pg._bot_dead_watched = True
    except Exception:
        pass


def dead_page_seen() -> str:
    """URL of the dead.asp page a tab landed on since the last clear, or ""."""
    with _dead_lock:
        return _dead_url


def clear_dead_page():
    global _dead_url
    with _dead_lock:
        _dead_url = ""


def _watch_crashes(pg: Page):
    """Record renderer crashes the moment they happen (with the page's URL),
    so crash reports show which page took the tab down."""
    def on_crash(p):
        try:
            url = p.url
        except Exception:
            url = "?"
        print(f"[browser] Tab crashed on {url}")
        try:
            import crash_report
            crash_report.note_tab_crash(url)
        except Exception:
            pass
    try:
        pg.on("crash", on_crash)
    except Exception:
        pass


def stop():
    """Tear the browser down. Each step is isolated so a dead driver (where
    closing the page/context raises) still lets us stop playwright itself —
    otherwise the node driver process leaks and the next start() piles another
    one on top."""
    global _playwright, _context, _page
    for label, fn in (
        ("page.close", lambda: _page and _page.close()),
        ("context.close", lambda: _context and _context.close()),
        ("playwright.stop", lambda: _playwright and _playwright.stop()),
    ):
        try:
            fn()
        except Exception as e:
            print(f"[browser] Error during stop ({label}): {e}")
    _page = _context = _playwright = None
    print("[browser] Browser stopped.")


# ---------------------------------------------------------------------------
# Restart with crash-loop protection
# ---------------------------------------------------------------------------

# Two restarts closer together than this count as one crash streak.
_RESTART_STREAK_WINDOW = 180.0
_RESTART_BACKOFF_BASE = 30.0
_RESTART_BACKOFF_MAX = 600.0
_last_restart_at: float = 0.0
_restart_streak = 0

# Disposable Chrome caches inside the profile. A corrupt cache or a bloated
# GPU/code cache can make every fresh renderer crash on its first page load,
# so they are cleared once the browser keeps dying right after a restart.
# Cookies, Local Storage and the rest of the profile are left alone.
_CACHE_DIRS = (
    "Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache",
    "DawnWebGPUCache", "GrShaderCache", "GraphiteDawnCache", "ShaderCache",
    os.path.join("Service Worker", "CacheStorage"),
    os.path.join("Service Worker", "ScriptCache"),
)


def _clear_profile_caches(profile_dir: str) -> int:
    import shutil
    removed = 0
    for base in (profile_dir, os.path.join(profile_dir, "Default")):
        for name in _CACHE_DIRS:
            path = os.path.join(base, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
    return removed


def restart_streak() -> int:
    """How many restarts in a row came close together (1 = an isolated one)."""
    return _restart_streak


def restart(headless: bool, log, wait=None) -> bool:
    """Tear the main browser down and relaunch it, without spinning when the
    browser keeps dying straight after a restart (e.g. the machine is out of
    memory: ERR_INSUFFICIENT_RESOURCES / "Page crashed" on every new page).

    A first restart happens right away. If the browser dies again within a
    few minutes of the last restart, this:
      - closes the side browsers (snipe / crime / drug windows) to free memory,
      - clears Chrome's disposable caches in the profile,
      - waits before relaunching, doubling the wait each time (30s, 60s, ...
        up to 10 min).

    `log` is called with progress messages. `wait(seconds)` is used for the
    backoff and should return True when the bot is stopping (e.g. an Event's
    wait); the restart is then abandoned. Returns True if the browser came up."""
    global _last_restart_at, _restart_streak
    now = time.monotonic()
    if _last_restart_at and now - _last_restart_at < _RESTART_STREAK_WINDOW:
        _restart_streak += 1
    else:
        _restart_streak = 1

    stop()
    if _restart_streak >= 2:
        delay = min(_RESTART_BACKOFF_BASE * (2 ** (_restart_streak - 2)), _RESTART_BACKOFF_MAX)
        try:
            import side_browser
            side_browser.shutdown()
        except Exception as e:
            print(f"[browser] Error shutting down side browsers: {e}")
        cleared = _clear_profile_caches(PROFILE_DIR)
        import crash_report
        log(f"Browser crashed again shortly after a restart ({_restart_streak} in a row) — "
            f"closed side windows{', cleared browser cache' if cleared else ''}, "
            f"waiting {int(delay)}s before relaunching. ({crash_report.resource_summary()})")
        if wait is not None:
            if wait(delay):
                return False
        else:
            time.sleep(delay)
    else:
        # Give the old Chrome processes a moment to exit and release the profile.
        time.sleep(2)

    try:
        start(headless=headless)
    except Exception as e:
        log(f"Browser restart failed: {e}")
        try:
            import crash_report
            crash_report.capture("restart_failed", e, with_page=False)
        except Exception:
            pass
        return False
    finally:
        # Measured from when the browser came back, so a long backoff wait
        # doesn't make the next quick crash look like a fresh, isolated one.
        _last_restart_at = time.monotonic()
    log("Browser restarted — will re-login on next tick.")
    return True


# Substrings that mean the browser, its page, or the patchright driver process
# is gone and nothing short of a full restart will recover it.
BROWSER_LOST_MARKERS = (
    "Connection closed while reading from the driver",
    "Target page, context or browser has been closed",
    "Browser has been closed",
    "Page crashed",
    "Target crashed",
    "has been closed",
    "ERR_INSUFFICIENT_RESOURCES",
    # patchright's own link to Chrome is broken: its event loop on the bot
    # thread is gone, so every later call fails the same way (seen as
    # ": no running event loop" on every action, forever). Only a fresh
    # browser (new driver + loop) recovers.
    "no running event loop",
    "Event loop is closed",
    "Playwright connection closed",
)


# ---------------------------------------------------------------------------
# Stuck-call watchdog support. Some patchright calls (page.content(),
# evaluate(), cookies()) have no timeout, so a Chrome that stops answering
# can hold the bot thread forever. The bot thread calls beat() whenever it
# gets something back from Chrome; bot.py's watchdog kills the main Chrome
# when the thread has sat inside one browser call far too long, which makes
# that call fail with "browser has been closed" and the usual restart runs.
# ---------------------------------------------------------------------------

_heartbeat = time.monotonic()


def beat():
    global _heartbeat
    if _on_main_thread():
        _heartbeat = time.monotonic()


def beat_from_watchdog():
    """Give the restart that follows a kill time before the next check."""
    global _heartbeat
    _heartbeat = time.monotonic()


def since_heartbeat() -> float:
    return time.monotonic() - _heartbeat


def bot_thread_in_browser_call() -> bool:
    """True when the bot thread is waiting on Chrome right now (patchright's
    sync API parks the caller and runs its event loop on the same thread)."""
    import sys
    t = _main_thread
    frame = sys._current_frames().get(t.ident) if t is not None and t.is_alive() else None
    while frame is not None:
        name = frame.f_code.co_filename.replace("\\", "/")
        if "/patchright/" in name or "/asyncio/" in name:
            return True
        frame = frame.f_back
    return False


def _chrome_main_pids(profile_dir: str) -> "list[int]":
    """PIDs of the top Chrome process(es) running on `profile_dir`."""
    import subprocess
    import sys
    # Both spellings: on macOS a folder can be reached through a symlink
    # (/var -> /private/var) and Chrome may report either one.
    wants = {os.path.normcase(os.path.abspath(profile_dir)),
             os.path.normcase(os.path.realpath(profile_dir))}
    rows = []
    if sys.platform == "win32":
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
             "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        rows = [line.split("\t", 1) for line in out.splitlines() if "\t" in line]
    else:
        out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True,
                             text=True, timeout=10).stdout
        rows = [line.strip().split(None, 1) for line in out.splitlines() if line.strip()]
    pids = []
    for row in rows:
        if len(row) != 2 or not row[0].strip().isdigit():
            continue
        cmd = os.path.normcase(row[1])
        # normcase leaves case alone off Windows, and macOS Chrome is
        # ".../Google Chrome.app/Contents/MacOS/Google Chrome": compare lowercased.
        # -ww above stops macOS ps cutting the long command line short.
        if any(w in cmd for w in wants) and "--type=" not in cmd and "chrome" in cmd.lower():
            pids.append(int(row[0]))
    return pids


def _kill_tree(pid: int) -> bool:
    """Force-kill `pid` and everything it started. True if it was killed."""
    import signal
    import subprocess
    import sys
    if sys.platform == "win32":
        r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True,
                             text=True, timeout=10).stdout
        kids: "dict[int, list[int]]" = {}
        for line in out.split("\n"):
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                kids.setdefault(int(parts[1]), []).append(int(parts[0]))
        todo, tree = [pid], []
        while todo:
            p = todo.pop()
            tree.append(p)
            todo.extend(kids.get(p, []))
    except Exception:
        tree = [pid]
    killed = False
    for p in reversed(tree):
        try:
            os.kill(p, signal.SIGKILL)
            killed = killed or p == pid
        except OSError:
            pass
    return killed


def kill_main_chrome() -> "tuple[int, str]":
    """Force-close the main browser's Chrome (only the one on the bot's own
    profile; side browsers and your own Chrome are left alone). Safe from any
    thread. Returns (how many process trees were killed, a short note on what
    happened for the log).

    Kills the Chrome found on the bot's profile and also the main browser's
    patchright driver with everything under it. The driver kill is what makes
    this reliable: it does not depend on reading other processes' command
    lines (which can come back empty on Windows), and it also frees the bot
    when the driver itself, not Chrome, is the part that stopped answering.
    Either way the stuck call fails as "browser closed" and the bot restarts
    the browser."""
    killed = 0
    notes = []
    try:
        pids = _chrome_main_pids(PROFILE_DIR)
    except Exception as e:
        pids = []
        notes.append(f"profile lookup failed: {str(e).splitlines()[0][:100]}")
    for pid in pids:
        try:
            if _kill_tree(pid):
                killed += 1
        except Exception as e:
            notes.append(f"Chrome {pid}: {e}")
    if not pids:
        notes.append("no Chrome found on the bot profile")
    pid = _driver_pid
    if pid:
        try:
            if _kill_tree(pid):
                killed += 1
                notes.append(f"closed browser driver {pid}")
            else:
                notes.append(f"browser driver {pid} already gone")
        except Exception as e:
            notes.append(f"driver {pid}: {e}")
    else:
        notes.append("browser driver PID unknown")
    note = "; ".join(notes)
    print(f"[browser] kill_main_chrome: killed {killed} ({note})")
    return killed, note


def is_lost_error(err) -> bool:
    """True when an exception (or its message) indicates a dead browser/driver."""
    text = err if isinstance(err, str) else str(err)
    return any(marker in text for marker in BROWSER_LOST_MARKERS)


def uptime_seconds() -> float:
    """Seconds since the main browser was last (re)launched; 0 when not running."""
    if _context is None:
        return 0.0
    return time.monotonic() - _started_at


def is_running() -> bool:
    """True when the main browser was launched and not torn down (it may still
    have crashed — see is_alive())."""
    return _context is not None and _page is not None


def is_alive() -> bool:
    """Cheap round-trip to the driver. False when the browser or driver died."""
    pg = page()
    if pg is None or _context is None:
        return False
    try:
        if pg.is_closed():
            return False
        _ = pg.url
        return True
    except Exception:
        return False


def _on_main_thread() -> bool:
    return _main_thread is None or threading.current_thread() is _main_thread


def record_nav_failure():
    # The failure counter drives restarts of the main browser — the side
    # browser's navigations must not touch it.
    global _nav_fail_count
    if _on_main_thread():
        _nav_fail_count += 1


def record_nav_success():
    global _nav_fail_count
    if _on_main_thread():
        _nav_fail_count = 0


def should_restart_for_nav_failures() -> bool:
    return _nav_fail_count >= _NAV_FAIL_THRESHOLD


def page() -> Page:
    return getattr(_local, "page", None) or _page


def is_secondary_page_active() -> bool:
    """True while use_page() has page()/navigate()/current_url() pointed at a
    tab other than the main one, on the calling thread."""
    return getattr(_local, "page", None) is not None


@contextmanager
def use_page(pg: Page):
    """Temporarily point page()/navigate()/current_url() at `pg` instead of the
    main tab, for the calling thread only, so existing code that calls
    browser.page() can be reused unchanged against another tab (the drug store
    tab on the main thread, or a side-browser tab on the worker thread)."""
    prev = getattr(_local, "page", None)
    _local.page = pg
    try:
        yield pg
    finally:
        _local.page = prev


def export_cookies() -> list:
    """Main browser's cookies (session + Cloudflare clearance), for seeding the
    side browser. Main thread only — patchright objects are thread-bound."""
    return _context.cookies() if _context is not None else []


# Network errors that are usually a one-off blip (dropped connection, protocol
# hiccup) rather than a real problem with the page — worth one more try.
_TRANSIENT_NAV_ERRORS = (
    "ERR_ABORTED",
    "ERR_QUIC_PROTOCOL_ERROR",
    "ERR_HTTP2_PROTOCOL_ERROR",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_EMPTY_RESPONSE",
    "ERR_NETWORK_CHANGED",
)


_FORCE_CHECK_JS = """el => {
    el.checked = true;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
}"""


def check_radio(pg: Page, selector: str, timeout: "float | None" = None):
    """Select a radio button, with a failsafe. page.check() can fail with
    "Clicking the checkbox did not change its state" when the page's own
    script swallows the click; in that case set it in the page and fire the
    events a click would. Raises the original error only if the radio still
    isn't selected afterwards (so callers behave as with page.check())."""
    try:
        if timeout is None:
            pg.check(selector)  # default wait, same as a plain page.check()
        else:
            pg.check(selector, timeout=timeout)
        return
    except Exception as e:
        err = e
    try:
        pg.eval_on_selector(selector, _FORCE_CHECK_JS)
        if pg.eval_on_selector(selector, "el => el.checked"):
            return
    except Exception:
        pass
    raise err


NAV_TIMEOUT_MS = 30000
# Once the server has answered, how long the page gets to finish parsing
# before we stop it and use what arrived (at least this long, even when the
# response itself was slow).
_MIN_PARSE_MS = 10000


class NavTimeout(Exception):
    """The server answered but the page never reached DOMContentLoaded, and
    what arrived isn't a usable game page. Worded like Playwright's own goto
    timeout so callers that classify errors by message treat it the same."""


def _goto_loaded(pg: Page, url: str, timeout_ms: int = NAV_TIMEOUT_MS):
    """pg.goto(url, wait_until="domcontentloaded"), split in two steps so a
    page that hangs part-way neither costs the whole timeout for nothing nor
    leaves us guessing why:

    1. Wait for the server's response ("commit"). If it never comes, the
       server really isn't answering — Playwright's own timeout error is
       raised unchanged.
    2. Wait for DOMContentLoaded. A script or stylesheet the page pulls in can
       hang and hold the page in "loading" even though the game's HTML has
       all arrived. Then stop the page (window.stop()) and carry on if every
       form field the server sent made it into the page; otherwise raise,
       naming the requests that were still hanging."""
    pending: dict = {}

    def on_request(req):
        pending[id(req)] = req.url

    def on_done(req):
        pending.pop(id(req), None)

    pg.on("request", on_request)
    pg.on("requestfinished", on_done)
    pg.on("requestfailed", on_done)
    try:
        started = time.monotonic()
        resp = pg.goto(url, wait_until="commit", timeout=timeout_ms)
        spent_ms = int((time.monotonic() - started) * 1000)
        try:
            pg.wait_for_load_state("domcontentloaded",
                                   timeout=max(_MIN_PARSE_MS, timeout_ms - spent_ms))
            return
        except Exception as e:
            if is_lost_error(e):
                raise
            hang = e
        stuck = [u for u in pending.values() if u != resp.url] if resp else list(pending.values())
        stuck_txt = ", ".join(stuck[:3]) or "nothing pending (the page itself was slow)"
        if _stop_and_check_complete(pg, resp):
            print(f"[browser] {url} hung while loading ({stuck_txt}) — stopped it; "
                  f"the page was complete, so carrying on.")
            return
        raise NavTimeout(
            f"Page.goto: Timeout {timeout_ms}ms exceeded — the server answered but the page "
            f"never finished loading; still waiting on: {stuck_txt} "
            f"(navigating to \"{url}\", waiting until \"domcontentloaded\")") from hang
    finally:
        for event, fn in (("request", on_request), ("requestfinished", on_done),
                          ("requestfailed", on_done)):
            try:
                pg.remove_listener(event, fn)
            except Exception:
                pass


def _stop_and_check_complete(pg: Page, resp) -> bool:
    """Stop a page stuck before DOMContentLoaded. True when it is a game page
    whose whole HTML arrived and every <form>/<input> in it was parsed into the
    page — i.e. what hung was only an extra resource, and the page is usable."""
    try:
        pg.evaluate("() => window.stop()")
        if resp is None:
            return False
        html = resp.text()
        counts = pg.evaluate("""() => document.querySelector('div.serverTime') ? [
            document.forms.length, document.querySelectorAll('input').length] : null""")
    except Exception:
        return False
    if not counts:
        return False
    import re
    low = html.lower()
    if "</html>" not in low[-2000:]:
        return False  # the HTML itself was cut short
    return (counts[0] == len(re.findall(r"<form\b", low))
            and counts[1] == len(re.findall(r"<input\b", low)))


def _goto_with_retry(pg: Page, url: str):
    attempts = 3
    for attempt in range(attempts):
        try:
            _goto_loaded(pg, url)
            return
        except Exception as e:
            err = str(e)
            if attempt < attempts - 1 and any(code in err for code in _TRANSIENT_NAV_ERRORS):
                time.sleep(1 + attempt)
                continue
            raise


def navigate(url: str) -> str:
    pg = page()
    _goto_with_retry(pg, url)
    record_nav_success()
    beat()
    _wait_for_cloudflare_on(pg)
    if _on_main_thread():
        capture_if_watched(force=True)
    return pg.content()


def current_url() -> str:
    return page().url


# ---------------------------------------------------------------------------
# Watching: view-only screenshots of the main browser (e.g. the live view
# plugin's Watch mode). Patchright objects belong to the bot thread, so frames
# are only taken there: after each navigate() and on every bot loop tick.
# ---------------------------------------------------------------------------

WATCH_EVERY = 1.0           # at most one frame a second
_watch_cond = threading.Condition()
_watch_until = 0.0
_watch_last = 0.0
_watch_frame = (0, b"", "")  # (seq, jpeg, url)


def want_frames(seconds: float = 10.0):
    """Someone is watching: take frames for the next `seconds`."""
    global _watch_until
    with _watch_cond:
        _watch_until = max(_watch_until, time.monotonic() + seconds)


def capture_if_watched(force: bool = False):
    """Bot thread only. Take a frame of the main page if someone is watching."""
    global _watch_last, _watch_frame
    now = time.monotonic()
    if not _on_main_thread() or is_secondary_page_active() or _page is None:
        return
    with _watch_cond:
        if now >= _watch_until or (not force and now - _watch_last < WATCH_EVERY):
            return
    try:
        img = _page.screenshot(type="jpeg", quality=60, scale="css", timeout=5000)
        url = _page.url
    except Exception:
        return
    with _watch_cond:
        _watch_last = now
        _watch_frame = (_watch_frame[0] + 1, img, url)
        _watch_cond.notify_all()


def watch_frame(after: int = -1, wait: float = 0.0):
    """(seq, jpeg, url) of the latest frame, waiting up to `wait` seconds for
    one newer than `after`."""
    with _watch_cond:
        if _watch_frame[0] <= after and wait > 0:
            _watch_cond.wait(wait)
        return _watch_frame


_CF_TITLES = ("Just a moment", "Attention Required", "Verify you are human")


def is_cloudflare_challenge() -> bool:
    """True while the main tab shows a Cloudflare challenge page."""
    try:
        title = _page.title()
        if any(t in title for t in _CF_TITLES):
            return True
        return bool(_page.query_selector(
            "#challenge-form, #cf-challenge-running, .cf-browser-verification"))
    except Exception:
        return False


def _wait_for_cloudflare_on(pg: Page):
    try:
        pg.wait_for_function(
            """() => !document.title.includes('Just a moment') &&
                    !document.querySelector('#cf-spinner') &&
                    !document.querySelector('.cf-browser-verification')""",
            timeout=CF_TIMEOUT
        )
    except Exception:
        pass


def new_page() -> Page:
    return _context.new_page()


def close_page(pg: Page):
    try:
        pg.close()
    except Exception:
        pass


def navigate_page(pg: Page, url: str) -> str:
    _goto_with_retry(pg, url)
    record_nav_success()
    _wait_for_cloudflare_on(pg)
    return pg.content()

"""
ActionExecutor: maps Action.kind to handler functions that drive the browser.
"""

import json
import os
import queue
import random
import re
import threading
import time
import config as cfg
import urls
from bs4 import BeautifulSoup
from tasks.base import Action
from state import GameState, parse_state
import browser
import action_log
import item_images
import travel_parser
from urllib.parse import quote, urljoin


# The game keeps one result message (#success / #fail) per login session and
# shows it on the page that loads after an action. Separate-tab agg crimes run
# on their own thread with the same session, so an earn submitted on the main
# tab while an agg is in flight can put the earn's message on the agg result
# page (or the other way round). Every submit whose result page we parse holds
# this lock from the click until its result page has loaded, so the two tabs
# never have actions in flight at the same time.
_game_action_lock = threading.Lock()



# Cooldown set when pre-travel warrant check finds unresolvable warrants.
_travel_warrant_cooldown_until: float = 0.0


def travel_warrant_cooldown_active() -> bool:
    """True while the post-warrant travel cooldown is in effect. Auto-travel tasks
    (casino, gym) check this so they don't re-attempt travel every cycle while
    outstanding warrants block it."""
    return time.monotonic() < _travel_warrant_cooldown_until


# Travel block set when the pre-travel drug house check finds drugs being carried
# (Sgarrista and up). Overridden by config drug_house.allow_travel_with_stock.
DRUG_STOCK_TRAVEL_BLOCK_SECS = 3600
_drug_stock_travel_block_until: float = 0.0


def _drug_stock_override() -> bool:
    return bool(cfg.load().get("drug_house", {}).get("allow_travel_with_stock", False))


def drug_stock_travel_block_active() -> bool:
    """True while travel is blocked because drug house stock is being carried.
    Auto-travel tasks check this so they don't retry travel every cycle."""
    if time.monotonic() >= _drug_stock_travel_block_until:
        return False
    return not _drug_stock_override()


def drug_stock_travel_block_remaining() -> int:
    return max(0, int(_drug_stock_travel_block_until - time.monotonic())) \
        if drug_stock_travel_block_active() else 0


def _note_drug_house_stock(state, stock) -> int:
    """Update the travel block from a fresh drug house parse: starts the 1-hour block
    when anything is carried (Purchased > 0), lifts it when nothing is. Returns units."""
    global _drug_stock_travel_block_until
    carried = sum(s["owned"] for s in stock)
    if carried <= 0:
        _drug_stock_travel_block_until = 0.0
    elif not _drug_stock_override() and not drug_stock_travel_block_active():
        _drug_stock_travel_block_until = time.monotonic() + DRUG_STOCK_TRAVEL_BLOCK_SECS
        state.add_log(f"Drug house: carrying {carried} unit(s) — travel blocked for "
                      f"{DRUG_STOCK_TRAVEL_BLOCK_SECS // 60}m.")
    return carried


# Cooldown set when drug manufacturing returns a fail div.
_drug_manufacture_cooldown_until: float = 0.0


def drug_manufacture_cooldown_active() -> bool:
    """True while the drug-manufacturing fail cooldown is in effect."""
    return time.monotonic() < _drug_manufacture_cooldown_until


# University enrollment fee couldn't be covered (cash + bank). Wait this long,
# or until cash on hand reaches the fee, before trying to enroll again.
_university_funds_cooldown_until: float = 0.0
_university_fee_needed: int = 0
UNIVERSITY_FUNDS_COOLDOWN = 900


def university_funds_cooldown_active(clean_money=None) -> bool:
    """True while university should wait for money to enroll."""
    if time.monotonic() >= _university_funds_cooldown_until:
        return False
    if clean_money is not None and _university_fee_needed and clean_money >= _university_fee_needed:
        return False
    return True


def university_funds_cooldown_remaining() -> int:
    return max(0, int(_university_funds_cooldown_until - time.monotonic()))


def _set_university_funds_cooldown(fee: int):
    global _university_funds_cooldown_until, _university_fee_needed
    _university_funds_cooldown_until = time.monotonic() + UNIVERSITY_FUNDS_COOLDOWN
    _university_fee_needed = fee


def clear_university_funds_cooldown():
    global _university_funds_cooldown_until, _university_fee_needed
    _university_funds_cooldown_until = 0.0
    _university_fee_needed = 0


_no_vehicle_cooldown_until: float = 0.0


def no_vehicle_cooldown_active() -> bool:
    return time.monotonic() < _no_vehicle_cooldown_until


# Vehicle booked in for repairs: own-vehicle travel waits for the "repairs
# completed" journal, or this fallback time if the journal never shows up.
_vehicle_repair_until: float = 0.0
_VEHICLE_REPAIR_FALLBACK = 1800


def vehicle_repair_pending() -> bool:
    return time.monotonic() < _vehicle_repair_until


def vehicle_repair_remaining() -> int:
    return max(0, int(_vehicle_repair_until - time.monotonic()))


def _mark_vehicle_in_repair():
    global _vehicle_repair_until
    _vehicle_repair_until = time.monotonic() + _VEHICLE_REPAIR_FALLBACK


def clear_vehicle_repair_pending():
    global _vehicle_repair_until
    _vehicle_repair_until = 0.0


_gym_travel_cooldown_until: float = 0.0


def gym_travel_cooldown_active() -> bool:
    return time.monotonic() < _gym_travel_cooldown_until


# Casino back-off: set when a casino run can't do anything (travel failed,
# casino page had no options) so the task doesn't retry every few seconds and
# starve lower-priority tasks.
_casino_retry_until: float = 0.0


def casino_retry_cooldown_active() -> bool:
    return time.monotonic() < _casino_retry_until


def casino_retry_cooldown_remaining() -> int:
    return max(0, int(_casino_retry_until - time.monotonic()))


def _casino_back_off(minutes: int = 10):
    global _casino_retry_until
    _casino_retry_until = time.monotonic() + minutes * 60


_launder_cooldown_until: float = 0.0
_launder_cooldown_city: str = ""


def launder_cooldown_active(current_city: str = "") -> bool:
    if time.monotonic() >= _launder_cooldown_until:
        return False
    if current_city and _launder_cooldown_city and current_city != _launder_cooldown_city:
        return False
    return True


def clear_launder_cooldown():
    global _launder_cooldown_until, _launder_cooldown_city
    _launder_cooldown_until = 0.0
    _launder_cooldown_city = ""


def launder_cooldown_remaining() -> int:
    return max(0, int(_launder_cooldown_until - time.monotonic()))


def reset_all_cooldowns():
    global _travel_warrant_cooldown_until, _drug_manufacture_cooldown_until
    global _no_vehicle_cooldown_until, _gym_travel_cooldown_until
    global _launder_cooldown_until, _launder_cooldown_city, _casino_retry_until
    _casino_retry_until = 0.0
    _travel_warrant_cooldown_until = 0.0
    global _drug_stock_travel_block_until
    _drug_stock_travel_block_until = 0.0
    _drug_manufacture_cooldown_until = 0.0
    _no_vehicle_cooldown_until = 0.0
    clear_vehicle_repair_pending()
    _gym_travel_cooldown_until = 0.0
    _launder_cooldown_until = 0.0
    _launder_cooldown_city = ""
    clear_university_funds_cooldown()
    global _deferred_travel
    _deferred_travel = None


def _u(path: str) -> str:
    return urls.BASE_URL + path


def _notify(state: GameState, event_type: str, message: str):
    if cfg.load().get("notifications", {}).get(event_type, False):
        state.push_notification(event_type, message)


def _window_start_offset(prev_ingame, cur_ingame) -> int:
    """In-game minutes to add to the current game time for an auto-detected
    restock window's *start*.

    The restock happened at some point between the previous store check and now.
    Anchoring to the earliest possible restock (the previous check) opens the
    window sooner so a restock isn't missed:
    Start = 10.5h - min(time-since-last-check, 0.5h).
    When the previous in-game time is unknown, assume the full 0.5h cap.
    (The window end stays at current time + 13.5h.)
    """
    cap = 30  # 0.5 hours, in game minutes
    if prev_ingame is None or cur_ingame is None:
        tslc = cap
    else:
        tslc = (int(cur_ingame) - int(prev_ingame)) % (24 * 60)
    return 10 * 60 + 30 - min(tslc, cap)

def _share_restock(state: GameState, store_key: str, task, store: dict, prev_server: str,
                   prev_checked_at: float, views=None):
    """Send the hub a restock report when this check saw any item's stock go up
    (Share restocks with hub). Never raises: the hub is optional."""
    if not store or not task.last_stock:
        return
    try:
        import restock_hub
        age = int(time.time() - prev_checked_at) if prev_checked_at else 0
        restock_hub.report_check(store_key, state, task.last_stock, store,
                                 restock_hub.parse_server(prev_server), views=views,
                                 snapshot_age_s=age, after_restart=task.stock_from_disk)
    except Exception as e:
        state.add_log(f"Restock report to hub failed: {e}")


def _hub_restocks_only(store_key: str) -> bool:
    """True when the store's window may only change from a hub-approved restock."""
    try:
        import restock_hub
        return restock_hub.using(store_key)
    except Exception:
        return False


def _note_check_time(state: GameState, task, state_updates: dict):
    """Remember this check's game server time for the next restock report."""
    task.stock_from_disk = False
    now = state._estimated_server_time()
    if now is not None:
        task.last_checked_server = now.strftime("%Y-%m-%d %H:%M:%S")
        state_updates["last_checked_server"] = task.last_checked_server


_DRUG_TRADE_NAME_MAP = {
    "marijuana": "marijuana",
    "cocaine":   "cocaine",
    "ecstasy":   "ecstasy",
    "acid":      "acid",
    "speed":     "speed",
    "p/ice":     "pice",
    "p / ice":   "pice",
    "pice":      "pice",
    "heroin":    "heroin",
}

JAIL_CONSUMABLE_NAMES = {
    "cigarettes": "Cigarettes",
    "booze":      "Booze",
    "porn":       "Porn",
    "heroin":     "Heroin",
    "shanks":     "Shanks",
}

# Maps state key → actual radio button value on contraband.asp
_JAIL_RADIO_VALUE = {
    "porn":       "porn",
    "booze":      "drink",
    "cigarettes": "cigarettes",
    "heroin":     "chasing",
}

ONLINE_CRIMES = {"pickpocket", "mugging"}
# Fail text when the character lacks the item a crime needs ("You need a Pistol to commit a Mugging!").
_MISSING_ITEM_RE = re.compile(r"\byou need an? .+? to commit\b", re.I)
RESIDENT_CRIMES = {"hack", "breaking"}

# Typeahead writable input (not the readonly tt-hint shadow field)
_TARGET_INPUT = "input.tt-input, input[type='text']:not(.tt-hint)"

QUEUE_MIN = 50
QUEUE_MAX = 200

MUGGING_WEAPONS = {"Baseball Bat", "Pistol"}
BODY_PARTS = {"Arms", "Legs", "Eyes", "Brain", "Heart"}

PUBLIC_BUSINESSES = {
    "Funeral Parlour", "Town Hall", "Hospital", "Fire Station",
    "Airport", "Construction Company", "Bank Tills"
}

PUBLIC_JOB_MAP = {
    "Funeral Parlour": "Funeral Director",
    "Town Hall": "Mayor",
    "Hospital": "Hospital Director",
    "Fire Station": "Fire Chief",
    "Airport": "Commissioner-General",
    "Construction Company": "Chief Engineer",
    "Bank Tills": "Bank Manager",
    "Bank": "Bank Manager",
}

TORCH_PUBLIC_BUSINESSES = {
    "Funeral Parlour", "Bank", "Airport", "Construction Company", "Town Hall", "Hospital"
}

ARMED_MAX_RETRIES = 6


def _match_public_business(name: str, public_set) -> "str | None":
    """Return the canonical public-business type if `name` matches it exactly or
    as a city-prefixed variant (e.g. 'Auckland Bank Tills' → 'Bank Tills'); else None.
    The leading-space check keeps the match to a city prefix, avoiding loose
    substring false positives on private business names."""
    for pub in public_set:
        if name == pub or name.endswith(" " + pub):
            return pub
    return None


def _preserve_timers_if_secondary(state: GameState, fn):
    """Run `fn()` (a parse_state call), guarding state.timers (and the fields
    derived from it) against being wiped to empty by a page that doesn't
    happen to render #user_timers_holder — but only while a secondary tab
    (e.g. the aggravated-crimes tab) is driving page()/navigate(). Those
    fields describe an account-wide resource other tasks on the main tab
    depend on, so a transient miss on the secondary tab's own page shouldn't
    blank it out from under them; the main tab's own next navigation will
    naturally refresh it with accurate data regardless."""
    if not browser.is_secondary_page_active():
        fn()
        return
    prev = (state.timers, state.action_timer_ready, state.action_timer_end, state.agg_pro_end)
    fn()
    if not state.timers and prev[0]:
        state.timers, state.action_timer_ready, state.action_timer_end, state.agg_pro_end = prev


def _refresh_state(state: GameState):
    html = browser.page().content()
    url = browser.current_url()
    _preserve_timers_if_secondary(state, lambda: parse_state(html, url, state))


def _dbg(state: GameState, msg: str):
    import config as _cfg
    if _cfg.load().get("misc", {}).get("debug_logging", False):
        state.add_log(f"[DEBUG] {msg}")


def _nav(url: str, state: GameState):
    _dbg(state, f"→ {url}")
    html = browser.navigate(url)
    cur_url = browser.current_url()
    _preserve_timers_if_secondary(state, lambda: parse_state(html, cur_url, state))


def _check_session(state: GameState) -> bool:
    """Return True if still logged in, False if redirected to login page."""
    if browser.current_url().rstrip("/") == _u("/default.asp"):
        state.logged_in = False
        state.add_log("Session expired, will re-login.")
        return False
    return True


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def handle_login(action: Action, state: GameState):
    page = browser.page()

    # If already on the game, mark logged in and return
    if "default.asp" not in browser.current_url() and browser.current_url() != "about:blank":
        state.logged_in = True
        return

    page.goto(_u("/default.asp"), wait_until="load")

    try:
        page.wait_for_selector("form#loginForm", timeout=10000)
    except Exception:
        state.add_log("Login form not found — retrying in 10s.")
        time.sleep(10)
        return

    page.fill("input#email", action.params["email"])
    page.fill("input#pass", action.params["password"])
    page.click("button.btn-login")
    page.wait_for_load_state("networkidle")

    _refresh_state(state)
    soup = BeautifulSoup(page.content(), "html.parser")

    err = soup.find("div", class_="info red")
    if err and "Login failed" in err.get_text():
        state.logged_in = False
        state.last_error = "Login failed: incorrect credentials."
        state.add_log(state.last_error)
        state.bot_running = False
        return

    # Click PLAY NOW if present
    play = soup.find("a", class_="btn-play")
    if play:
        page.goto(_u("/loggedin.asp?display=play"), wait_until="load")
        _refresh_state(state)

    state.logged_in = True
    state.add_log("Logged in successfully.")


def _scrape_earn_catalog(page, state: GameState):
    """Navigate to earn.asp, scrape available options, update catalog. Returns (auto_opts, available_values)."""
    _nav(_u("/income/earn.asp"), state)
    if not _check_session(state):
        return [], []

    # Wait for the earn page body to be present before querying
    try:
        page.wait_for_selector("#content", timeout=10000)
    except Exception:
        pass

    # Both the AUTO and MANUAL panels are in the page whichever mode is shown
    # (the other is just display:none), so read them as-is — no mode switch.
    soup = BeautifulSoup(page.content(), "html.parser")
    auto_panel = soup.find("div", class_="mm-earn-mode-auto")
    available_values = []
    auto_opts = []
    if auto_panel:
        sel = auto_panel.find("select", attrs={"name": "schedule_earn_identifier"})
        if sel:
            for o in sel.find_all("option"):
                if o.get("value"):
                    available_values.append(o.get("value", ""))
                    auto_opts.append((o.get("value", ""), o.get_text(strip=True)))

    manual_opts = []
    manual_div = soup.find("div", id="earns_list")
    if manual_div:
        for wrapper in manual_div.find_all("div", class_="earn-option"):
            data_earn = wrapper.get("data-earn", "")
            span = wrapper.find("span")
            if not span:
                continue
            is_trap = bool(span.find("s"))
            label = span.get_text(strip=True)
            manual_opts.append((data_earn, label, is_trap))

    if auto_opts or manual_opts:
        try:
            _upsert_earn_catalog(auto_opts, manual_opts)
        except Exception:
            pass
        # Earn planner waiting for an available earn: re-assess with this list.
        if cfg.load().get("earn_planner", {}).get("waiting_for_earns"):
            state.earn_planner_check_pending = True
        auto_labels = ", ".join(f"{v} ({l})" for v, l in auto_opts) or "none"
        manual_labels = ", ".join(f"{d}:{l}" + (" [trap]" if t else "") for d, l, t in manual_opts) or "none"
        if cfg.load().get("misc", {}).get("debug_logging", False):
            state.add_log(f"Earns detected — auto: [{auto_labels}] | manual: [{manual_labels}]")
    else:
        state.add_log("Earns: no options detected on earn page.")

    return auto_opts, available_values


def _parse_earn_queue_rows(soup) -> list:
    """Parse the earn queue list into (name, completed, total) tuples.
    Each .mm-earn-queue-row has a name and a 'completed/total' count cell."""
    rows = []
    for row in soup.find_all("div", class_="mm-earn-queue-row"):
        name_el = row.find("div", class_="mm-earn-queue-row-name")
        count_el = row.find("div", class_="mm-earn-queue-row-count")
        if not name_el or not count_el:
            continue
        name = name_el.get_text(strip=True)
        txt = count_el.get_text(strip=True)
        if "/" not in txt:
            continue
        done_s, _, total_s = txt.partition("/")
        try:
            done = int(done_s.strip())
            total = int(total_s.strip())
        except ValueError:
            continue
        rows.append((name, done, total))
    return rows


def _save_earn_queue_cache(rows, character: str = ""):
    """Persist parsed queue rows (and whose queue it is) so the planner can
    count what's still queued."""
    import json, paths
    from datetime import datetime
    cache = {
        "cached_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "character": character or "",
        "rows": [{"name": n, "completed": c, "total": t} for n, c, t in rows],
    }
    path = os.path.join(paths.data_dir(), "earn_queue_cache.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f)


# True once the page has applied an earn mode: exactly one of the two panels
# is displayed. Both panels are in the HTML and the game hides one with its
# own script, so until then the visible panel says nothing about the mode.
_EARN_MODE_APPLIED_JS = """() => {
  const a = document.querySelector('div.mm-earn-mode-auto');
  const m = document.querySelector('div.mm-earn-mode-manual');
  if (!a || !m) return true;
  const shown = e => getComputedStyle(e).display !== 'none' && e.getClientRects().length > 0;
  return shown(a) !== shown(m);
}"""


def _settle_earn_page(page):
    """Wait for earn.asp to finish loading and for the game to apply the saved
    earn mode, before we look at which panel is showing."""
    try:
        page.wait_for_load_state("load", timeout=10000)
    except Exception:
        pass
    try:
        page.wait_for_function(_EARN_MODE_APPLIED_JS, timeout=5000)
    except Exception:
        pass


def _earn_panel_shown(page, which: str) -> bool:
    """True if the AUTO / MANUAL panel ("auto" / "manual") is actually showing
    (computed visibility, not the style attribute)."""
    loc = page.locator(f"div.mm-earn-mode-{which}").first
    try:
        return loc.count() > 0 and loc.is_visible()
    except Exception:
        return False


def _click_earn_mode_toggle(page):
    """Click the AUTO/MANUAL switch the way a person would (its label)."""
    try:
        page.click("label.mm-earn-toggle-label", timeout=3000)
    except Exception:
        page.evaluate("document.querySelector('#mm_earn_mode_toggle').click()")


def _queue_count(page) -> int:
    """Number of earns in the in-game queue, from the "N / 200" counter."""
    try:
        text = page.locator("span.mm-earn-queue-cap").first.inner_text(timeout=2000)
        return int(text.split("/")[0].strip())
    except Exception:
        return 0


def _ensure_auto_earn_mode(page, state: "GameState | None" = None) -> bool:
    """Make sure the AUTO panel is showing: if not, click the toggle once and
    wait for the queue form. Returns True once the earn select is visible."""
    _settle_earn_page(page)
    if page.locator("div.mm-earn-mode-auto").count() == 0:
        return False
    if not _earn_panel_shown(page, "auto"):
        _click_earn_mode_toggle(page)
        if state is not None:
            state.add_log("Switched to AUTO earn mode.")
    try:
        page.wait_for_selector("div.mm-earn-mode-auto select[name='schedule_earn_identifier']",
                               state="visible", timeout=5000)
        return True
    except Exception:
        return False


def _snapshot_earn_queue(page, state: GameState) -> list:
    """Parse the queue rows on the loaded earn page and save them as the
    queue snapshot for the current character."""
    try:
        rows = _parse_earn_queue_rows(BeautifulSoup(page.content(), "html.parser"))
    except Exception:
        return []
    try:
        _save_earn_queue_cache(rows, state.own_name)
    except Exception:
        pass
    return rows


def _record_queue_cleared(rows, state: GameState):
    """Log what a queue clear threw away (per earn), so action-log earn counts
    don't treat cleared earns as completed."""
    import earn_planner as _ep
    values = _ep.known_values()
    cleared = {}
    for name, completed, total in rows or []:
        value = _ep.value_for_name(name, values)
        left = max(0, total - completed)
        if value and left:
            cleared[value] = cleared.get(value, 0) + left
    for value, n in cleared.items():
        label = _earn_display_name(value)
        action_log.record(state, "earn_queue", label, "skip",
                          message=f"Cleared {n} x {label} from the queue",
                          cleared=n, earn_id=value)


def _queue_earn(page, value: str, amount: int, state: GameState) -> bool:
    """Add `amount` of one auto-earn to the queue. Returns True on success."""
    try:
        if not _ensure_auto_earn_mode(page, state):
            state.add_log(f"Earn queue: failed to add {value} — the AUTO earn panel didn't show.")
            return False
        if not _earn_panel_shown(page, "auto") and not _ensure_auto_earn_mode(page, state):
            state.add_log(f"Earn queue: failed to add {value} — the AUTO earn panel didn't show.")
            return False
        page.select_option("div.mm-earn-mode-auto select[name='schedule_earn_identifier']", value)
        page.fill("input[name='schedule_count']", str(amount))
        # The add form reloads earn.asp — wait for that reload, not the old page.
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            page.click("button.mm-earn-add-btn")
        state.add_log(f"Earn queue: added {amount} x {value}.")
        action_log.record(state, "earn_queue", _earn_display_name(value), "success",
                          amount=None, message=f"Queued {amount} x {_earn_display_name(value)}",
                          queued=amount, earn_id=value)
        _settle_earn_page(page)
        _snapshot_earn_queue(page, state)
        return True
    except Exception as e:
        state.add_log(f"Earn queue: failed to add {value} ({e}).")
        return False


def _planner_set_active(state: GameState, value: str, enable_earns: bool = False):
    """Make `value` the bot's earn (and optionally re-enable earns), then
    rebuild the scheduler so the Earns task picks it up."""
    import settings_rev
    c = cfg.load()
    c["earns"]["earn_type"] = value
    if enable_earns:
        c["earns"]["enabled"] = True
    c.setdefault("earn_planner", {})["waiting_for_earns"] = False
    cfg.save(c)
    settings_rev.bump()
    import bot as _bot
    _bot.request_reload()


def _planner_fall_back(state: GameState, notify: bool = True):
    """No planner earn is available: switch to the default earn if one is set
    and available, otherwise disable earns. Either way the planner waits —
    re-assessed after each earn-list refresh (and every 10 min while earns
    are disabled, since nothing else refreshes the list then)."""
    import earn_planner as _ep
    import settings_rev
    import bot as _bot
    c = cfg.load()
    planner = c.setdefault("earn_planner", {})
    default = planner.get("default_earn", "")
    planner["waiting_for_earns"] = True
    if default and _ep.catalog_available(default):
        c["earns"]["earn_type"] = default
        c["earns"]["enabled"] = True
        msg = (f"Earn planner: no available earns in the queue — using default earn "
               f"{_earn_display_name(default)} until one is available.")
        note = f"No available earns — using default earn {_earn_display_name(default)}"
    else:
        c["earns"]["enabled"] = False
        why = " (default earn not available)" if default else ""
        msg = (f"Earn planner: no available earns in the queue{why} — earns disabled. "
               f"Rechecking every 10 minutes.")
        note = "No available earns"
    cfg.save(c)
    settings_rev.bump()
    _bot.request_reload()
    state.add_log(msg)
    if notify and cfg.load().get("notifications", {}).get("no_available_earns", True):
        state.push_notification("no_available_earns", note)


def _planner_advance(state: GameState, active: str, limits: dict, done: dict, history: dict):
    """Move to the next available, unfinished earn in the planner queue; if
    there is none, fall back to the default earn (or disable earns)."""
    import earn_planner as _ep
    nxt = _ep.pick_next(limits, done, history, skip=(active,))
    if nxt:
        _planner_set_active(state, nxt)
        state.add_log(f"Earn planner: active earn is now {_earn_display_name(nxt)}.")
        return
    _planner_fall_back(state)


def _planner_final_batch(page, state: GameState, active: str, decision: dict, done: dict,
                         navigate: bool = True) -> bool:
    """Auto mode, active earn within 200 of its limit: clear the queue (only
    if it holds anything — clearing leaves the page switched back to AUTO),
    queue the remaining earns, and record the hand-off. If the add fails the
    queue is now empty, so the retry won't clear again."""
    if not _clear_earn_queue(page, state, navigate=navigate):
        return False
    if not cfg.load().get("character_history", {}).get("enabled"):
        # Action-log counts: the clear just recorded exactly what was left in
        # the queue, so recount instead of trusting the older queue snapshot.
        import earn_planner as _ep
        count = _ep.completed_count(active, _ep.load_counts(state.own_name))
        decision = {**decision, "count": count, "remaining": max(0, decision["limit"] - count)}
    if decision["remaining"] > 0:
        if not _queue_earn(page, active, decision["remaining"], state):
            return False
        _refresh_state(state)
    state.add_log(f"Earn planner: {_earn_display_name(active)} at {decision['count']}/{decision['limit']} — "
                  f"queued the final {decision['remaining']}.")
    done[active] = decision["limit"]
    c = cfg.load()
    c.setdefault("earn_planner", {})["done"] = done
    cfg.save(c)
    return True


def handle_earn_planner_check(action: Action, state: GameState):
    """Earn planner poll — runs after each character history update, and every
    10 minutes (silently) while waiting for an earn to become available."""
    import earn_planner as _ep
    _ep.sync_character(state.own_name)
    c = cfg.load()
    planner = c.get("earn_planner", {})
    limits = planner.get("limits", {})
    done = dict(planner.get("done", {}))
    if not limits:
        return
    history = _ep.load_counts(state.own_name, c)

    if planner.get("waiting_for_earns"):
        # Waiting (on the default earn, or with earns disabled). The timed
        # recheck refreshes the earn catalog first; a check triggered by
        # an earn-list refresh already has a fresh list.
        if action.params.get("refresh_catalog"):
            _scrape_earn_catalog(browser.page(), state)
        nxt = _ep.pick_next(limits, done, history)
        if nxt:
            was_enabled = c.get("earns", {}).get("enabled", False)
            _planner_set_active(state, nxt, enable_earns=True)
            state.add_log(f"Earn planner: {_earn_display_name(nxt)} is available — "
                          + ("switched from the default earn." if was_enabled else "earns re-enabled."))
            return
        # Still nothing in the queue. If the default earn has become
        # (un)available, re-apply the fallback quietly.
        default = planner.get("default_earn", "")
        on_default = c.get("earns", {}).get("enabled", False)
        default_ok = bool(default) and _ep.catalog_available(default)
        if on_default != default_ok:
            _planner_fall_back(state, notify=False)
        return

    if not c.get("earns", {}).get("enabled", False):
        return
    mode = c["earns"].get("earn_mode", "auto")
    active = c["earns"].get("earn_type", "")
    decision = _ep.planner_decision(mode, active, limits, done, history)
    name = _earn_display_name(active)

    if decision["action"] == "none":
        return

    if decision["action"] == "final_batch":
        if not _planner_final_batch(browser.page(), state, active, decision, done):
            return  # retry on the next poll (no second clear: the queue is now empty)
    elif active in limits:
        if mode == "manual" and decision["count"] >= decision["limit"]:
            state.add_log(f"Earn planner: {name} reached its limit "
                          f"({decision['count']}/{decision['limit']}).")

    _planner_advance(state, active, limits, done, history)


def handle_refresh_earn_catalog(action: Action, state: GameState):
    """Scrape the earn page and update the earn catalog — no queue action."""
    _scrape_earn_catalog(browser.page(), state)


def handle_check_earns(action: Action, state: GameState):
    """Auto earn mode: refresh history (planner mode), open earn.asp, make sure
    the AUTO panel is showing, then either the planner step (planner mode) or
    a plain top-up (free mode)."""
    earn_type = action.params["earn_type"]
    page = browser.page()

    if earn_type.startswith(MANUAL_EARN_PREFIX):
        state.add_log(f"Earns: '{_earn_display_name(earn_type)}' is a manual-only earn — "
                      "set Earn Mode to Manual or pick another earn.")
        return

    import earn_planner as _ep
    import character_history as _ch
    _ep.sync_character(state.own_name)
    c = cfg.load()
    planner = c.get("earn_planner", {})
    planner_mode = bool(planner.get("enabled") and planner.get("limits")
                        and not planner.get("waiting_for_earns"))
    history_on = bool(c.get("character_history", {}).get("enabled"))

    # 1. Planner mode: refresh character history (the earn counts). Without
    #    it the counts come from the action log and the queue snapshot below.
    if planner_mode and history_on:
        try:
            _ch.fetch_and_save(state.own_name or "")
        except Exception:
            pass

    # 2. Open earn.asp and refresh the earn list.
    auto_opts, available_values = _scrape_earn_catalog(page, state)
    if not available_values:
        return

    if earn_type not in available_values:
        if planner.get("enabled") and planner.get("limits"):
            state.add_log(f"Earn '{earn_type}' is not available — earn planner will pick the next earn.")
            state.earn_planner_check_pending = True
        else:
            _disable_earns(state, f"Earn '{earn_type}' is not available — disabling earns. "
                                  "Select a new earn and save to re-enable.")
        return

    # 3. AUTO panel showing? If not, click the toggle.
    if not _ensure_auto_earn_mode(page, state):
        state.add_log("Earns: the AUTO earn panel didn't show — will retry on the next check.")
        return

    current_count = _queue_count(page)
    queue_rows = _parse_earn_queue_rows(BeautifulSoup(page.content(), "html.parser"))
    _save_earn_queue_cache(queue_rows, state.own_name)

    # 4a. Planner mode: decide on this page, before any top-up.
    if planner_mode:
        limits = planner.get("limits", {})
        done = dict(planner.get("done", {}))
        history = _ep.load_counts(state.own_name)
        decision = _ep.planner_decision("auto", earn_type, limits, done, history)
        if decision["action"] == "final_batch":
            if _planner_final_batch(page, state, earn_type, decision, done, navigate=False):
                _planner_advance(state, earn_type, limits, done, history)
            return
        if decision["action"] == "advance":
            _planner_advance(state, earn_type, limits, done, history)
            return

    # 4b. Top-up (free mode, or planner mode not yet near the limit).
    if current_count >= QUEUE_MIN:
        state.add_log(f"Earn queue at {current_count}/200, no top-up needed.")
        return

    amount = QUEUE_MAX - current_count
    limit = planner.get("limits", {}).get(earn_type) if planner_mode else None
    if limit:
        # Never queue past the planner limit: completed (history) + already queued.
        completed = _ep.completed_count(earn_type, _ep.load_counts(state.own_name))
        queued = _ep.queued_remaining(earn_type, queue_rows)
        amount = min(amount, int(limit) - completed - queued)
        if amount <= 0:
            state.add_log(f"Earn planner: '{earn_type}' already has enough queued for its "
                          f"limit ({completed} done + {queued} queued, limit {limit}).")
            return

    if _queue_earn(page, earn_type, amount, state):
        _refresh_state(state)


def _clear_earn_queue(page, state: GameState, navigate: bool = True) -> bool:
    """Clear the in-game earn queue, leaving the page in AUTO mode.
    Skips the click when the queue is already empty. Clearing switches the
    game to MANUAL, so it switches back to AUTO afterwards."""
    if navigate:
        _nav(_u("/income/earn.asp"), state)
        if not _check_session(state):
            return False
    _settle_earn_page(page)
    if _queue_count(page) == 0:
        return _ensure_auto_earn_mode(page, state)
    if not _ensure_auto_earn_mode(page, state):
        state.add_log("Earn queue: can't clear — the AUTO earn panel didn't show.")
        return False
    btn = page.query_selector("div.mm-earn-mode-auto button.mm-earn-queue-clear-btn")
    if not btn:
        state.add_log("Clear queue button not found on earn page.")
        return False
    before = _parse_earn_queue_rows(BeautifulSoup(page.content(), "html.parser"))
    with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
        btn.click()
    _refresh_state(state)
    state.add_log("Earn queue cleared.")
    _record_queue_cleared(before, state)
    _save_earn_queue_cache([], state.own_name)
    # Clearing the queue puts the game in MANUAL mode — switch back to AUTO.
    return _ensure_auto_earn_mode(page, state)


def _planner_queue_wiped(state: GameState):
    """The game queue was emptied outside the planner's own final batch, so
    any final batch it handed off is gone: forget the hand-offs. Returns the
    re-read planner config."""
    c = cfg.load()
    planner = c.get("earn_planner", {})
    if planner.get("done"):
        planner["done"] = {}
        cfg.save(c)
    return planner


def _planner_reevaluate(state: GameState):
    """Re-run the plan from the top after the queue was cleared: the first
    available earn that hasn't reached its limit becomes the active earn
    (earns are turned back on if the planner had turned them off); with none,
    fall back to the default earn / disable earns."""
    import earn_planner as _ep
    _ep.sync_character(state.own_name)
    planner = _planner_queue_wiped(state)
    c = cfg.load()
    if not (planner.get("enabled") and planner.get("limits")):
        return
    active = c.get("earns", {}).get("earn_type", "")
    enabled = c.get("earns", {}).get("enabled", False)
    turn_on = not enabled and planner.get("waiting_for_earns", False)
    if not enabled and not turn_on:
        return  # earns switched off by the user — leave them off
    limits = planner["limits"]
    counts = _ep.load_counts(state.own_name, c)
    nxt = _ep.pick_next(limits, {}, counts)
    if not nxt:
        _planner_fall_back(state)
        return
    if nxt != active or planner.get("waiting_for_earns") or turn_on:
        _planner_set_active(state, nxt, enable_earns=turn_on)
        state.add_log(f"Earn planner: queue cleared — re-evaluated the plan, "
                      f"active earn is {_earn_display_name(nxt)}.")
    else:
        state.add_log(f"Earn planner: queue cleared — re-evaluated the plan, "
                      f"{_earn_display_name(nxt)} stays active.")


def handle_clear_earn_queue(action: Action, state: GameState):
    page = browser.page()
    if not _clear_earn_queue(page, state):
        return
    _planner_reevaluate(state)

    c = cfg.load()
    if c.get("earns", {}).get("enabled", False):
        earn_type = c["earns"].get("earn_type", "surgeon")
        handle_check_earns(Action("check_earns", earn_type=earn_type), state)


def _load_earn_catalog():
    import paths, json as _json
    path = paths.earn_catalog_path()
    if not os.path.exists(path):
        return list(_EARN_SEED)
    try:
        with open(path, encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return list(_EARN_SEED)


MANUAL_EARN_PREFIX = "manual:"


def _earn_entry(earn_type: str) -> "dict | None":
    """Catalog entry for an earn. Auto earns are identified by schedule_value;
    manual-only earns (no schedule_value, e.g. Pizza Restaurant) by
    "manual:<data-earn>"."""
    for entry in _load_earn_catalog():
        if earn_type.startswith(MANUAL_EARN_PREFIX):
            if (not entry.get("schedule_value")
                    and entry.get("data_earn") == earn_type[len(MANUAL_EARN_PREFIX):]):
                return entry
        elif entry.get("schedule_value") == earn_type:
            return entry
    return None


def _earn_display_name(schedule_value: str) -> str:
    entry = _earn_entry(schedule_value)
    if entry:
        return entry["label"]
    if schedule_value.startswith(MANUAL_EARN_PREFIX):
        return schedule_value[len(MANUAL_EARN_PREFIX):]
    import earn_planner as _ep
    return _ep.HISTORY_NAME.get(schedule_value, schedule_value)


def _try_quick_earn(page, display_name: str, schedule_value: str, state: GameState) -> bool:
    """Use the game's "repeat last earn" link (doLoadfastincome) if it's on the
    current page and points at the wanted earn. Checked once on the loaded page
    — no waiting for the link — so a missing link goes straight to earn.asp."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=3000)
    except Exception:
        pass
    entry = _earn_entry(schedule_value) or {}
    known = {display_name.lower(), (entry.get("lastearn_name") or "").lower()} - {""}
    target = None
    lastearn_text = ""
    for link in page.query_selector_all("a[href*='doLoadfastincome']"):
        match = re.search(r"doLoadfastincome\('([^']+)'", link.get_attribute("href") or "")
        if match and match.group(1).lower() in known:
            target, lastearn_text = link, match.group(1)
            break
    if target is None:
        return False

    target.click()
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    try:
        page.wait_for_selector("input[name='lastearn']", timeout=5000)
    except Exception:
        pass
    lastearn = page.query_selector("input[name='lastearn']")
    if lastearn:
        with _game_action_lock:
            lastearn.click()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
        _map_lastearn_to_catalog(lastearn_text, schedule_value)
        _refresh_state(state)
        _log_manual_earn_result(state, display_name, page.content(), "quick earn")
    else:
        state.add_log(f"Manual earn: quick-earn '{display_name}' — lastearn input not found.")
        _refresh_state(state)
    return True


_crime_block_city = ""  # city we last sent a "crime too high" earn notification for


def _log_manual_earn_result(state: GameState, display_name: str, html: str, how: str):
    """Log the game's #success / #fail message after an earn."""
    success, message = _game_result_message(html)
    global _crime_block_city
    if success is True:
        _crime_block_city = ""
        state.add_log(f"Manual earn ({how}): {display_name} — {message}")
        action_log.record(state, "earn", display_name, "success",
                          amount=action_log.parse_amount(message), message=message, how=how)
    elif success is False and action_log.is_crime_blocked(message):
        # Not a failed earn: the game won't run earns while city crime is high.
        # Notify once per city until an earn goes through again.
        city = state.current_city or "the city"
        state.add_log(f"Manual earn ({how}): {display_name} — no result, crime is too high in {city}. {message}")
        if _crime_block_city != city:
            _crime_block_city = city
            _notify(state, "earn_crime_blocked", f"Earns blocked: crime is too high in {city}")
    elif success is False:
        state.add_log(f"Manual earn ({how}) failed: {display_name} — {message}")
        action_log.record(state, "earn", display_name, "fail", message=message, how=how)
    else:
        state.add_log(f"Manual earn ({how}): {display_name} — no result message on the page.")


def _ensure_manual_earn_mode(page, state: GameState):
    """Put earn.asp in MANUAL mode:
      - MANUAL showing → nothing to do;
      - earns in the queue → Clear queue (which switches the game to MANUAL);
      - queue empty → click the toggle."""
    _settle_earn_page(page)
    if _earn_panel_shown(page, "manual"):
        return
    if _queue_count(page) > 0:
        btn = page.query_selector("div.mm-earn-mode-auto button.mm-earn-queue-clear-btn")
        if btn:
            before = _parse_earn_queue_rows(BeautifulSoup(page.content(), "html.parser"))
            with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
                btn.click()
            state.add_log("Earn queue cleared — switched to MANUAL earn mode.")
            _record_queue_cleared(before, state)
            _save_earn_queue_cache([], state.own_name)
            _planner_queue_wiped(state)
            _settle_earn_page(page)
            if _earn_panel_shown(page, "manual"):
                return
    _click_earn_mode_toggle(page)
    try:
        page.wait_for_selector("div.mm-earn-mode-manual", state="visible", timeout=5000)
        state.add_log("Switched to MANUAL earn mode.")
    except Exception:
        state.add_log("Manual earn: the MANUAL earn panel didn't show.")


def _map_lastearn_to_catalog(lastearn_text: str, schedule_value: str):
    """Update the earn catalog so the lastearn display name maps to the schedule_value."""
    import paths, json as _json
    path = paths.earn_catalog_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            entries = _json.load(f)
    except Exception:
        return
    is_manual = schedule_value.startswith(MANUAL_EARN_PREFIX)
    manual_id = schedule_value[len(MANUAL_EARN_PREFIX):] if is_manual else None
    for entry in entries:
        if is_manual:
            hit = not entry.get("schedule_value") and entry.get("data_earn") == manual_id
        else:
            hit = entry.get("schedule_value") == schedule_value
        if hit:
            if entry.get("lastearn_name") != lastearn_text:
                entry["lastearn_name"] = lastearn_text
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump(entries, f, indent=2)
            return


def _find_manual_earn_option(page, earn_type: str, display_name: str):
    """The first NOT-trapped option for the wanted earn in the manual list.
    Trapped decoys (struck through, in red) share the label and get their own
    data-earn number, so match by label (or by data-earn for manual-only
    earns, whose ids like "Pizza" are stable) and skip any with <s>."""
    manual_id = earn_type[len(MANUAL_EARN_PREFIX):] if earn_type.startswith(MANUAL_EARN_PREFIX) else None
    wanted = " ".join(display_name.split()).lower()
    for opt in page.query_selector_all("#earns_list div.earn-option"):
        span = opt.query_selector("span")
        if not span:
            continue
        label = " ".join(span.inner_text().split()).lower()
        matches = (label == wanted
                   or (manual_id is not None and opt.get_attribute("data-earn") == manual_id))
        if matches and not span.query_selector("s"):
            return opt
    return None


def _disable_earns(state: GameState, reason: str):
    import settings_rev
    c = cfg.load()
    c["earns"]["enabled"] = False
    cfg.save(c)
    settings_rev.bump()
    import bot as _bot
    _bot.request_reload()
    state.add_log(reason)


# Case work pages with a lockout: a quick earn started from one of these can
# show the case page's #success / #fail instead of the earn's, so manual earns
# leave them for /main.asp first. Matched on the path, any query string.
_EARN_LOCKOUT_PAGES = (
    "/localcity/hospital.asp",
    "/localcity/firestation.asp",
    "/income/construction.asp",
)


def _leave_lockout_page(state: GameState):
    """Go to /main.asp if the main tab is on a case work page with a lockout."""
    from urllib.parse import urlparse
    path = urlparse(browser.current_url()).path.lower()
    if any(path.endswith(p) for p in _EARN_LOCKOUT_PAGES):
        _nav(_u("/main.asp"), state)


def handle_manual_earn(action: Action, state: GameState):
    earn_type = action.params["earn_type"]
    page = browser.page()
    display_name = _earn_display_name(earn_type)

    _leave_lockout_page(state)
    if not _check_session(state):
        return

    if _try_quick_earn(page, display_name, earn_type, state):
        return

    # Opens earn.asp and refreshes the earn list (no mode switching).
    _scrape_earn_catalog(page, state)
    if not state.logged_in or "earn.asp" not in browser.current_url():
        return
    _ensure_manual_earn_mode(page, state)   # only toggles if not already MANUAL

    option = _find_manual_earn_option(page, earn_type, display_name)
    if not option:
        _disable_earns(state, f"Manual earn: '{display_name}' is not available in the earn list — disabling earns.")
        return

    option.click()
    time.sleep(0.3)

    work_btn = page.locator("div.mm-earn-mode-manual form button.btn-new", has_text="Work").first
    if work_btn.count() == 0:
        state.add_log("Manual earn: Work button not found.")
        return

    with _game_action_lock:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            work_btn.click()
    _refresh_state(state)
    _log_manual_earn_result(state, display_name, page.content(), "earn page")

    for lnk in page.query_selector_all("a[href*='doLoadfastincome']"):
        href = lnk.get_attribute("href") or ""
        m = re.search(r"doLoadfastincome\('([^']+)'", href)
        if m:
            _map_lastearn_to_catalog(m.group(1), earn_type)
            break


# Crimes the "young targets only" filter applies to (PvP aggravated crimes).
YOUNG_FILTER_CRIMES = {"pickpocket", "mugging", "breaking", "hack"}


def _young_target_limit(crime: str) -> float:
    """Character-age cutoff in minutes, or 0 when the filter is off for this crime."""
    if crime not in YOUNG_FILTER_CRIMES:
        return 0
    agg = cfg.load().get("aggravated_crimes", {})
    if not agg.get("target_young_only", False):
        return 0
    try:
        hours = float(agg.get("young_age_threshold_hours", 24) or 0)
    except (TypeError, ValueError):
        return 0
    return hours * 60 if hours > 0 else 0


def _hack_blacklist() -> set:
    """Players never hacked again: their account had no money (lower-case names)."""
    return {n.lower() for n in cfg.load().get("aggravated_crimes", {}).get("hack_blacklist", [])}


def _hack_blacklist_add(name: str):
    c = cfg.load()
    bl = c.setdefault("aggravated_crimes", {}).setdefault("hack_blacklist", [])
    if name.lower() not in {n.lower() for n in bl}:
        bl.append(name)
        cfg.save(c)


ARMED_OWN_BUSINESS_BLACKLIST_SECONDS = 24 * 3600


def _armed_blacklist() -> dict:
    """Businesses armed robbery skips for now: {lower-case name: expiry epoch}.
    Filled when the game says "You cannot rob your own business!". Expired
    entries are dropped from config.json on read."""
    c = cfg.load()
    raw = c.get("aggravated_crimes", {}).get("armed_blacklist", {})
    if not isinstance(raw, dict):
        raw = {}
    now = time.time()
    live = {}
    for k, v in raw.items():
        try:
            if float(v) > now:
                live[str(k).lower()] = float(v)
        except (TypeError, ValueError):
            continue
    if len(live) != len(raw):
        c.setdefault("aggravated_crimes", {})["armed_blacklist"] = live
        cfg.save(c)
    return live


def _armed_blacklist_add(name: str, seconds: int = ARMED_OWN_BUSINESS_BLACKLIST_SECONDS):
    c = cfg.load()
    agg = c.setdefault("aggravated_crimes", {})
    bl = agg.get("armed_blacklist")
    if not isinstance(bl, dict):
        bl = {}
    bl[name.lower()] = time.time() + seconds
    agg["armed_blacklist"] = bl
    cfg.save(c)


def _is_own_business_msg(msg: str) -> bool:
    return "rob your own business" in (msg or "").lower()


def _filter_hack_blacklist(names: list, state: GameState) -> list:
    blacklist = _hack_blacklist()
    kept = [n for n in names if n.lower() not in blacklist]
    if len(kept) != len(names):
        state.add_log(f"Hack blacklist: skipped {len(names) - len(kept)} target(s).")
    return kept


def _filter_young_targets(crime: str, names: list, state: GameState) -> list:
    """Drop known players whose character age exceeds the configured threshold.

    Names not in the player database are kept — an unknown age is not a reason
    to skip a target.
    """
    limit = _young_target_limit(crime)
    if not limit:
        return names
    import player_db
    try:
        ages = player_db.get_character_ages()
    except Exception as e:
        state.add_log(f"Young targets only: could not read player ages ({e}) — filter skipped.")
        return names
    kept = [n for n in names if ages.get(n.lower(), 0) <= limit]
    dropped = len(names) - len(kept)
    if dropped:
        state.add_log(
            f"Young targets only: dropped {dropped} target(s) older than {limit / 60:g}h."
        )
    return kept


def _get_online_local_players(state: GameState) -> list:
    """Parse the local who's online sidebar from the current page HTML."""
    soup = BeautifulSoup(state.page_html, "html.parser")
    cell = soup.find("div", id="whosonlinecell", class_=lambda c: c and "local" in c)
    if not cell:
        return []
    players = []
    for a in cell.find_all("a"):
        aid = a.get("id", "")
        parts = aid.split(":")
        if len(parts) < 3:
            continue
        name, status = parts[1], parts[2]
        if status == "In-Jail" or name == state.own_name:
            continue
        if "Angel" in parts:
            continue
        players.append(name)
    return players


def _get_city_residents(city: str, own_name: str) -> list:
    """Fetch all players whose home city matches, via updateusers.php."""
    browser.page().goto(_u("/skin/updateusers.php?q=1"), wait_until="domcontentloaded", timeout=15000)
    text = browser.page().inner_text("body")
    try:
        data = json.loads(text)
    except Exception:
        return []
    return [
        p["userName"] for p in data
        if p.get("userHomeCity") == city and p.get("userName") != own_name
    ]


_LAUNDER_EXCLUDE_CITIES = {"Heaven", "Hell", "Manila", "Locked"}


def _launder_client_names(soup) -> set:
    """Lower-cased gangster names in banklaunder.asp's client table
    (Gangster | Location | Balance | Cut | # deals)."""
    names = set()
    table = soup.find("table", style=lambda st: st and "90%" in st)
    if not table:
        return names
    for row in table.find_all("tr"):
        cells = row.find_all("td", class_="display_border")
        if cells:
            name = cells[0].get_text(strip=True)
            if name:
                names.add(name.lower())
    return names


def handle_add_launder_contact(action: Action, state: GameState):
    """Establish a money-laundering deal with one player (from the UI, or
    queued by a comms message asking to be added)."""
    name = (action.params.get("username") or "").strip()
    if not name:
        return
    if name.lower() == (state.own_name or "").lower():
        return
    if not state.in_home_city():
        state.add_log(f"Add launder contact {name}: not in home city — skipped.")
        return
    page = browser.page()
    page.goto(_u("/income/banklaunder.asp?display=establish"), wait_until="domcontentloaded", timeout=15000)
    if not _check_session(state):
        return
    if not page.query_selector("input[name='gangster']"):
        state.add_log(f"Add launder contact {name}: establish form not available.")
        return
    page.fill("input[name='gangster']", name)
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    soup = BeautifulSoup(page.content(), "html.parser")
    fail_div = soup.find("div", id="fail")
    success_div = soup.find("div", id="success")
    if fail_div:
        state.add_log(f"Add launder contact {name}: {fail_div.get_text(strip=True)}")
    elif success_div:
        state.add_log(f"Add launder contact {name}: {success_div.get_text(strip=True)}")
    else:
        state.add_log(f"Add launder contact {name}: submitted (no result div).")
    _refresh_state(state)


def handle_bulk_add_launder_contacts(action: Action, state: GameState):
    """Establish a money-laundering deal with every eligible player.

    Eligible = not in an excluded city/state, not in the bot's own home city,
    not Unemployed, and not the bot itself."""
    page = browser.page()

    if not state.in_home_city():
        state.add_log("Bulk launder: not in home city — aborting.")
        return

    try:
        page.goto(_u("/skin/updateusers.php?q=1"), wait_until="domcontentloaded", timeout=15000)
        data = json.loads(page.inner_text("body"))
    except Exception as e:
        state.add_log(f"Bulk launder: failed to load user list ({e}).")
        return

    # Existing clients (banklaunder.asp) already have a deal — skip them.
    try:
        page.goto(_u("/income/banklaunder.asp"), wait_until="domcontentloaded", timeout=15000)
        clients = _launder_client_names(BeautifulSoup(page.content(), "html.parser"))
    except Exception as e:
        state.add_log(f"Bulk launder: couldn't read current clients ({e}) — aborting.")
        return

    names = [
        p["userName"] for p in data
        if p.get("userHomeCity") not in _LAUNDER_EXCLUDE_CITIES
        and p.get("userHomeCity") != state.home_city
        and p.get("userOccupation") != "Unemployed"
        and p.get("userName") != state.own_name
        and (p.get("userName") or "").lower() not in clients
    ]
    if not names:
        state.add_log(f"Bulk launder: no new candidates ({len(clients)} existing client(s) skipped).")
        return

    state.add_log(f"Bulk launder: establishing deals with {len(names)} contact(s) "
                  f"({len(clients)} existing client(s) skipped).")

    _ESTABLISH_URL = _u("/income/banklaunder.asp?display=establish")

    def _ensure_form() -> bool:
        """Mirror the crime loop: only navigate to the establish page when the
        gangster input isn't already on the current page."""
        if page.query_selector("input[name='gangster']"):
            return True
        page.goto(_ESTABLISH_URL, wait_until="domcontentloaded", timeout=15000)
        return bool(page.query_selector("input[name='gangster']"))

    if not _ensure_form() or not _check_session(state):
        state.add_log("Bulk launder: establish form not available — aborting.")
        return

    established = 0
    failed = 0
    for name in names:
        try:
            if not _ensure_form():
                state.add_log("Bulk launder: lost establish form mid-run — aborting.")
                break
            page.fill("input[name='gangster']", name)
            page.click("input[name='B1']")
            page.wait_for_load_state("domcontentloaded")

            soup = BeautifulSoup(page.content(), "html.parser")
            fail_div = soup.find("div", id="fail")
            success_div = soup.find("div", id="success")
            if fail_div:
                failed += 1
                state.add_log(f"Bulk launder {name}: {fail_div.get_text(strip=True)}")
            elif success_div:
                established += 1
                state.add_log(f"Bulk launder {name}: {success_div.get_text(strip=True)}")
            else:
                state.add_log(f"Bulk launder {name}: submitted (no result div).")
        except Exception as e:
            failed += 1
            state.add_log(f"Bulk launder {name}: error ({e}).")

    _refresh_state(state)
    state.add_log(f"Bulk launder: done ({established} established, {failed} failed).")


def _parse_money(text: str) -> int:
    """Parse '$31,250' / '$0' → int."""
    digits = re.sub(r"[^0-9]", "", text or "")
    return int(digits) if digits else 0


def _count_launder_queue(state: GameState):
    """Navigate to banklaunder.asp, count pending deals, save to config. Returns list of (name, url)."""
    page = browser.page()
    _nav(_u("/income/banklaunder.asp"), state)
    if not _check_session(state):
        return []

    soup = BeautifulSoup(page.content(), "html.parser")
    table = soup.find("table", style=lambda s: s and "90%" in s)
    if not table:
        _save_launder_queue_size(0)
        return []

    pending = []
    for row in table.find_all("tr"):
        cells = row.find_all("td", class_="display_border")
        if len(cells) < 3:
            continue
        name = cells[0].get_text(strip=True)
        balance = _parse_money(cells[2].get_text(strip=True))
        if balance <= 5:
            continue
        link = cells[2].find("a", href=True)
        if not link:
            continue
        href = link["href"]
        url = _u("/income/") + href if not href.startswith("http") else href
        pending.append((name, url))

    _save_launder_queue_size(len(pending))
    return pending


def _save_launder_queue_size(size: int):
    import config as _cfg
    c = _cfg.load()
    c.setdefault("banking", {})["launder_queue_size"] = size
    _cfg.save(c)


def _do_one_launder(pending, state: GameState) -> bool:
    """Attempt to launder the first pending deal. Returns True if successful."""
    page = browser.page()
    for name, url in pending:
        try:
            _nav(url, state)
            sel = page.query_selector("select[name='display']")
            if not sel:
                state.add_log(f"Banking {name}: launder form not found — skipping.")
                continue
            page.select_option("select[name='display']", "result")
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")

            transfer_btn = page.query_selector("input[name='B1'][value='Auto Funds Transfer']")
            if not transfer_btn:
                soup2 = BeautifulSoup(page.content(), "html.parser")
                fail = soup2.find("div", id="fail")
                msg = fail.get_text(strip=True) if fail else "no transfer form"
                state.add_log(f"Banking {name}: launder produced no transfer ({msg}).")
                action_log.record(state, "case_work", "banking", "fail", target=name, message=msg)
                return False
            transfer_btn.click()
            page.wait_for_load_state("domcontentloaded")

            soup3 = BeautifulSoup(page.content(), "html.parser")
            success = soup3.find("div", id="success")
            fail = soup3.find("div", id="fail")
            if success:
                msg = success.get_text(strip=True)
                state.add_log(f"Banking {name}: {msg}")
                action_log.record(state, "case_work", "banking", "success", target=name,
                                  amount=action_log.parse_amount(msg), message=msg)
                return True
            elif fail:
                msg = fail.get_text(strip=True)
                state.add_log(f"Banking {name}: transfer failed — {msg}")
                action_log.record(state, "case_work", "banking", "fail", target=name, message=msg)
            else:
                state.add_log(f"Banking {name}: transfer submitted (no result div).")
            return False
        except Exception as e:
            state.add_log(f"Banking {name}: error ({e}).")
            return False
    return False


# Auto-weed back-off: when a marijuana consume fails (usually "You don't own any
# of that consumable!"), skip auto-weed for a while instead of retrying it on
# every case poll.
_AUTO_WEED_BACKOFF_SECS = 30 * 60
_auto_weed_paused_until = 0.0


def _auto_weed_paused() -> bool:
    return time.monotonic() < _auto_weed_paused_until


def _auto_weed_consume(label: str, queue_size: int, threshold: int,
                       used: int, effective_limit: int, state: GameState) -> bool:
    """Consume one marijuana for an auto-weed loop. Logs the real outcome and
    returns True only when it was actually consumed; on failure pauses
    auto-weed for _AUTO_WEED_BACKOFF_SECS."""
    global _auto_weed_paused_until
    ok = handle_consume(Action(kind="consume", type="marijuana", count=1), state)
    if ok:
        state.add_log(f"{label}: queue {queue_size}/{threshold}, consumed marijuana ({used + 1}/{effective_limit} daily)")
        return True
    _auto_weed_paused_until = time.monotonic() + _AUTO_WEED_BACKOFF_SECS
    state.add_log(f"{label}: couldn't consume marijuana — pausing auto-weed for "
                  f"{_AUTO_WEED_BACKOFF_SECS // 60} min.")
    return False


def handle_check_banking_cases(action: Action, state: GameState):
    """Poll the bank-launder deals list; launder one deal, then auto-weed loop if enabled."""
    import config as _cfg

    pending = _count_launder_queue(state)
    if not pending:
        return

    state.add_log(f"Banking: {len(pending)} deal(s) with money to launder.")
    laundered = 0

    if _do_one_launder(pending, state):
        laundered += 1

    # Auto-weed loop: consume marijuana and repeat while conditions are met
    c = _cfg.load()
    banking = c.get("banking", {})
    auto_weed = banking.get("auto_weed", False)
    threshold = int(banking.get("weed_queue_threshold", 5))

    if auto_weed and laundered and not _auto_weed_paused():
        cons_cfg = c.get("consumables", {})
        import consumable_limit_detector as _cld
        if cons_cfg.get("auto_detect_consumable_limit", False):
            _det = _cld.detect(state.rank)
            cons_limit = _det["limit"] if _det.get("limit") is not None else int(cons_cfg.get("consumable_limit", 33))
        else:
            cons_limit = int(cons_cfg.get("consumable_limit", 33))
        buffer_ = int(cons_cfg.get("buffer", 0))

        weed_used = 0
        weed_base = state.consumables_24h or 0
        while True:
            pending = _count_launder_queue(state)
            queue_size = len(pending)
            used_24h = max(state.consumables_24h or 0, weed_base + weed_used)
            headroom = (cons_limit - buffer_) - used_24h

            if queue_size < threshold:
                state.add_log(f"Auto-weed: queue {queue_size} < threshold {threshold}, stopping.")
                break
            effective_limit = cons_limit - buffer_
            if headroom <= 0:
                state.add_log(f"Auto-weed: daily limit reached ({used_24h}/{effective_limit}), stopping.")
                break
            if not pending:
                break

            # Consume 1x marijuana
            if not _auto_weed_consume("Auto-weed", queue_size, threshold, used_24h, effective_limit, state):
                break
            weed_used += 1

            # Navigate back and launder
            pending = _count_launder_queue(state)
            if not pending:
                state.add_log("Auto-weed: no deals remaining after consume.")
                break
            if _do_one_launder(pending, state):
                laundered += 1
            else:
                break

    _refresh_state(state)
    state.add_log(f"Banking: laundered {laundered} deal(s).")


def _parse_lawyer_defend_page(html: str) -> dict:
    """Parse /court/lawyer.asp?display=defend.

    Returns {"cases_by_city": {city: count}, "defendable": [case dicts with DEFEND button]}
    """
    soup = BeautifulSoup(html, "html.parser")

    # Parse the location summary table (Location | No. of Cases)
    cases_by_city = {}
    for table in soup.find_all("table"):
        header_cells = table.find_all("th") or table.find_all("td", class_="column_title")
        headers = [c.get_text(strip=True).lower() for c in header_cells]
        if "location" in headers and any("cases" in h for h in headers):
            for row in table.find_all("tr"):
                cells = row.find_all("td")
                if len(cells) >= 2 and "column_title" not in (cells[0].get("class") or []):
                    city = cells[0].get_text(strip=True)
                    try:
                        count = int(cells[1].get_text(strip=True))
                    except (ValueError, TypeError):
                        continue
                    if city and count > 0:
                        cases_by_city[city] = count
            break

    # Parse defendable cases (rows with a green DEFEND button — current city only)
    defendable = []
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if "defend.asp" not in href or "defendcase" not in href:
            continue
        m = re.search(r'id=(\d+)', href)
        if not m:
            continue
        case_id = m.group(1)
        row = a.find_parent("tr")
        if not row:
            continue
        cells = row.find_all("td")
        if len(cells) < 5:
            continue
        crime = cells[1].get_text(strip=True) if len(cells) > 1 else ""
        suspect = cells[2].get_text(strip=True) if len(cells) > 2 else ""
        location = cells[3].get_text(strip=True) if len(cells) > 3 else ""
        fee = cells[4].get_text(strip=True) if len(cells) > 4 else ""
        defend_url = href if href.startswith("http") else _u("/court/") + href.lstrip("/")
        defendable.append({
            "id": case_id,
            "crime": crime,
            "suspect": suspect,
            "location": location,
            "fee": fee,
            "defend_url": defend_url,
        })

    # Parse ALL case rows (including non-defendable ones in other cities)
    all_cases = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        for row in rows:
            cells = row.find_all("td")
            if len(cells) < 5:
                continue
            crime = cells[1].get_text(strip=True) if len(cells) > 1 else ""
            suspect = cells[2].get_text(strip=True) if len(cells) > 2 else ""
            location = cells[3].get_text(strip=True) if len(cells) > 3 else ""
            if suspect and location and crime and suspect.lower() != "suspect" and location.lower() != "location":
                case_no = cells[0].get_text(strip=True)
                all_cases.append({"id": case_no if case_no.isdigit() else "",
                                  "suspect": suspect, "location": location, "crime": crime})

    return {"cases_by_city": cases_by_city, "defendable": defendable, "all_cases": all_cases}


def _is_friendly_player(username: str) -> bool:
    """Check if a player belongs to a group with type='friendly'."""
    import player_db
    try:
        con = player_db._conn()
        row = con.execute(
            "SELECT group_name FROM players WHERE username=?", (username,)
        ).fetchone()
        if not row or not row["group_name"]:
            con.close()
            return False
        group_row = con.execute(
            "SELECT type FROM groups WHERE name=?", (row["group_name"],)
        ).fetchone()
        con.close()
        return group_row is not None and group_row["type"] == "friendly"
    except Exception:
        return False


def _lawyer_best_travel_city(cases_by_city: dict, current_city: str) -> "str | None":
    """Return the city with the most pending cases (excluding current city), or None."""
    current_lower = (current_city or "").lower()
    candidates = {city: count for city, count in cases_by_city.items()
                  if city.lower() != current_lower and count > 0}
    if not candidates:
        return None
    return max(candidates, key=lambda c: candidates[c])


def _lawyer_reparse(state):
    page = browser.page()
    return _parse_lawyer_defend_page(page.content())


def _lawyer_blacklisted_ids() -> set:
    import config as _cfg
    cfg = _cfg.load()
    return set(str(i) for i in cfg.get("case_work", {}).get("law", {}).get("blacklisted_cases", []))


def _lawyer_blacklist_add(case_id: str):
    import config as _cfg
    cfg = _cfg.load()
    law = cfg.setdefault("case_work", {}).setdefault("law", {})
    bl = law.setdefault("blacklisted_cases", [])
    if case_id not in bl:
        bl.append(case_id)
        _cfg.save(cfg)


def _lawyer_priority_names(law_cfg: dict) -> set:
    return {str(n).strip().lower() for n in law_cfg.get("priority_targets", []) or [] if str(n).strip()}


def _lawyer_sort_cases(defendable: list, law_cfg: dict):
    """Order cases in place: Priority Targets first, then (when Prioritize
    Friendly Groups is on) friendly players, then everyone else. The sort is
    stable, so the page's own order is kept within each tier."""
    priority = _lawyer_priority_names(law_cfg)
    friendly_first = law_cfg.get("prioritize_friendly", False)
    if not priority and not friendly_first:
        return

    def _rank(cs):
        suspect = (cs.get("suspect") or "").strip()
        if suspect.lower() in priority:
            return 0
        if friendly_first and _is_friendly_player(suspect):
            return 1
        return 2

    defendable.sort(key=_rank)


def _lawyer_log_priority(defendable: list, law_cfg: dict, state):
    priority = _lawyer_priority_names(law_cfg)
    hits = [cs for cs in defendable if (cs.get("suspect") or "").strip().lower() in priority]
    if hits:
        names = ", ".join(sorted({cs["suspect"] for cs in hits}))
        state.add_log(f"Lawyer: {len(hits)} priority target case(s) ({names}) defended first.")


def _lawyer_refresh_clients(state):
    """Re-read the client list when it is stale or the UI asked for it."""
    import lawyer_clients
    if not lawyer_clients.refresh_due():
        return
    lawyer_clients.mark_refreshed()
    try:
        _nav(_u("/court/lawyer.asp?display=clients"), state)
        clients = lawyer_clients.parse_clients(browser.page().content())
    except Exception as e:
        state.add_log(f"Lawyer: could not read the client list: {e}")
        return
    if clients is None:
        state.add_log("Lawyer: client list page had no client table.")
        return
    lawyer_clients.save(clients)
    state.add_log(f"Lawyer: client list updated ({len(clients)} client(s)).")


def _lawyer_case_sentence(case_id: str, state):
    """Sentence hours of a case from its More info page (cached), or None."""
    import lawyer_clients
    known, hours = lawyer_clients.cached_sentence(case_id)
    if known:
        return hours
    try:
        _nav(_u(f"/court/lawyer.asp?display=moreinfo&id={case_id}"), state)
        hours = lawyer_clients.parse_sentence_hours(browser.page().content())
    except Exception as e:
        state.add_log(f"Lawyer: could not read case #{case_id} details: {e}")
        return None
    lawyer_clients.cache_sentence(case_id, hours)
    return hours


_lawyer_filter_last_log = [()]


def _lawyer_filter_clients(defendable: list, law_cfg: dict, state, log: bool = True) -> list:
    """Drop cases of clients set to "don't defend", and cases with jail time
    for clients set to "don't defend jail time cases". Checking jail time
    loads the case's More info page once per case (then cached)."""
    import lawyer_clients
    skip = lawyer_clients.skip_names(law_cfg)
    skip_jail = lawyer_clients.skip_jail_names(law_cfg)
    if not skip and not skip_jail:
        return defendable
    kept, skipped, jailed = [], set(), set()
    for cs in defendable:
        suspect = (cs.get("suspect") or "").strip()
        low = suspect.lower()
        if low in skip:
            skipped.add(suspect)
            continue
        if low in skip_jail:
            hours = _lawyer_case_sentence(cs["id"], state)
            if hours is None or hours > 0:
                # Unreadable sentence counts as jail time: the rule is there
                # to keep the lawyer off these cases.
                jailed.add(suspect)
                continue
        kept.append(cs)
    if log:
        msgs = []
        if skipped:
            msgs.append(f"Lawyer: not defending client(s) {', '.join(sorted(skipped))}.")
        if jailed:
            msgs.append(f"Lawyer: skipping jail time case(s) for {', '.join(sorted(jailed))}.")
        # Same skips every poll would flood the log: only log when they change.
        key = tuple(msgs)
        if key != _lawyer_filter_last_log[0]:
            _lawyer_filter_last_log[0] = key
            for m in msgs:
                state.add_log(m)
    return kept


def _lawyer_counts_by_city(cases_by_city: dict, all_cases: list, law_cfg: dict) -> dict:
    """Case counts per city minus cases the client rules rule out (known ones)."""
    import lawyer_clients
    if not lawyer_clients.skip_names(law_cfg) and not lawyer_clients.skip_jail_names(law_cfg):
        return dict(cases_by_city)
    out = dict(cases_by_city)
    lower = {c.lower(): c for c in out}
    for cs in all_cases or []:
        if lawyer_clients.excluded(cs, law_cfg):
            city = lower.get((cs.get("location") or "").lower())
            if city:
                out[city] = max(0, out[city] - 1)
    return {c: n for c, n in out.items() if n > 0}


def _lawyer_defend_one(defendable, state):
    blacklisted = _lawyer_blacklisted_ids()
    for target in defendable:
        if target["id"] in blacklisted:
            continue
        try:
            _nav(target["defend_url"], state)
            page = browser.page()
            soup = BeautifulSoup(page.content(), "html.parser")
            success = soup.find("div", id="success")
            fail = soup.find("div", id="fail")
            case_info = {"case_id": target["id"], "crime": target.get("crime", "")}
            if success:
                msg = success.get_text(strip=True)
                state.add_log(f"Lawyer: defended case #{target['id']} ({target['crime']}) for {target['suspect']} — {msg}")
                action_log.record(state, "case_work", "lawyer", "success", target=target.get("suspect", ""),
                                  amount=action_log.parse_amount(msg), message=msg, **case_info)
                return True
            elif fail:
                fail_text = fail.get_text(strip=True)
                state.add_log(f"Lawyer: case #{target['id']} failed — {fail_text}")
                action_log.record(state, "case_work", "lawyer", "fail", target=target.get("suspect", ""),
                                  message=fail_text, **case_info)
                if "victim" in fail_text.lower() or "another lawyer" in fail_text.lower():
                    _lawyer_blacklist_add(target["id"])
                    state.add_log(f"Lawyer: blacklisted case #{target['id']}, trying next.")
                    continue
                if "enough money" in fail_text.lower() and target.get("suspect"):
                    state.add_log(f"Lawyer: transferring $1,000 to {target['suspect']} and retrying.")
                    if _do_transfer(target["suspect"], 1000, state):
                        _nav(target["defend_url"], state)
                        soup2 = BeautifulSoup(browser.page().content(), "html.parser")
                        success2 = soup2.find("div", id="success")
                        if success2:
                            msg2 = success2.get_text(strip=True)
                            state.add_log(f"Lawyer: defended case #{target['id']} after transfer — {msg2}")
                            action_log.record(state, "case_work", "lawyer", "success",
                                              target=target.get("suspect", ""),
                                              amount=action_log.parse_amount(msg2), message=msg2,
                                              retry=True, **case_info)
                            return True
                        fail2 = soup2.find("div", id="fail")
                        msg2 = fail2.get_text(strip=True) if fail2 else "unknown"
                        state.add_log(f"Lawyer: retry failed — {msg2}")
                        action_log.record(state, "case_work", "lawyer", "fail",
                                          target=target.get("suspect", ""), message=msg2,
                                          retry=True, **case_info)
                    return False
                return False
            else:
                state.add_log(f"Lawyer: defended case #{target['id']} (no result div).")
                action_log.record(state, "case_work", "lawyer", "success", target=target.get("suspect", ""),
                                  message="Submitted (no result message)", **case_info)
                return True
        except Exception as e:
            state.add_log(f"Lawyer: error defending case #{target['id']}: {e}")
            return False
    return False


def handle_check_lawyer_cases(action: Action, state: GameState):
    """Poll the defend cases page; defend one case, then auto-weed loop if enabled."""
    import config as _cfg

    _nav(_u("/court/lawyer.asp?display=defend"), state)
    if not _check_session(state):
        return

    parsed = _lawyer_reparse(state)
    c = _cfg.load()
    law_cfg = c.get("case_work", {}).get("law", {})

    _lawyer_refresh_clients(state)

    blacklisted = _lawyer_blacklisted_ids()
    defendable = [c for c in parsed["defendable"] if c["id"] not in blacklisted]
    defendable = _lawyer_filter_clients(defendable, law_cfg, state)
    cases_by_city = _lawyer_counts_by_city(parsed["cases_by_city"], parsed.get("all_cases", []), law_cfg)

    state.lawyer_cases_by_city = cases_by_city
    state.lawyer_case_details = parsed.get("all_cases", [])

    total = sum(cases_by_city.values())
    if total == 0 and not defendable:
        return

    if not defendable:
        best_city = _lawyer_best_travel_city(cases_by_city, state.current_city)
        if best_city:
            auto_travel = law_cfg.get("auto_travel", False)
            smart_enabled = c.get("smart_travel", {}).get("enabled", False)
            if auto_travel and not smart_enabled and not travel_halted():
                if "travel" in state.timers and not state.timer_ready("travel"):
                    return
                state.add_log(f"Lawyer: no cases in {state.current_city}, travelling to {best_city} ({cases_by_city[best_city]} case(s)).")
                handle_travel(Action("travel", target_city=best_city, method="own_vehicle"), state)
        return

    summary_parts = [f"{city}: {count}" for city, count in cases_by_city.items()]
    state.add_log(f"Lawyer: {total} case(s) [{', '.join(summary_parts)}] — {len(defendable)} cases to defend.")

    _lawyer_sort_cases(defendable, law_cfg)
    _lawyer_log_priority(defendable, law_cfg, state)

    defended = 0
    if _lawyer_defend_one(defendable, state):
        defended += 1

    # Auto-weed loop: consume marijuana and repeat while conditions are met
    auto_weed = law_cfg.get("auto_weed", False)
    threshold = int(law_cfg.get("weed_queue_threshold", 1))

    if auto_weed and not _auto_weed_paused():
        cons_cfg = c.get("consumables", {})
        import consumable_limit_detector as _cld2
        if cons_cfg.get("auto_detect_consumable_limit", False):
            _det2 = _cld2.detect(state.rank)
            cons_limit = _det2["limit"] if _det2.get("limit") is not None else int(cons_cfg.get("consumable_limit", 33))
        else:
            cons_limit = int(cons_cfg.get("consumable_limit", 33))
        buffer_ = int(cons_cfg.get("buffer", 0))

        weed_used = 0
        weed_base = state.consumables_24h or 0
        while True:
            _nav(_u("/court/lawyer.asp?display=defend"), state)
            parsed = _lawyer_reparse(state)
            local_defendable = [c for c in parsed["defendable"] if c["id"] not in _lawyer_blacklisted_ids()]
            local_defendable = _lawyer_filter_clients(local_defendable, law_cfg, state, log=False)

            queue_size = len(local_defendable)
            used_24h = max(state.consumables_24h or 0, weed_base + weed_used)
            effective_limit = cons_limit - buffer_
            headroom = effective_limit - used_24h

            if queue_size < threshold:
                state.add_log(f"Lawyer auto-weed: queue {queue_size} < threshold {threshold}, stopping.")
                break
            if headroom <= 0:
                state.add_log(f"Lawyer auto-weed: daily limit reached ({used_24h}/{effective_limit}), stopping.")
                break

            if not _auto_weed_consume("Lawyer auto-weed", queue_size, threshold, used_24h, effective_limit, state):
                break
            weed_used += 1

            _nav(_u("/court/lawyer.asp?display=defend"), state)
            parsed = _lawyer_reparse(state)
            local_defendable = [c for c in parsed["defendable"] if c["id"] not in _lawyer_blacklisted_ids()]
            local_defendable = _lawyer_filter_clients(local_defendable, law_cfg, state, log=False)

            _lawyer_sort_cases(local_defendable, law_cfg)

            if not local_defendable:
                state.add_log("Lawyer auto-weed: no cases remaining after consume.")
                break
            if _lawyer_defend_one(local_defendable, state):
                defended += 1
            else:
                # Still on paperwork (or any other failure) even after the weed:
                # stop here and let the next poll pick it up once the case
                # timer is ready, instead of looping every few seconds.
                break

    # Final state update
    _nav(_u("/court/lawyer.asp?display=defend"), state)
    parsed = _lawyer_reparse(state)
    state.lawyer_cases_by_city = _lawyer_counts_by_city(parsed["cases_by_city"], parsed.get("all_cases", []), law_cfg)
    state.lawyer_case_details = parsed.get("all_cases", [])

    _refresh_state(state)
    state.add_log(f"Lawyer: defended {defended} case(s).")


def _check_cs_punishment(state: GameState) -> bool:
    """
    Call after navigating to agcrime.asp when no target input is found.
    If the page is income.asp with a CS-punishment fail message, parse the
    sentence count, store it in state, and return True.
    """
    url = browser.current_url()
    if "/income/income.asp" not in url and "/income/agcrime.asp" not in url:
        return False
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    fail_div = soup.find("div", id="fail")
    if not fail_div:
        return False
    text = fail_div.get_text(strip=True)
    # Message: "You cannot commit an aggravated crime until you have completed another N Services..."
    m = re.search(r"complete(?:d)? another (\d+) Services?", text, re.IGNORECASE)
    if not m:
        return False
    n = int(m.group(1))
    state.cs_sentence = n
    state.add_log(f"Agg crime blocked: CS punishment — must complete {n} community service(s).")
    return True


AGG_PAGE_RETRY_SECONDS = 60


def _crime_not_offered(state: GameState, crime: str):
    """The radio for `crime` wasn't on the page after loading agcrime.asp.

    When the game really showed its crime list without that crime, the task
    falls back to pickpocket (see tasks/agg_crimes.py). Aggravated crimes are
    never switched off from here. Anything else (sent to jail, hospital, the login page,
    dead.asp, a fail message other than the CS punishment, a page that didn't
    render) is a temporary state: leave the setting on, log what the page was,
    and let the task back off for a minute (state._agg_page_unavailable)."""
    if _check_cs_punishment(state):
        return
    page = browser.page()
    url = browser.current_url()
    try:
        on_crime_list = ("/income/agcrime.asp" in url
                         and page.query_selector("input[name='agcrime']") is not None)
    except Exception:
        on_crime_list = False
    if on_crime_list:
        # parse_state has recorded the list without this crime, so the task
        # falls back to pickpocket (and notifies) on its next pick.
        state.add_log(f"Agg crime '{crime}' isn't on the game's crime list here — "
                      f"switching to pickpocket.")
        return
    detail = ""
    try:
        soup = BeautifulSoup(page.content(), "html.parser")
        fail_div = soup.find("div", id="fail")
        if fail_div:
            detail = f", game says: \"{fail_div.get_text(' ', strip=True)[:200]}\""
    except Exception:
        pass
    path = url.split("://", 1)[-1]
    path = "/" + path.split("/", 1)[1] if "/" in path else url
    state.add_log(f"Agg crime '{crime}': the crime list didn't load (ended on {path}{detail}) "
                  f"— leaving aggravated crimes on, retrying in {AGG_PAGE_RETRY_SECONDS}s.")
    state._agg_page_unavailable = True


def _nav_to_target_input(crime: str, state: GameState) -> bool:
    """Navigate to agcrime.asp, select crime, submit — returns True if text input found."""
    page = browser.page()
    _nav(_u("/income/agcrime.asp"), state)
    if not page.query_selector(f"input[name='agcrime'][value='{crime}']"):
        _crime_not_offered(state, crime)
        return False
    browser.check_radio(page, f"input[name='agcrime'][value='{crime}']")
    page.click("input[type='submit'][name='B1']")
    page.wait_for_load_state("domcontentloaded")
    return bool(page.query_selector(_TARGET_INPUT))


def _back_to_target_input(crime: str, state: GameState) -> bool:
    """Go back one step; fall back to full navigation if text input isn't there."""
    page = browser.page()
    page.go_back(wait_until="domcontentloaded")
    if page.query_selector(_TARGET_INPUT):
        return True
    return _nav_to_target_input(crime, state)


_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1"
)


def _log_agg(state: GameState, crime: str, result: str, target: str, message: str = "",
             amount: "int | None" = None, **detail):
    """Record one aggravated-crime attempt in the action history. Skipped
    targets (recently survived, increased security, no money…) aren't real
    attempts and aren't recorded."""
    if result == "skip":
        return
    action_log.record(state, "agg", crime, result, target=target, amount=amount,
                      message=message, energy=state.energy, **detail)


def _agg_fail_result(fail_msg: str) -> str:
    """A real failed attempt says 'failed'; anything else (recently survived,
    no money, weapon needed…) is a skipped target."""
    return "fail" if "failed" in (fail_msg or "").lower() else "skip"


def handle_breaking_entering(action: Action, state: GameState):
    """Breaking & Entering — drains _breaking_entering_steps() to completion."""
    for _ in _breaking_entering_steps(action, state):
        pass


def _breaking_entering_steps(action: Action, state: GameState):
    """Generator form of Breaking & Entering — yields once per dropdown target so a
    driver (see tasks/agg_crimes.py) can interleave other work between attempts.
    Uses mobile UA so the dropdown form is served."""
    threshold = action.params.get("threshold", 0)
    page = browser.page()

    page.set_extra_http_headers({"User-Agent": _MOBILE_UA})
    try:
        _nav(_u("/income/agcrime.asp"), state)
        if not _check_session(state):
            return

        browser.check_radio(page, "input[name='agcrime'][value='breaking']")
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")

        soup = BeautifulSoup(page.content(), "html.parser")
        select = soup.find("select", {"name": "breaking", "class": "dropdown"})
        if not select:
            if not _check_cs_punishment(state):
                state.add_log("Breaking & Entering: dropdown not found after crime selection.")
            return

        # Option value is what the form submits; the visible text is the owner
        # name, which is what the player database is keyed by.
        entries = [
            (o["value"], o.get_text(strip=True) or o["value"])
            for o in select.find_all("option") if o.get("value")
        ]
        if not entries:
            state.add_log("Breaking & Entering: no targets in dropdown.")
            return

        state.add_log(f"Breaking & Entering: {len(entries)} targets found.")

        limit = _young_target_limit("breaking")
        if limit:
            names = [name for _, name in entries]
            kept = set(n.lower() for n in _filter_young_targets("breaking", names, state))
            entries = [(v, n) for v, n in entries if n.lower() in kept]
            if not entries:
                state.add_log("Breaking & Entering: no young targets in dropdown.")
                state._agg_targets_exhausted = True
                return

        options = [v for v, _ in entries]
        names_by_value = {v: n for v, n in entries}

        fail_counts: dict = {}

        def _flush_fails():
            if not fail_counts:
                return
            total = sum(fail_counts.values())
            parts = ", ".join(f"{n}x {msg}" for msg, n in fail_counts.items())
            state.add_log(f"B&E run: {total} fail{'s' if total != 1 else ''} — {parts} (fail count: {state.agg_fail_count()}/3)")
            fail_counts.clear()

        def _ensure_dropdown() -> bool:
            if page.query_selector("select[name='breaking']"):
                return True
            _nav(_u("/income/agcrime.asp"), state)
            if not _check_session(state):
                return False
            browser.check_radio(page, "input[name='agcrime'][value='breaking']")
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
            return bool(page.query_selector("select[name='breaking']"))

        for target in options:
            if threshold and state.energy < threshold:
                _flush_fails()
                state.add_log(f"Energy {state.energy}% dropped below threshold {threshold}% — stopping.")
                return

            if not _ensure_dropdown():
                _flush_fails()
                state.add_log("Breaking & Entering: lost dropdown mid-loop. Aborting.")
                return

            page.select_option("select[name='breaking']", value=target)
            with _game_action_lock:
                page.click("input[type='submit'][name='B1'][value='Commit Crime']")
                page.wait_for_load_state("domcontentloaded")
            _refresh_state(state)

            result_soup = BeautifulSoup(page.content(), "html.parser")

            success_div = result_soup.find("div", id="success")
            if success_div:
                msg = success_div.get_text(strip=True)
                victim = names_by_value.get(target, target)
                _flush_fails()
                state.add_log(f"B&E success vs {victim}: {msg}")
                amounts = re.findall(r"\$([\d,]+)", msg)
                stolen = int(amounts[0].replace(",", "")) if amounts else 0
                _log_agg(state, "breaking", "success", victim, msg, stolen or None)
                if stolen > 0:
                    state._last_crime_victim = victim
                    state._last_crime_amount = stolen
                    state.add_log(f"Stolen: ${stolen:,} from {victim}")
                return

            fail_div = result_soup.find("div", id="fail")
            if fail_div:
                fail_msg = fail_div.get_text(strip=True)
                fail_counts[fail_msg] = fail_counts.get(fail_msg, 0) + 1
                _log_agg(state, "breaking", _agg_fail_result(fail_msg),
                         names_by_value.get(target, target), fail_msg)

                if "failed" in fail_msg.lower():
                    state.record_agg_fail()
                    _flush_fails()
                    _nav(_u("/loggedin.asp?display=play"), state)
                    return

                # Soft fail (no apartment, recently survived, etc.) — go back, next target
                page.go_back(wait_until="domcontentloaded")
                yield
                continue

            yield

        _flush_fails()
        state._agg_targets_exhausted = True
        state.add_log("Breaking & Entering: all targets exhausted.")
    finally:
        page.set_extra_http_headers({})


def handle_do_crime(action: Action, state: GameState):
    """Target-list aggravated crimes (pickpocket/mugging/hack/breaking) — drains
    _do_crime_steps() to completion."""
    for _ in _do_crime_steps(action, state):
        pass


def _do_crime_steps(action: Action, state: GameState):
    """Generator form — yields once per target so a driver (see
    tasks/agg_crimes.py) can interleave other work between attempts."""
    crime = action.params["crime"]
    if crime == "breaking":
        yield from _breaking_entering_steps(action, state)
        return

    threshold = action.params.get("threshold", 0)
    page = browser.page()

    if crime in ONLINE_CRIMES:
        targets = _get_online_local_players(state)
        state.add_log(f"Online local targets: {len(targets)}")
    else:
        targets = _get_city_residents(state.current_city, state.own_name)
        state.add_log(f"City resident targets: {len(targets)}")

    targets = _filter_young_targets(crime, targets, state)
    if crime == "hack":
        targets = _filter_hack_blacklist(targets, state)

    if not targets:
        state.add_log(f"No targets found for {crime}, skipping.")
        state._agg_targets_exhausted = True
        return

    if not _nav_to_target_input(crime, state):
        if not _check_cs_punishment(state):
            state.add_log("Target input not found after crime selection. Aborting.")
        return
    if not _check_session(state):
        return
    if state.in_jail:
        state.add_log("In jail — aborting crime.")
        return
    state.add_log(f"Selected crime: {crime}")

    fail_counts: dict = {}

    def _flush_fails():
        if not fail_counts:
            return
        total = sum(fail_counts.values())
        parts = ", ".join(f"{n}x {msg}" for msg, n in fail_counts.items())
        state.add_log(f"Crime run: {total} fail{'s' if total != 1 else ''} — {parts} (fail count: {state.agg_fail_count()}/3)")
        fail_counts.clear()

    for player in targets:
        if threshold and state.energy < threshold:
            _flush_fails()
            state.add_log(f"Energy {state.energy}% dropped below threshold {threshold}% — stopping.")
            return

        if not page.query_selector(_TARGET_INPUT):
            if not _back_to_target_input(crime, state):
                _flush_fails()
                state.add_log("Lost target input mid-loop. Aborting.")
                return

        page.fill(_TARGET_INPUT, player)
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

        result_soup = BeautifulSoup(page.content(), "html.parser")

        success_div = result_soup.find("div", id="success")
        if success_div:
            msg = success_div.get_text(strip=True)
            _flush_fails()
            state.add_log(f"Crime success vs {player}: {msg}")
            amounts = re.findall(r"\$([\d,]+)", msg)
            stolen = int(amounts[0].replace(",", "")) if amounts else 0
            _log_agg(state, crime, "success", player, msg, stolen or None)
            if stolen > 0:
                state._last_crime_victim = player
                state._last_crime_amount = stolen
                state.add_log(f"Stolen: ${stolen:,} from {player}")
            return

        fail_div = result_soup.find("div", id="fail")
        if fail_div:
            fail_msg = fail_div.get_text(strip=True)
            if "failed" in fail_msg.lower():
                state.record_agg_fail()
            fail_counts[fail_msg] = fail_counts.get(fail_msg, 0) + 1
            _log_agg(state, crime, _agg_fail_result(fail_msg), player, fail_msg)
            if "weapon" in fail_msg.lower():
                yield
                continue
            if crime == "hack" and "increased security" in fail_msg.lower():
                yield
                continue
            if crime == "hack" and "no money in their account" in fail_msg.lower():
                _hack_blacklist_add(player)
                state.add_log(f"No money in {player}'s account — added to the hack blacklist, "
                              f"moving on.")
                yield
                continue
            if crime in ("pickpocket", "mugging", "breaking") and "recently survived" in fail_msg.lower():
                yield
                continue
            if "doesn't exist" in fail_msg.lower() or "does not exist" in fail_msg.lower():
                yield
                continue
            if _MISSING_ITEM_RE.search(fail_msg):
                # e.g. "You need a Pistol to commit a Mugging!" — every target will
                # say the same; the task falls back to another crime (agg_crimes.py).
                state._agg_missing_item = (crime, fail_msg)
            _flush_fails()
            _nav(_u("/loggedin.asp?display=play"), state)
            return

        yield

    _flush_fails()
    state._agg_targets_exhausted = True
    state.add_log("All targets exhausted.")


def _interact_nav(crime: str, state: GameState) -> bool:
    """Navigate to agcrime.asp and select a crime for a single manual target.

    Like _nav_to_target_input but WITHOUT the side effect of disabling the
    aggravated-crimes automation when the crime isn't currently on the list —
    a one-off manual attempt must never touch the user's config.
    Returns True if the text target input is present.
    """
    page = browser.page()
    _nav(_u("/income/agcrime.asp"), state)
    if not page.query_selector(f"input[name='agcrime'][value='{crime}']"):
        return False
    browser.check_radio(page, f"input[name='agcrime'][value='{crime}']")
    page.click("input[type='submit'][name='B1']")
    page.wait_for_load_state("domcontentloaded")
    return bool(page.query_selector(_TARGET_INPUT))


def _interact_simple_crime(crime: str, target: str, state: GameState) -> dict:
    """One-shot pickpocket / mugging / hack against a single named target."""
    page = browser.page()
    if not _interact_nav(crime, state):
        if _check_cs_punishment(state):
            return {"ok": False, "message": f"Community service required before {crime}."}
        return {"ok": False, "message": f"'{crime}' is not available right now."}
    if not _check_session(state):
        return {"ok": False, "message": "Session expired — will re-login."}

    page.fill(_TARGET_INPUT, target)
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    soup = BeautifulSoup(page.content(), "html.parser")
    success_div = soup.find("div", id="success")
    if success_div:
        msg = success_div.get_text(strip=True)
        state.add_log(f"Interact {crime} vs {target}: {msg}")
        amounts = re.findall(r"\$([\d,]+)", msg)
        if amounts:
            state._last_crime_victim = target
            state._last_crime_amount = int(amounts[0].replace(",", ""))
        return {"ok": True, "message": msg}

    fail_div = soup.find("div", id="fail")
    if fail_div:
        msg = fail_div.get_text(strip=True)
        if "failed" in msg.lower():
            state.record_agg_fail()
        state.add_log(f"Interact {crime} vs {target}: {msg}")
        _nav(_u("/loggedin.asp?display=play"), state)
        return {"ok": False, "message": msg}

    return {"ok": False, "message": "No result parsed from the crime page."}


def _interact_breaking(target: str, state: GameState) -> dict:
    """One-shot Breaking & Entering against a single named target (mobile UA)."""
    page = browser.page()
    page.set_extra_http_headers({"User-Agent": _MOBILE_UA})
    try:
        _nav(_u("/income/agcrime.asp"), state)
        if not _check_session(state):
            return {"ok": False, "message": "Session expired — will re-login."}
        if not page.query_selector("input[name='agcrime'][value='breaking']"):
            if _check_cs_punishment(state):
                return {"ok": False, "message": "Community service required before B&E."}
            return {"ok": False, "message": "Breaking & Entering is not available right now."}
        browser.check_radio(page, "input[name='agcrime'][value='breaking']")
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")

        soup = BeautifulSoup(page.content(), "html.parser")
        select = soup.find("select", {"name": "breaking"})
        if not select:
            if _check_cs_punishment(state):
                return {"ok": False, "message": "Community service required before B&E."}
            return {"ok": False, "message": "No B&E target list available."}

        # Match the target by the option's visible text (owner name); fall back
        # to the value if the game keys options by name directly.
        match_val = None
        for o in select.find_all("option"):
            val = o.get("value")
            if not val:
                continue
            if o.get_text(strip=True).lower() == target.lower() or val.lower() == target.lower():
                match_val = val
                break
        if match_val is None:
            return {"ok": False, "message": f"{target} has no burglable apartment here."}

        page.select_option("select[name='breaking']", value=match_val)
        with _game_action_lock:
            page.click("input[type='submit'][name='B1'][value='Commit Crime']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

        soup = BeautifulSoup(page.content(), "html.parser")
        success_div = soup.find("div", id="success")
        if success_div:
            msg = success_div.get_text(strip=True)
            state.add_log(f"Interact B&E vs {target}: {msg}")
            amounts = re.findall(r"\$([\d,]+)", msg)
            if amounts:
                state._last_crime_victim = target
                state._last_crime_amount = int(amounts[0].replace(",", ""))
            return {"ok": True, "message": msg}
        fail_div = soup.find("div", id="fail")
        if fail_div:
            msg = fail_div.get_text(strip=True)
            if "failed" in msg.lower():
                state.record_agg_fail()
            state.add_log(f"Interact B&E vs {target}: {msg}")
            return {"ok": False, "message": msg}
        return {"ok": False, "message": "No result parsed from the B&E page."}
    finally:
        page.set_extra_http_headers({})


def handle_interact(action: Action, state: GameState):
    """Single manual player interaction requested from the Active players tab.
    Puts a {"ok", "message"} dict on the result queue."""
    rq = action.params.get("result_queue")
    crime  = action.params.get("crime", "")
    target = action.params.get("target", "")
    amount = int(action.params.get("amount", 0) or 0)

    def _reply(d):
        if rq is not None:
            rq.put(d)

    if not state.logged_in:
        _reply({"ok": False, "message": "Not logged in."})
        return
    if state.in_jail or state.in_hospital:
        _reply({"ok": False, "message": "Cannot act while in jail or hospital."})
        return
    if not target:
        _reply({"ok": False, "message": "No target specified."})
        return

    try:
        if crime == "transfer":
            if amount <= 0:
                _reply({"ok": False, "message": "Enter an amount greater than 0."})
                return
            ok, game_msg = _send_transfer(target, amount, state)
            msg = (f"Transferred ${amount:,} to {target}." if ok
                   else f"Transfer of ${amount:,} to {target} failed.")
            state.add_log(f"Interact: {msg}")
            _reply({"ok": ok, "message": game_msg or msg})
            return
        if crime == "breaking":
            _reply(_interact_breaking(target, state))
            return
        if crime in ("pickpocket", "mugging", "hack"):
            _reply(_interact_simple_crime(crime, target, state))
            return
        _reply({"ok": False, "message": f"Unknown interaction '{crime}'."})
    except Exception as e:
        state.add_log(f"Interact error ({crime} vs {target}): {e}")
        _reply({"ok": False, "message": f"Error: {e}"})


def handle_check_weapon(action: Action, state: GameState):
    crime = action.params["crime"]
    page = browser.page()
    page.goto(_u("/profile/default.asp"), wait_until="load", timeout=30000)
    parse_state(page.content(), browser.current_url(), state)

    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    weapons_div = soup.find("div", class_="showWeapons")
    if not weapons_div:
        state.add_log("Could not find weapons div.")
        return

    tables = weapons_div.find_all("table", class_="item_table")
    equipped_names = set()
    stash_slots = []

    for table in tables:
        header = table.find("div", style=lambda s: s and "ff9900" in s)
        if not header:
            continue
        slot_label = header.get_text(strip=True)
        item_td = table.find("td", class_="item_content")
        if not item_td:
            continue
        b_tag = item_td.find("b")
        if not b_tag:
            continue
        weapon_name = b_tag.get_text(strip=True)

        action_td = table.find("td", class_="item_content", align="center")
        if not action_td:
            tds = table.find_all("td", class_="item_content")
            action_td = tds[-1] if tds else None

        if "Hand" in slot_label:
            equipped_names.add(weapon_name)
        elif "Stash" in slot_label:
            carry_link = None
            if action_td:
                for a in action_td.find_all("a"):
                    if "Carry" in a.get_text() or "use" in a.get("href", ""):
                        carry_link = urls.BASE_URL + a["href"]
                        break
            if carry_link:
                stash_slots.append((weapon_name, carry_link))

    def _is_valid(name):
        if crime == "mugging":
            return name in MUGGING_WEAPONS
        return name not in BODY_PARTS

    if any(_is_valid(w) for w in equipped_names):
        state.add_log(f"Valid weapon already equipped for {crime}.")
        return

    for (wname, carry_url) in stash_slots:
        if _is_valid(wname):
            state.add_log(f"Equipping {wname} for {crime}.")
            browser.navigate(carry_url)
            _refresh_state(state)
            return

    state.add_log(f"No valid weapon found for {crime}.")

    state.add_log(f"No valid weapon found for {crime}. Skipping crime.")
    # Signal crime task to skip by marking no weapon — handled by AggCrimeTask resetting




_CONSUMABLE_NAMES = {
    "marijuana": "Marijuana",
    "cocaine":   "Cocaine",
    "ecstasy":   "Ecstasy",
    "acid":      "Acid",
    "speed":     "Speed",
    "pice":      "P / Ice",
    "heroin":    "Heroin",
}


def handle_consume(action: Action, state: GameState):
    consume_type = action.params["type"]
    count = int(action.params.get("count", 1))
    url = _u(f"/profile/consumables.asp?action=consume&type={consume_type}")
    display_name = _CONSUMABLE_NAMES.get(consume_type, consume_type.title())

    successes = 0
    failures = 0
    last_msg = ""

    for i in range(count):
        _nav(url, state)

        if "profile/default.asp" in browser.current_url():
            successes += 1
            last_msg = f"You successfully consumed the {display_name}!"
            if count == 1:
                state.add_log(f"Consume {display_name}: You successfully consumed the {display_name}!")
            continue

        soup = BeautifulSoup(browser.page().content(), "html.parser")
        msg_div = soup.find("div", id="success") or soup.find("div", id="fail")
        msg = msg_div.get_text(strip=True) if msg_div else "No result."
        last_msg = msg
        if msg_div and msg_div.get("id") == "success":
            successes += 1
        else:
            failures += 1
        if count == 1:
            state.add_log(f"Consume {display_name}: {msg}")

    if count > 1:
        summary = f"You successfully used {successes} x {display_name}."
        if failures:
            summary += f" ({failures} failed)"
        state.add_log(f"Consume {display_name}: {summary}")
    action_log.record(state, "consume", display_name, "success" if successes else "fail",
                      message=last_msg if count == 1 else f"Consumed {successes} of {count}",
                      count=count, consumed=successes, failed=failures,
                      reason=action.params.get("reason", ""))
    return successes


def handle_refresh_state(action: Action, state: GameState):
    if state.in_jail:
        _nav(_u("/jail/contraband.asp"), state)
    else:
        _nav(_u("/loggedin.asp?display=play"), state)


def handle_payback(action: Action, state: GameState):
    amount = action.params["amount"]
    target = action.params["target"]
    page = browser.page()

    _nav(_u("/income/bank.asp?option=transfers"), state)
    if not _check_session(state):
        return

    page.fill("input[name='transferamount']", str(amount))
    page.fill("input[name='transfername']", target)
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")

    soup = BeautifulSoup(page.content(), "html.parser")
    result_text = soup.get_text()

    if "Your transfer was blocked due to possible spam!" in result_text:
        state.add_log(f"Payback to {target} blocked as spam — skipping.")
        return

    _refresh_state(state)
    state.add_log(f"Payback sent: ${amount:,} to {target}.")
    action_log.record_payback(state, target, amount)


def handle_crossroad(action: Action, state: GameState):
    """Resolve a Career Crossroad page.

    The page offers two radios: the first is the *current* career, the second the
    *new* career. Picks per the configured selection and submits."""
    selection = action.params.get("selection", "current")
    page = browser.page()
    if "crossroad.asp" not in browser.current_url():
        return

    radios = page.query_selector_all("input[name='option']")
    if len(radios) < 2:
        state.add_log(f"Career crossroad: expected 2 options, found {len(radios)} — skipping.")
        return

    idx = 0 if selection == "current" else 1
    soup = BeautifulSoup(page.content(), "html.parser")
    label_el = soup.find("label", {"for": "one" if idx == 0 else "two"})
    career = label_el.get_text(strip=True) if label_el else ("current" if idx == 0 else "new")

    radios[idx].click()
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    state.add_log(f"Career crossroad: chose {'current' if idx == 0 else 'new'} career ({career}).")


def handle_probe_agcrime(action: Action, state: GameState):
    """Navigate to agcrime.asp — if it redirects, CS is still required; if it loads, CS is done."""
    _nav(_u("/income/agcrime.asp"), state)
    url = browser.current_url()
    if "/income/agcrime.asp" in url:
        # Loaded fine — CS no longer blocking
        state.cs_sentence = 0
    else:
        # Redirected — still blocked; refresh sentence count from page
        _check_cs_punishment(state)


def _select_radio(page, name: str, value: str) -> bool:
    """Select a radio button. Playwright's check() fails when the page's own
    script doesn't let the click stick ("Clicking the checkbox did not change
    its state"), so fall back to setting it in the page and firing the events
    a click would. Returns True if the radio ends up selected."""
    sel = f"input[name='{name}'][value='{value}']"
    try:
        browser.check_radio(page, sel, timeout=5000)
        return True
    except Exception:
        return False


def _radio_label(radio) -> str:
    """Human-readable text for a radio option: its <label>, else the text of
    the row it sits in, else its value."""
    try:
        rid = radio.get("id")
        if rid:
            lab = radio.find_parent().find("label", attrs={"for": rid}) if radio.find_parent() else None
            if lab is None:
                root = radio
                while root.parent is not None:
                    root = root.parent
                lab = root.find("label", attrs={"for": rid})
            if lab and lab.get_text(strip=True):
                return lab.get_text(" ", strip=True)
        lab = radio.find_parent("label")
        if lab and lab.get_text(strip=True):
            return lab.get_text(" ", strip=True)
        # Text right after the radio, up to the next option or line break.
        parts = []
        for sib in radio.next_siblings:
            name = getattr(sib, "name", None)
            if name == "input" or (name and sib.find("input")):
                break
            if name == "br":
                if parts:
                    break
                continue
            text = sib.get_text(" ", strip=True) if name else str(sib).strip()
            if text:
                parts.append(text)
        if parts:
            return re.sub(r"\s+", " ", " ".join(parts))[:120]
        # The table row holding only this option.
        row = radio.find_parent("tr")
        if row and len(row.find_all("input", attrs={"type": "radio"})) == 1 and row.get_text(strip=True):
            return re.sub(r"\s+", " ", row.get_text(" ", strip=True))[:120]
    except Exception:
        pass
    return radio.get("value", "")


def _submit_comservice_form(page, state: GameState, label: str, category: str = "",
                            service: str = "", **detail):
    """Submit the community service form and log the game's success/fail box.
    With `category`, the outcome is also recorded in the action history under
    `service` (the option that was done)."""
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    soup = BeautifulSoup(page.content(), "html.parser")
    ok = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    if fail:
        msg = fail.get_text(' ', strip=True)
        state.add_log(f"{label}: failed — {msg}")
        if category:
            action_log.record(state, category, service, "fail", message=msg, **detail)
    elif ok:
        msg = ok.get_text(' ', strip=True)
        state.add_log(f"{label}: {msg}")
        if category:
            action_log.record(state, category, service, "success", message=msg, **detail)
    elif category:
        action_log.record(state, category, service, "success",
                          message="Submitted (no result message)", **detail)


def handle_community_service(action: Action, state: GameState):
    in_home = action.params["in_home_city"]
    page = browser.page()
    _nav(_u("/income/communityservice.asp"), state)

    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")

    if in_home:
        options = soup.find_all("input", attrs={"name": "comservice", "type": "radio"})
        if not options:
            state.add_log("No community service options found.")
            return
        last = options[-1]
        if not _select_radio(page, "comservice", last["value"]):
            state.add_log(f"Community service (home city): couldn't select '{last['value']}' — not submitting.")
            return
        service = _radio_label(last)
        where = "home"
        state.add_log(f"Community service (home city): {service}")
    else:
        options = soup.find_all("input", attrs={"name": "csinothercities", "type": "radio"})
        if not options:
            c = cfg.load()
            c.setdefault("away_action", {})["type"] = ""
            cfg.save(c)
            import settings_rev; settings_rev.bump()
            state.add_log("No community service options found (away city) — away action set to None.")
            return
        last = options[-1]
        if not _select_radio(page, "csinothercities", last["value"]):
            state.add_log(f"Community service (away city): couldn't select '{last['value']}' — not submitting.")
            return
        service = _radio_label(last)
        where = "away"
        state.add_log(f"Community service (away city): {service}")

    _submit_comservice_form(page, state, "Community service", category="community_service",
                            service=service, option=last["value"], where=where,
                            punishment=state.cs_sentence > 0)


_DOG_TRAIN_VALUES = {"walkdog", "throwstick", "givebone"}


def handle_do_dog_trains(action: Action, state: GameState):
    """Dog trains — reuses the community-service page. Picks a random dog option.
    If the player has no dog, disables the relevant toggle by context."""
    import random
    context = action.params.get("context", "home")  # "home" | "away"
    page = browser.page()
    _nav(_u("/income/communityservice.asp"), state)
    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    options = [o for o in soup.find_all("input", attrs={"name": "comservice", "type": "radio"})
               if o.get("value") in _DOG_TRAIN_VALUES]

    if not options:
        msg = "Dog trains: no dog options found — player has no dog."
        state.add_log(msg)
        c = cfg.load()
        if context == "away":
            c.setdefault("away_action", {})["type"] = ""
            state.add_log("Dog trains: away action set to None.")
        else:
            c.setdefault("action", {})["enabled"] = False
            state.add_log("Dog trains: actions disabled.")
        cfg.save(c)
        import settings_rev; settings_rev.bump()
        _notify(state, "dog_trains_unavailable", msg)
        return

    choice = random.choice(options)
    val = choice.get("value", "")
    if not _select_radio(page, "comservice", val):
        state.add_log(f"Dog trains: couldn't select '{val}' — not submitting.")
        return
    service = _radio_label(choice)
    state.add_log(f"Dog trains: {service}")
    _submit_comservice_form(page, state, "Dog trains", category="dog_train",
                            service=service, option=val, where=context)


def handle_fire_duties(action: Action, state: GameState):
    page = browser.page()
    _nav(_u("/income/fireduties.asp"), state)

    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    options = soup.find_all("input", attrs={"name": "comservice", "type": "radio"})
    if not options:
        state.add_log("No fire duties options found.")
        return

    last = options[-1]
    browser.check_radio(page, f"input[name='comservice'][value='{last['value']}']")

    page.click("input[type='submit'][name='B2']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    _record_page_result(state, "fire_duty", last["value"], f"Fire duties: {last['value']}")


# ---------------------------------------------------------------------------
# Automations page action queue (community service / dog training / drug manufacturing)
# ---------------------------------------------------------------------------

def _automation_submit(page, selector: str, state: GameState):
    """Press a button on the automations page and re-read the page it returns."""
    import automations as am
    with _game_action_lock:
        # The form posts back to automations.asp — wait for that reload, not the old page.
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            page.click(selector)
    _refresh_state(state)
    return am.parse_page(page.content())


def _automation_form(schedule_action: str) -> str:
    return f"form:has(input[name='schedule_action'][value='{schedule_action}'])"


def handle_automation_queue(action: Action, state: GameState):
    """Keep the game's automations queue filled with the chosen action.

    identifier "" clears the entries the bot queued earlier (the action was
    changed away from a queue mode). Otherwise: poll the JSON status feed, and
    only when the queue is low, idle, unverified or must be paused, load the
    page to cancel entries for other actions, pause/resume, and top up to
    `batch` queued actions. Fills action.params["result"] with next_poll
    (seconds), verified and unavailable for the task."""
    import automations as am
    want = action.params.get("identifier", "")
    label = action.params.get("label", "Automations")
    batch = max(1, min(am.QUEUE_CAP, int(action.params.get("batch") or am.DEFAULT_BATCH)))
    hold = bool(action.params.get("hold", False))
    res = action.params.get("result")
    if res is None:
        res = {}
    res["next_poll"] = 120

    # 1. Cheap check: the status feed the page itself polls every 5s.
    if want and res.get("verified") and not action.params.get("force_page"):
        st = None
        try:
            resp = browser.page().request.get(_u(am.STATUS_PATH), timeout=15000)
            st = am.parse_status(resp.text()) if resp.ok else None
        except Exception:
            st = None
        if st and st["ok"]:
            active = st["status"] == "active"
            if active and not hold and st["queued"] > am.REFILL_AT:
                res["next_poll"] = am.next_poll_seconds(st["queued"], st["seconds"])
                res["last_status"] = "active"
                return
            if hold and not active and res.get("held"):
                res["next_poll"] = 60
                return

    # 2. Load the page (the game rejects form posts that don't follow a page load).
    page = browser.page()
    _nav(_u(am.PAGE_PATH), state)
    if not _check_session(state):
        return
    if am.PAGE_PATH not in browser.current_url():
        state.add_log(f"{label}: the Automations page didn't open — retrying in 30 minutes.")
        res["next_poll"] = 1800
        return
    pg = am.parse_page(page.content())
    owned = am.load_owned()

    if not want:
        stale = am.stale_rows(pg, "", only_names=owned)
        for row in stale:
            pg = _automation_submit(
                page, f"form:has(input[name='schedule_entry_id'][value='{row['id']}']) button[type='submit']", state)
            state.add_log(f"Automations: removed '{row['name']}' from the queue (action changed).")
        am.save_owned(set())
        res["done"] = True
        return

    want_name = pg["options"].get(want, "")
    if not pg["has_add_form"] or not want_name:
        if not res.get("unavailable"):
            state.add_log(f"{label}: not offered on the Automations page — nothing queued. "
                          f"Checking again in 30 minutes.")
        res["unavailable"] = True
        res["next_poll"] = 1800
        return
    res["unavailable"] = False

    # Entries for any other action go: the bot's chosen action owns the queue.
    for row in am.stale_rows(pg, want_name):
        pg = _automation_submit(
            page, f"form:has(input[name='schedule_entry_id'][value='{row['id']}']) button[type='submit']", state)
        state.add_log(f"Automations: removed '{row['name']}' ({row['done']}/{row['total']}) — "
                      f"the bot's action is now '{want_name}'.")
    res["verified"] = True

    if hold:
        if pg["status"] == "active" and "pause" in pg["hero_actions"]:
            pg = _automation_submit(page, f"{_automation_form('pause')} button[type='submit']", state)
            why = "for Auto Jail Time" if state.auto_jail_hold else "to keep the action timer free"
            if pg["status"] == "active":
                state.add_log(f"{label}: couldn't pause the automations queue {why}"
                              + (f" — {pg['flash'][1]}" if pg["flash"][1] else "") + ". Retrying in 1 minute.")
                res["held"] = True  # retried on the 1-minute poll, not every scheduler tick
            else:
                state.add_log(f"{label}: paused the automations queue {why}.")
                res["paused_by_bot"] = True
                res["held"] = True
        else:
            res["held"] = True
        res["next_poll"] = 60
        return
    res["held"] = False

    if pg["queued"] <= am.REFILL_AT:
        count = min(batch - pg["queued"], pg["max_add"] or am.QUEUE_CAP)
        if count >= 1:
            before = pg["queued"]
            form = _automation_form("add")
            page.select_option(f"{form} select[name='schedule_action_identifier']", want)
            # The page's own change handler sets the selection mode; set it too in
            # case the event didn't fire.
            mode = pg["modes"].get(want, "specific")
            page.eval_on_selector(f"{form} input[name='schedule_selection_mode']",
                                  "(el, v) => { el.value = v; }", mode)
            page.fill(f"{form} input[name='schedule_count']", str(count))
            pg = _automation_submit(page, f"{form} button[type='submit']", state)
            ok, msg = pg["flash"]
            if pg["queued"] > before:
                owned.add(want_name)
                am.save_owned(owned)
                state.add_log(f"{label}: queued {count}x '{want_name}' ({pg['queued']} in the queue).")
                action_log.record(state, "automation_queue", want_name, "success",
                                  message=f"Queued {count}")
            else:
                state.add_log(f"{label}: queueing {count}x '{want_name}' didn't take"
                              + (f" — {msg}" if ok is not None and msg else ".") + " Retrying in 10 minutes.")
                res["next_poll"] = 600
                return

    resume = next((a for a in pg["hero_actions"] if a in ("resume", "unpause", "start")), "")
    # Resume a queue the bot paused, or one the game stopped while the
    # character is back home and free (away/jail blocks are the game's).
    if (pg["status"] != "active" and resume and pg["queued"] > 0
            and (res.get("paused_by_bot") or (state.in_home_city() and not state.in_jail))):
        pg = _automation_submit(page, f"{_automation_form(resume)} button[type='submit']", state)
        if pg["status"] == "active":
            state.add_log(f"{label}: resumed the automations queue"
                          + (" (action timer hold released)." if res.get("paused_by_bot") else "."))
        elif not res.get("resume_failed"):
            state.add_log(f"{label}: tried to resume the automations queue — "
                          f"{pg['flash'][1] or pg['blocker'] or 'it is still not running'}.")
        res["resume_failed"] = pg["status"] != "active"
        res["paused_by_bot"] = False

    if pg["status"] != "active" and pg["blocker"] and pg["blocker"] != res.get("last_blocker"):
        state.add_log(f"{label}: queue not running — {pg['blocker']}.")
    res["last_blocker"] = pg["blocker"]
    res["last_status"] = pg["status"]
    if pg["status"] == "active":
        res["next_poll"] = am.next_poll_seconds(pg["queued"], pg["seconds"])
    else:
        res["next_poll"] = 300


# The business management page that holds the Collect Profit form.
_BUSINESS_COLLECT_URLS = ("/business/manage.asp?display=manage",)


def _parse_collect_form(html: str) -> "list[dict]":
    """Rows of the Collect Profit form: business name, the id its checkbox
    posts, and the amount in its "Amount to collect" box. Empty when the page
    has no such form."""
    soup = BeautifulSoup(html, "html.parser")
    hidden = soup.find("input", attrs={"type": "hidden", "name": "display", "value": "collect"})
    form = hidden.find_parent("form") if hidden else None
    if form is None:
        return []
    rows = []
    for box in form.find_all("input", attrs={"type": "checkbox", "name": "collect"}):
        bid = (box.get("value") or "").strip()
        tr = box.find_parent("tr")
        if not bid or tr is None:
            continue
        amt_input = form.find("input", attrs={"name": f"iamount{bid}"})
        raw = (amt_input.get("value") if amt_input else "") or ""
        try:
            amount = int(raw.replace(",", "").replace("$", "").strip() or 0)
        except ValueError:
            amount = 0
        cells = tr.find_all("td")
        name = cells[0].get_text(" ", strip=True) if cells else f"Business {bid}"
        rows.append({"id": bid, "name": name, "amount": amount})
    return rows


def handle_poll_agg_list(action: Action, state: GameState):
    """Load agcrime.asp so parse_state records which agg crimes are offered."""
    _nav(_u("/income/agcrime.asp"), state)
    _check_session(state)


def handle_collect_business_profit(action: Action, state: GameState):
    """Collect profit from every business whose "Amount to collect" is above 0.
    Loads the page first (the game rejects blind POSTs), ticks those rows and
    presses Collect Profit. Rows at 0 or below are left unticked, since a
    negative amount would deposit money into the business."""
    page = browser.page()
    rows = None
    for path in _BUSINESS_COLLECT_URLS:
        _nav(_u(path), state)
        if not _check_session(state):
            return
        html = page.content()
        if BeautifulSoup(html, "html.parser").find(
                "input", attrs={"type": "hidden", "name": "display", "value": "collect"}):
            rows = _parse_collect_form(html)
            break
    if rows is None:
        state.add_log("Business collection: couldn't find the Collect Profit page.")
        return

    due = [r for r in rows if r["amount"] > 0]
    if not due:
        _dbg(state, f"Business collection: nothing to collect ({len(rows)} business(es)).")
        return

    for r in due:
        browser.check_radio(page, f"input[type='checkbox'][name='collect'][value='{r['id']}']")
    form = page.locator("form:has(input[type='hidden'][name='display'][value='collect'])").first
    with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
        form.locator("input[type='submit'][name='B1']").first.click()
    _refresh_state(state)

    names = ", ".join(r["name"] for r in due)
    total = sum(r["amount"] for r in due)
    ok, msg = _game_result_message(page.content())
    if ok is False:
        state.add_log(f"Business collection failed ({names}) — {msg}")
        action_log.record(state, "business_collect", "collect", "fail",
                          target=names, message=msg)
        return
    state.add_log(f"Business collection: collected ${total:,} from {names}"
                  + (f" — {msg}" if ok and msg else "."))
    action_log.record(state, "business_collect", "collect", "success",
                      target=names, amount=total, message=msg if ok else "",
                      businesses={r["name"]: r["amount"] for r in due})


def _record_page_result(state: GameState, category: str, kind: str, label: str,
                        target: str = "", **detail) -> bool:
    """Read the game's #success / #fail box after a submit, write it to the text
    log as "<label> — <message>" (or "<label> failed — ...") and record it in
    the bot history. A page with neither box counts as done. Returns False only
    on a #fail box."""
    ok, msg = _game_result_message(state.page_html or browser.page().content())
    if ok is False:
        state.add_log(f"{label} failed — {msg}")
    else:
        state.add_log(f"{label}" + (f" — {msg}" if ok and msg else "."))
    action_log.record(state, category, kind, "fail" if ok is False else "success",
                      target=target, message=msg if ok is not None else "", **detail)
    return ok is not False


def _action_fallback(state: GameState, reason: str):
    c = cfg.load()
    fallback = c.get("action", {}).get("fallback_action", "")
    if fallback:
        c["action"]["type"] = fallback
        c["action"]["sub_option"] = ""
        c["action"]["fallback_action"] = ""
        cfg.save(c)
        import settings_rev; settings_rev.bump()
        state.add_log(f"{reason} — switched action to '{fallback}'.")
    else:
        c["action"]["enabled"] = False
        cfg.save(c)
        import settings_rev; settings_rev.bump()
        state.add_log(f"{reason} — disabling actions.")
    # Rebuild the scheduler so the old action task is dropped and the fallback
    # one created — saving config alone doesn't change the running task list.
    import bot as _bot
    _bot.request_reload()


def handle_career_training(action: Action, state: GameState):
    url = action.params["url"]
    career = action.params["career"]
    page = browser.page()
    _nav(url, state)

    if not _check_session(state):
        return

    # Redirect to local.asp means the training centre is unavailable
    if "/localcity/local.asp" in browser.current_url():
        soup = BeautifulSoup(page.content(), "html.parser")
        fail = soup.find("div", id="fail") or soup.find("div", class_="info red")
        msg = fail.get_text(strip=True) if fail else "Training centre unavailable."
        _action_fallback(state, f"Career training: {msg}")
        return

    soup = BeautifulSoup(page.content(), "html.parser")

    # Parse current training count from page text e.g. "Current Customs trains: 4"
    import re as _re
    page_text = soup.get_text(" ")
    train_match = _re.search(r"Current \w+ trains?:\s*(\d+)", page_text, _re.I)
    current_trains = int(train_match.group(1)) if train_match else None
    if current_trains is not None:
        state.add_log(f"Career training ({career}): current trains = {current_trains}.")

    # Stop-at-14 check
    stop_at_14 = cfg.load().get("action", {}).get("career_training_stop_at_14", False)
    if stop_at_14 and current_trains is not None and current_trains >= 14:
        _action_fallback(state, f"Career training: reached {current_trains} trains (stop-at-14)")
        return

    select = soup.find("select", attrs={"name": "action"})
    if not select:
        state.add_log(f"Career training form not found for {career}.")
        return

    options = select.find_all("option")
    enroll_opt = None
    study_opt = None
    for opt in options:
        val = opt.get("value", "")
        text = opt.get_text(strip=True).lower()
        if val == "Yes" or "continue" in text or "study" in text:
            study_opt = val
        if "accept" in val or "begin training" in text:
            enroll_opt = val

    chosen = study_opt or enroll_opt
    if not chosen:
        state.add_log(f"No valid training option found for {career}.")
        return

    page.select_option("select[name='action']", chosen)
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    _record_page_result(state, "career_training", career, f"Career training submitted for {career}",
                        enrolled=chosen == enroll_opt and chosen != study_opt)


def handle_university(action: Action, state: GameState):
    import re as _re
    from tasks.university import DEGREES as _DEGREES
    url = action.params["url"]
    degree_cfg = action.params.get("degree", "")  # empty = all degrees in order
    page = browser.page()
    _nav(url, state)

    if not _check_session(state):
        return

    def _submit(value: str):
        page.select_option("select[name='action']", value)
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

    # Walk the university flow in one run: select degree → accept enrollment → study.
    # Each stage re-parses the resulting page so we don't rely on separate task cycles.
    for _step in range(4):
        soup = BeautifulSoup(page.content(), "html.parser")
        select = soup.find("select", attrs={"name": "action"})
        if not select:
            if _step == 0 and "university.asp" in browser.current_url():
                # The university page renders no degree form once every
                # degree has been completed.
                _action_fallback(state, "University: no degree form (all degrees completed)")
            else:
                state.add_log("University: form not found.")
            return
        options = {opt.get("value", ""): opt.get_text(strip=True) for opt in select.find_all("option")}

        # --- Studying page: already enrolled, just study ---
        if "Yes" in options:
            _submit("Yes")
            soup2 = BeautifulSoup(page.content(), "html.parser")
            ok_div = soup2.find("div", id="success")
            fail_div = soup2.find("div", id="fail")
            studying = degree_cfg or ""
            if fail_div:
                fail_msg = fail_div.get_text(' ', strip=True)
                state.add_log(f"University: study failed — {fail_msg}")
                action_log.record(state, "university", "study", "fail", target=studying, message=fail_msg)
                return
            # "You have studied further towards your Science degree! (6 of 15 studies)"
            holder = soup2.find("div", id="study_holder")
            holder_text = holder.get_text(" ", strip=True) if holder else ""
            prog = _re.search(r"towards your (\w+) degree.*?\((\d+)\s+of\s+(\d+)\s+stud",
                              holder_text, _re.I | _re.S)
            if prog:
                p_name = prog.group(1).capitalize()
                p_name = next((d for d in _DEGREES if d.lower() == p_name.lower()), p_name)
                p_done, p_total = int(prog.group(2)), int(prog.group(3))
                studying = studying or p_name
                c = cfg.load()
                c.setdefault("university", {})["progress"] = {
                    "degree": p_name, "done": p_done, "total": p_total}
                cfg.save(c)
                msg = f"{p_name} {p_done}/{p_total} studies"
                action_log.record(state, "university", "study", "success", target=p_name, message=msg)
                state.add_log(f"University: studied {p_name} ({p_done} of {p_total} studies).")
                return
            else:
                action_log.record(state, "university", "study", "success", target=studying,
                                  message=ok_div.get_text(' ', strip=True) if ok_div else "")
            result = f" — {ok_div.get_text(' ', strip=True)}" if ok_div else ""
            page_text = soup2.get_text(" ").lower()
            if any(w in page_text for w in ("congratulations", "completed", "graduated", "degree awarded")):
                degree_match = _re.search(r"degree in (\w+)", page_text, _re.I)
                completed_name = degree_match.group(1).capitalize() if degree_match else None
                if not completed_name:
                    # Final study page doesn't show "(N of M studies)"; fall back
                    # to the degree we last saw progress for.
                    completed_name = (cfg.load().get("university", {})
                                      .get("progress", {}).get("degree")) or None
                if completed_name:
                    canonical = next((d for d in _DEGREES if d.lower() == completed_name.lower()), completed_name)
                    c = cfg.load()
                    completed = c.setdefault("university", {}).setdefault("completed", [])
                    if canonical not in completed:
                        completed.append(canonical)
                    c["university"].pop("progress", None)
                    cfg.save(c)
                    state.add_log(f"University: completed {canonical} degree{result or '.'}")
                    action_log.record(state, "university", "degree", "success", target=canonical,
                                      message=f"Completed {canonical} degree")
                else:
                    state.add_log(f"University: studied{result or '.'}")
            elif ok_div:
                state.add_log(f"University: studied{result}")
            else:
                state.add_log("University: studied (no success/fail message on the result page).")
            return

        # --- Enrollment confirmation page: accept the degree ---
        accept_val = next((v for v in options if v.lower().startswith("accept")), None)
        if accept_val:
            page_text = soup.get_text(" ")
            fee_match = _re.search(r"\$([0-9,]+)", page_text)
            if fee_match:
                fee = int(fee_match.group(1).replace(",", ""))
                if (state.clean_money or 0) < fee:
                    needed = fee - (state.clean_money or 0)
                    state.add_log(f"University: need ${fee:,} to enroll, withdrawing ${needed:,}.")
                    handle_withdraw(Action("withdraw", amount=needed), state)
                    if (state.clean_money or 0) < fee:
                        _set_university_funds_cooldown(fee)
                        state.add_log(
                            f"University: insufficient funds after withdrawal — waiting "
                            f"{UNIVERSITY_FUNDS_COOLDOWN // 60} min (or until ${fee:,} on hand).")
                        return
            clear_university_funds_cooldown()
            _submit(accept_val)
            state.add_log(f"University: enrolled ({accept_val}).")
            continue  # re-parse — should now be the studying page

        # --- Initial selection page: pick the degree to study ---
        c = cfg.load()
        completed = c.get("university", {}).get("completed", [])
        if degree_cfg:
            canonical = next(
                (d for d in _DEGREES
                 if d.lower() == degree_cfg.lower() or d.lower()[:5] == degree_cfg.lower()[:5]),
                degree_cfg,
            )
            if canonical in completed:
                _action_fallback(state, f"University: '{canonical}' already completed")
                return
        else:
            # Selector page only shows uncompleted degrees — pick the first one in our order
            canonical = next(
                (d for d in _DEGREES
                 if any(v.lower() == d.lower() or options[v].lower() == d.lower() for v in options)),
                None,
            )
            if canonical is None:
                _action_fallback(state, "University: all degrees completed")
                return

        match = next(
            (v for v in options
             if v.lower() == canonical.lower() or options[v].lower() == canonical.lower()),
            None,
        )
        if not match:
            _action_fallback(state, f"University: degree '{canonical}' not available on selector")
            return
        _submit(match)
        state.add_log(f"University: selected {canonical} course.")
        continue  # re-parse — should now be the enrollment confirmation page


def handle_training_centre(action: Action, state: GameState):
    from tasks.training_centre import TRAINING_COSTS
    discipline = action.params["discipline"]
    url = action.params["url"]
    cost = TRAINING_COSTS.get(discipline, 0)
    page = browser.page()
    _nav(url, state)

    if not _check_session(state):
        return

    if "/localcity/local.asp" in browser.current_url():
        soup = BeautifulSoup(page.content(), "html.parser")
        fail = soup.find("div", id="fail") or soup.find("div", class_="info red")
        msg = fail.get_text(strip=True) if fail else "Training centre unavailable."
        _action_fallback(state, f"Training centre: {msg}")
        return

    soup = BeautifulSoup(page.content(), "html.parser")

    holder = soup.find("div", id="holder_content")
    if holder and "no more training to complete" in holder.get_text(" ").lower():
        _action_fallback(state, "Training centre: no more training to complete")
        return

    select = soup.find("select", attrs={"name": "action"})
    if not select:
        state.add_log("Training centre: form not found.")
        return

    options = {opt.get("value", ""): opt.get_text(strip=True) for opt in select.find_all("option")}

    # Already training page: "Yes, I would like to train"
    if "Yes" in options and discipline not in options:
        page.select_option("select[name='action']", "Yes")
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)
        _record_page_result(state, "training_centre", discipline,
                            f"Training centre: continued training in {discipline}")
        return

    # Enrollment confirmation page (accept option present) — ensure funds, enrol, then re-nav
    accept_val = next((v for v in options if v.startswith("accept")), None)
    if accept_val:
        if (state.clean_money or 0) < cost:
            min_cash = int(cfg.load().get("misc", {}).get("min_cash_on_hand", 0))
            needed = cost - (state.clean_money or 0) + min_cash
            state.add_log(f"Training centre: need ${cost:,}, withdrawing ${needed:,}.")
            handle_withdraw(Action("withdraw", amount=needed), state)
            if (state.clean_money or 0) < cost:
                state.add_log("Training centre: insufficient funds after withdrawal — skipping.")
                return
            _nav(url, state)
        page.select_option("select[name='action']", accept_val)
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)
        _record_page_result(state, "training_centre", discipline,
                            f"Training centre: enrolled in {discipline}", enrolled=True)
        return

    # Page 1: discipline selection — pick the configured discipline
    if discipline in options:
        page.select_option("select[name='action']", discipline)
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

        # Now on the confirmation page — ensure funds, enrol
        soup2 = BeautifulSoup(page.content(), "html.parser")
        select2 = soup2.find("select", attrs={"name": "action"})
        if select2:
            accept_val2 = next(
                (opt.get("value", "") for opt in select2.find_all("option")
                 if opt.get("value", "").startswith("accept")),
                None,
            )
            if accept_val2:
                if (state.clean_money or 0) < cost:
                    min_cash = int(cfg.load().get("misc", {}).get("min_cash_on_hand", 0))
                    needed = cost - (state.clean_money or 0) + min_cash
                    state.add_log(f"Training centre: need ${cost:,}, withdrawing ${needed:,}.")
                    handle_withdraw(Action("withdraw", amount=needed), state)
                    if (state.clean_money or 0) < cost:
                        state.add_log("Training centre: insufficient funds after withdrawal — skipping.")
                        return
                    _nav(url, state)
                page.select_option("select[name='action']", accept_val2)
                with _game_action_lock:
                    page.click("input[type='submit'][name='B1']")
                    page.wait_for_load_state("domcontentloaded")
                _refresh_state(state)
                _record_page_result(state, "training_centre", discipline,
                                    f"Training centre: enrolled in {discipline}", enrolled=True)
                return
            else:
                state.add_log("Training centre: no accept option found on confirmation page.")
                return
        state.add_log(f"Training centre: submitted {discipline}.")
        return

    _action_fallback(state, f"Training centre: discipline '{discipline}' not available in selector")


def _send_transfer(recipient: str, amount: int, state: GameState) -> "tuple[bool, str]":
    """Transfer money on bank.asp. Returns (success, the game's success/fail text)."""
    page = browser.page()
    _nav(_u("/income/bank.asp?option=transfers"), state)
    if not _check_session(state):
        return False, "Session expired."
    page.fill("input[name='transferamount']", str(amount))
    page.fill("input[name='transfername']", recipient)
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    soup = BeautifulSoup(page.content(), "html.parser")
    success = soup.find("div", id="success")
    if success:
        state.add_log(f"Transfer sent: ${amount:,} to {recipient}.")
        return True, success.get_text(" ", strip=True)
    fail = soup.find("div", id="fail")
    msg = fail.get_text(" ", strip=True) if fail else "Unknown error"
    state.add_log(f"Transfer failed to {recipient}: {msg}")
    return False, msg


def _do_transfer(recipient: str, amount: int, state: GameState) -> bool:
    """Returns True if transfer succeeded, False otherwise."""
    return _send_transfer(recipient, amount, state)[0]


def _get_public_business_owner(business_name: str, state: GameState) -> "str | None":
    job = PUBLIC_JOB_MAP.get(business_name)
    if not job:
        # Loosen to city-prefixed names, e.g. "Auckland Bank Tills" → "Bank Tills"
        matched = _match_public_business(business_name, PUBLIC_JOB_MAP.keys())
        job = PUBLIC_JOB_MAP.get(matched) if matched else None
    if not job:
        state.add_log(f"No job mapping for {business_name}.")
        return None
    # The owner is whoever holds the top job in the city where the robbery
    # was performed (the bot's current city), not necessarily its home city.
    city = state.current_city or state.home_city
    browser.page().goto(_u("/skin/updateusers.php?q=1"), wait_until="domcontentloaded", timeout=15000)
    try:
        data = json.loads(browser.page().inner_text("body"))
    except Exception:
        state.add_log("Failed to parse users for public business payback.")
        return None
    # The top-job title appears in userOccupation for most careers, but in
    # userRank for Customs (occupation is the generic "Customs", so the
    # Airport's Commissioner-General is only visible there) — match either.
    owner = next(
        (p["userName"] for p in data
         if (p.get("userHomeCity") or "").strip() == city
         and ((p.get("userOccupation") or "").strip() == job
              or (p.get("userRank") or "").strip() == job)),
        None,
    )
    if not owner:
        state.add_log(f"No {job} found in {city} for payback.")
    return owner


def _get_private_business_owner(business_name: str, state: GameState) -> "str | None":
    _nav(_u("/business/business.asp"), state)
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    for row in soup.select("table tr"):
        cells = row.find_all("td", class_="display_border")
        if len(cells) >= 2 and cells[0].get_text(strip=True) == business_name:
            a = cells[1].find("a")
            if a:
                return a.get_text(strip=True)
            break
    state.add_log(f"Owner of {business_name} not found (may be Hidden).")
    return None


def handle_armed_robbery(action: Action, state: GameState):
    """Drains _armed_robbery_steps() to completion — unchanged inline behaviour."""
    for _ in _armed_robbery_steps(action, state):
        pass


def _armed_robbery_steps(action: Action, state: GameState):
    """Generator form — yields once per retry attempt so a driver (see
    tasks/agg_crimes.py) can interleave other work between attempts instead of
    blocking for the whole run."""
    agg_private = action.params.get("agg_private", False)
    agg_drug_house = action.params.get("agg_drug_house", False)
    threshold = action.params.get("threshold", 0)

    page = browser.page()

    # Navigate to agcrime.asp and submit the armed robbery form
    _nav(_u("/income/agcrime.asp"), state)
    if not _check_session(state):
        return
    if state.in_jail:
        state.add_log("In jail — aborting armed robbery.")
        return
    if threshold and state.energy < threshold:
        state.add_log(f"Energy {state.energy}% dropped below threshold {threshold}% — aborting.")
        return
    if not page.query_selector("input[name='agcrime'][value='armed']"):
        _crime_not_offered(state, "armed")
        return
    browser.check_radio(page, "input[name='agcrime'][value='armed']")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    if state.in_hospital:
        state.add_log("Armed robbery: redirected to hospital — injured by falling debris. Tasks paused until release.")
        return

    if _check_cs_punishment(state):
        return

    check_other_tasks = action.params.get("check_other_tasks")
    pass_num = 0

    while True:
        pass_num += 1
        for attempt in range(ARMED_MAX_RETRIES):
            if attempt > 0 or pass_num > 1:
                time.sleep(5)
                page.once("dialog", lambda d: d.accept())
                page.reload(wait_until="domcontentloaded")
                _refresh_state(state)

            soup = BeautifulSoup(page.content(), "html.parser")
            select = soup.find("select", attrs={"name": "armed"})
            if not select:
                state.add_log("Armed robbery: business select not found.")
                _nav(_u("/loggedin.asp?display=play"), state)
                return

            target = None
            own_blacklist = _armed_blacklist()
            for option in select.find_all("option"):
                raw = option.get_text(strip=True)
                value = option.get("value", "")
                if not value or raw.startswith("Please"):
                    continue
                if "*" not in raw:
                    continue
                name = raw.rstrip("*").strip()
                if name.lower() in own_blacklist:
                    continue
                is_public = _match_public_business(name, PUBLIC_BUSINESSES) is not None
                is_drug_house = name == "Drug House"
                is_private = not is_public

                if is_drug_house and not agg_drug_house:
                    continue
                if is_private and not is_drug_house and not agg_private:
                    continue
                target = (value, name, is_public, is_drug_house)
                break

            if target:
                value, name, is_public, is_drug_house = target
                page.select_option("select[name='armed']", value)
                with _game_action_lock:
                    page.click("input[type='submit'][name='B1']")
                    page.wait_for_load_state("domcontentloaded")
                _refresh_state(state)

                if state.in_hospital:
                    state.add_log("Armed robbery: redirected to hospital — injured by falling debris. Tasks paused until release.")
                    _log_agg(state, "armed", "fail", name, "Hospitalised by falling debris", hospital=True)
                    return

                result_soup = BeautifulSoup(page.content(), "html.parser")
                success_div = result_soup.find("div", id="success")
                if success_div:
                    msg = success_div.get_text(strip=True)
                    state.add_log(f"Armed robbery success ({name}): {msg}")
                    amounts = re.findall(r"\$([\d,]+)", msg)
                    stolen = int(amounts[0].replace(",", "")) if amounts else 0
                    if stolen > 0:
                        owner = None
                        if is_public:
                            owner = _get_public_business_owner(name, state)
                        elif is_private and not is_drug_house:
                            owner = _get_private_business_owner(name, state)
                        if owner:
                            state._last_crime_victim = owner
                            state._last_crime_amount = stolen
                        _log_agg(state, "armed", "success", name, msg, stolen, owner=owner or "")
                    else:
                        _log_agg(state, "armed", "success", name, msg)
                    return

                fail_div = result_soup.find("div", id="fail")
                if fail_div:
                    fail_msg = fail_div.get_text(strip=True)
                    if "failed" in fail_msg.lower():
                        state.record_agg_fail()
                    state.add_log(f"Armed robbery failed: {fail_msg}")
                    _log_agg(state, "armed", _agg_fail_result(fail_msg), name, fail_msg)
                    if _MISSING_ITEM_RE.search(fail_msg):
                        # "You need a weapon to commit an Armed Robbery!" — every
                        # business says the same; the task swaps to pickpocket for
                        # a while and notifies once (agg_crimes._handle_missing_item).
                        state._agg_missing_item = ("armed", fail_msg)
                    if _is_own_business_msg(fail_msg):
                        _armed_blacklist_add(name)
                        state.add_log(f"Armed robbery: {name} is your own business — "
                                      f"skipping it for 24 hours.")
                else:
                    state.add_log("Armed robbery: unexpected result page.")
                _nav(_u("/loggedin.asp?display=play"), state)
                return

            yield

        # retries exhausted — check if another task needs to run
        state.add_log(f"Armed robbery: no valid target after {ARMED_MAX_RETRIES} attempts (pass {pass_num}). Checking task queue...")
        if check_other_tasks and check_other_tasks():
            state.add_log("Another task is ready — yielding armed robbery.")
            _nav(_u("/loggedin.asp?display=play"), state)
            return
        state.add_log("No other tasks pending — retrying armed robbery.")
        yield


def handle_torch_business(action: Action, state: GameState):
    """Drains _torch_business_steps() to completion — unchanged inline behaviour."""
    for _ in _torch_business_steps(action, state):
        pass


def _torch_business_steps(action: Action, state: GameState):
    """Generator form — yields once per retry attempt so a driver (see
    tasks/agg_crimes.py) can interleave other work between attempts instead of
    blocking for the whole run."""
    torch_private = action.params.get("torch_private", False)
    torch_payback_public = action.params.get("torch_payback_public", "everyone")
    torch_payback_private = action.params.get("torch_payback_private", "everyone")
    threshold = action.params.get("threshold", 0)

    page = browser.page()

    _nav(_u("/income/agcrime.asp"), state)
    if not _check_session(state):
        return
    if state.in_jail:
        state.add_log("In jail — aborting torch business.")
        return
    if threshold and state.energy < threshold:
        state.add_log(f"Energy {state.energy}% dropped below threshold {threshold}% — aborting.")
        return
    if not page.query_selector("input[name='agcrime'][value='torchbusiness']"):
        _crime_not_offered(state, "torch")
        return
    browser.check_radio(page, "input[name='agcrime'][value='torchbusiness']")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    if state.in_hospital:
        state.add_log("Torch business: redirected to hospital. Tasks paused until release.")
        return

    if _check_cs_punishment(state):
        return

    check_other_tasks = action.params.get("check_other_tasks")
    pass_num = 0

    while True:
        pass_num += 1
        for attempt in range(ARMED_MAX_RETRIES):
            if attempt > 0 or pass_num > 1:
                time.sleep(5)
                page.once("dialog", lambda d: d.accept())
                page.reload(wait_until="domcontentloaded")
                _refresh_state(state)

            soup = BeautifulSoup(page.content(), "html.parser")
            select = soup.find("select", attrs={"name": "torchb"})
            if not select:
                state.add_log("Torch business: target select not found.")
                _nav(_u("/loggedin.asp?display=play"), state)
                return

            target = None
            for option in select.find_all("option"):
                raw = option.get_text(strip=True)
                value = option.get("value", "")
                if not value or raw.startswith("Please"):
                    continue
                # Same rule as armed robbery: only businesses the game marks
                # with a trailing "*" can be torched right now.
                if "*" not in raw:
                    continue
                name = raw.rstrip("*").strip()
                is_public = _match_public_business(name, TORCH_PUBLIC_BUSINESSES) is not None
                if name == "Drug House":
                    continue
                if not is_public and not torch_private:
                    continue
                target = (value, name, is_public)
                break

            if target:
                value, name, is_public = target
                page.select_option("select[name='torchb']", value)
                with _game_action_lock:
                    page.click("input[type='submit'][name='B1']")
                    page.wait_for_load_state("domcontentloaded")
                _refresh_state(state)

                if state.in_hospital:
                    state.add_log("Torch business: redirected to hospital. Tasks paused until release.")
                    _log_agg(state, "torch", "fail", name, "Redirected to hospital", hospital=True)
                    return

                result_soup = BeautifulSoup(page.content(), "html.parser")
                success_div = result_soup.find("div", id="success")
                if success_div:
                    msg = success_div.get_text(strip=True)
                    state.add_log(f"Torch business success ({name}): {msg}")
                    amounts = re.findall(r"\$([\d,]+)", msg)
                    stolen = int(amounts[0].replace(",", "")) if amounts else 0
                    if stolen > 0:
                        payback_mode = torch_payback_public if is_public else torch_payback_private
                        owner = None
                        if is_public:
                            owner = _get_public_business_owner(name, state)
                        else:
                            owner = _get_private_business_owner(name, state)
                        if owner:
                            state._last_crime_victim = owner
                            state._last_crime_amount = stolen
                            state._last_crime_payback_mode = payback_mode
                        _log_agg(state, "torch", "success", name, msg, stolen, owner=owner or "")
                    else:
                        _log_agg(state, "torch", "success", name, msg)
                    return

                fail_div = result_soup.find("div", id="fail")
                if fail_div:
                    fail_msg = fail_div.get_text(strip=True)
                    if "failed" in fail_msg.lower():
                        state.record_agg_fail()
                    state.add_log(f"Torch business failed: {fail_msg}")
                    _log_agg(state, "torch", _agg_fail_result(fail_msg), name, fail_msg)
                else:
                    state.add_log("Torch business: unexpected result page.")
                _nav(_u("/loggedin.asp?display=play"), state)
                return

            yield

        state.add_log(f"Torch business: no valid target after {ARMED_MAX_RETRIES} attempts (pass {pass_num}). Checking task queue...")
        if check_other_tasks and check_other_tasks():
            state.add_log("Another task is ready — yielding torch business.")
            _nav(_u("/loggedin.asp?display=play"), state)
            return
        state.add_log("No other tasks pending — retrying torch business.")
        yield


def handle_drug_manufacturing(action: Action, state: GameState):
    page = browser.page()
    _nav(_u("/income/manufacture.asp"), state)

    if not _check_session(state):
        return

    if _u("/income/income.asp") in browser.current_url():
        context = action.params.get("context", "home")
        if context == "away":
            c = cfg.load()
            c.setdefault("away_action", {})["type"] = ""
            cfg.save(c)
            import settings_rev; settings_rev.bump()
            state.add_log("Drug manufacturing unavailable — away action set to None.")
        else:
            state.add_log("Drug manufacturing redirected to income page — likely missing science degree or not in Gangster career.")
        return

    select = page.query_selector("select[name='action']")
    if not select:
        state.add_log("Drug manufacturing: action select not found on page.")
        return

    page.select_option("select[name='action']", value="Yes")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    global _drug_manufacture_cooldown_until
    result_soup = BeautifulSoup(page.content(), "html.parser")
    success_div = result_soup.find("div", id="success")
    fail_div = result_soup.find("div", id="fail")
    if success_div:
        ok_msg = success_div.get_text(" ", strip=True)
        state.add_log(f"Drug manufacturing: {ok_msg}")
        action_log.record(state, "drug_manufacture", "manufacture", "success", message=ok_msg,
                          amount=action_log.parse_amount(ok_msg))
    elif fail_div:
        _drug_manufacture_cooldown_until = time.monotonic() + 1800
        fail_msg = fail_div.get_text(" ", strip=True)
        state.add_log(
            f"Drug manufacturing failed: {fail_msg} "
            f"— cooling down for 30 minutes."
        )
        action_log.record(state, "drug_manufacture", "manufacture", "fail", message=fail_msg)
    else:
        state.add_log("Drug manufacturing: submitted (no result div).")



_HOSPITAL_INJURY_TYPE = {
    "sex change": "sex_change",
    "bionic": "bionics",
    "flu": "flu",
    "recover": "recover",
    "dna": "dna",
}


def _hospital_injury_to_type(injury_text: str) -> str:
    t = injury_text.lower()
    for keyword, task_type in _HOSPITAL_INJURY_TYPE.items():
        if keyword in t:
            return task_type
    return "unknown"


def _save_casework_snapshot(label: str, html: str):
    import paths
    path = os.path.join(paths.data_dir(), f"casework_{label}.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


_EARN_SEED = [
    {"label": "Whore",                               "schedule_value": "whore",              "data_earn": "0",    "category": "Secret",      "available": True,  "enabled": False},
    {"label": "Streetfight",                         "schedule_value": "street_fight",        "data_earn": "1",    "category": "Secret",      "available": True,  "enabled": False},
    {"label": "Joyride",                             "schedule_value": "joy_ride",            "data_earn": None,   "category": "Secret",      "available": None,  "enabled": False},
    {"label": "Pimp",                                "schedule_value": "pimp",               "data_earn": None,   "category": "Secret",      "available": None,  "enabled": False},
    {"label": "Shoplift",                            "schedule_value": "shoplift",            "data_earn": "2",    "category": "Crime",       "available": True,  "enabled": False},
    {"label": "Steal Cheques",                       "schedule_value": "steal_cheques",       "data_earn": None,   "category": "Crime",       "available": None,  "enabled": False},
    {"label": "Nurse at local hospital",             "schedule_value": "nurse",               "data_earn": "3",    "category": "Hospital",    "available": True,  "enabled": False},
    {"label": "Doctor at local hospital",            "schedule_value": "doctor",              "data_earn": None,   "category": "Hospital",    "available": None,  "enabled": False},
    {"label": "Surgeon at local hospital",           "schedule_value": "surgeon",             "data_earn": None,   "category": "Hospital",    "available": None,  "enabled": False},
    {"label": "Hospital Director",                   "schedule_value": "hospital_director",   "data_earn": None,   "category": "Hospital",    "available": None,  "enabled": False},
    {"label": "Mechanic at local vehicle yard",      "schedule_value": "mechanic",            "data_earn": "4",    "category": "Engineering", "available": True,  "enabled": False},
    {"label": "Technician at local vehicle yard",    "schedule_value": "technician",          "data_earn": "5",    "category": "Engineering", "available": True,  "enabled": False},
    {"label": "Engineer at local Construction Site", "schedule_value": "engineer",            "data_earn": "6",    "category": "Engineering", "available": True,  "enabled": False},
    {"label": "Work at local bank",                  "schedule_value": "bank_teller",         "data_earn": "7",    "category": "Bank",        "available": True,  "enabled": False},
    {"label": "Mortician Assistant",                 "schedule_value": "mortician_assistant", "data_earn": "8",    "category": "Mortician",   "available": True,  "enabled": False},
    {"label": "Legal Secretary",                     "schedule_value": "legal_secretary",     "data_earn": "10",   "category": "Law",         "available": True,  "enabled": False},
    {"label": "Compete at illegal drags",            "schedule_value": "drag_racing",         "data_earn": None,   "category": "Crime",       "available": None,  "enabled": False},
    {"label": "Hack bank account",                   "schedule_value": "hack_bank",           "data_earn": None,   "category": "Crime",       "available": None,  "enabled": False},
    {"label": "Scamming",                            "schedule_value": "scamming",            "data_earn": None,   "category": "Crime",       "available": None,  "enabled": False},
    {"label": "Pizza Restaurant",                    "schedule_value": None,                  "data_earn": "Pizza","category": "General",     "available": False,  "enabled": False},
    {"label": "Local 7/11",                          "schedule_value": None,                  "data_earn": "711",  "category": "General",     "available": False,  "enabled": False},
    {"label": "Bar/Nightclub",                       "schedule_value": None,                  "data_earn": "Bar",  "category": "General",     "available": False,  "enabled": False},
]


def _merge_renamed_earns(entries: list, auto_opts) -> list:
    """The auto-earn id (schedule_value) is the earn's identity; its label can
    change when the game renames an earn (e.g. "Drag racing" became "Compete
    at illegal drags"). For each scraped (value, label), rename the catalog
    entry holding that value to the new label, folding in any duplicate entry
    an earlier scrape made under the new label, so one entry per earn remains
    and lookups by schedule_value find the current name."""
    scraped = {val: label for val, label in auto_opts if val}
    if not scraped:
        return entries
    by_value = {}
    for e in entries:
        v = e.get("schedule_value")
        if v in scraped and e.get("label") != scraped[v]:
            by_value.setdefault(v, e)
    if not by_value:
        return entries
    drop = set()
    for v, old in by_value.items():
        new_label = scraped[v]
        dup = next((e for e in entries if e is not old and e.get("label") == new_label), None)
        if dup is not None:
            # Keep the id the game's manual list gave the duplicate, if any.
            if dup.get("data_earn"):
                old["data_earn"] = dup["data_earn"]
            if dup.get("category") and dup.get("category") != "Uncategorized":
                old["category"] = dup["category"]
            drop.add(id(dup))
        old["label"] = new_label
    merged = []
    for e in entries:
        if id(e) in drop:
            continue
        # Any other stale entry still holding a renamed value (older duplicates).
        v = e.get("schedule_value")
        if v in by_value and e is not by_value[v] and e.get("label") != scraped[v]:
            continue
        merged.append(e)
    return merged


def _upsert_earn_catalog(auto_opts, manual_opts):
    """Merge scraped earn options into the persistent catalog JSON."""
    import paths, json as _json

    path = paths.earn_catalog_path()
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(list(_EARN_SEED), f, indent=2)

    try:
        with open(path, encoding="utf-8") as f:
            entries = _json.load(f)
    except Exception:
        entries = []

    entries = _merge_renamed_earns(entries, auto_opts)
    by_label = {e["label"]: e for e in entries}

    scraped_labels = set()
    auto_labels = set()
    for val, label in auto_opts:
        auto_labels.add(label)
        scraped_labels.add(label)
        if label in by_label:
            by_label[label]["schedule_value"] = val
            by_label[label]["available"] = True
        else:
            by_label[label] = {"label": label, "schedule_value": val, "data_earn": None,
                               "available": True, "category": "Uncategorized"}

    manual_ok = set()   # labels with a non-trapped option in the manual list
    for data_earn, label, is_trap in manual_opts:
        scraped_labels.add(label)
        if not is_trap:
            manual_ok.add(label)
        if label in by_label:
            # Trapped decoys share the label but get their own data-earn —
            # only take the id from the real (non-trapped) option.
            if not is_trap:
                by_label[label]["data_earn"] = data_earn
            if is_trap and label not in auto_labels:
                by_label[label]["available"] = False
        else:
            by_label[label] = {"label": label, "schedule_value": None,
                               "data_earn": None if is_trap else data_earn,
                               "available": not is_trap, "category": "Uncategorized"}

    for label, entry in by_label.items():
        if entry.get("available") is True and label not in auto_labels:
            entry["available"] = False
        entry["enabled"] = label in scraped_labels
        if manual_opts:
            # Usable in MANUAL earn mode (the manual list has a real option).
            entry["manual_available"] = label in manual_ok

    with open(path, "w", encoding="utf-8") as f:
        _json.dump(list(by_label.values()), f, indent=2)


_CASE_TARGET_LABEL = {"friendly": "Friendly", "opps": "Opps", "none": "None", "all": "All"}
_case_skip_seen: set = set()


def _case_skip_logged_once(key) -> bool:
    """True the first time a (career, player, mode) skip is seen, so a target
    the filter refuses is logged once rather than on every poll."""
    if key in _case_skip_seen:
        return False
    if len(_case_skip_seen) > 500:
        _case_skip_seen.clear()
    _case_skip_seen.add(key)
    return True


def handle_check_hospital_cases(action: Action, state: GameState):
    tasks = action.params.get("tasks", [])
    # Build priority-ordered list of enabled task types (skip target=none)
    # DNA processing requires home city — skip it when travelling
    in_home = state.in_home_city()
    priority = [
        t["type"] for t in tasks
        if t.get("target", "all") != "none" and t.get("enabled", True) is not False
        and not (t["type"] == "dna" and not in_home)
    ]

    _nav(_u("/localcity/hospital.asp?display=patients"), state)

    if not _check_session(state):
        return

    soup = BeautifulSoup(browser.page().content(), "html.parser")
    table = soup.find("table", attrs={"border": "1"})
    if not table:
        return

    # Parse each patient row: extract injury text and surgery/dna link
    import case_targets
    targets = {t["type"]: case_targets.normalize(t.get("target", "all"))
               for t in tasks if "target" in t}
    available = {}  # task_type -> (label, url, patient) of the first allowed patient
    skipped = []    # (patient, task_type) refused by the target filter
    rows = table.find_all("tr")
    for row in rows:
        cells = row.find_all("td", class_="display_border")
        if len(cells) < 2:
            continue
        patient_name = cells[0].get_text(strip=True)
        if state.own_name and patient_name.lower() == state.own_name.lower():
            continue
        patient_name = cells[0].get_text(strip=True)
        if state.own_name and patient_name.lower() == state.own_name.lower():
            continue
        injury = cells[1].get_text(strip=True)
        task_type = _hospital_injury_to_type(injury)
        link = row.find("a", href=lambda h: h and ("display=surgery" in h or "display=dna" in h))
        if link and task_type not in available:
            mode = targets.get(task_type, "all")
            if not case_targets.allowed(patient_name, mode):
                skipped.append((patient_name, mode))
                continue
            href = link["href"]
            if not href.startswith("http"):
                href = _u("/localcity/") + href
            available[task_type] = (injury, href, patient_name)

    # Check for a separate DNA table — look for any heading containing "DNA"
    # followed by a table. Workflow is unknown; log and snapshot for investigation.
    page_html = browser.page().content()
    dna_soup = BeautifulSoup(page_html, "html.parser")
    dna_heading = dna_soup.find(lambda tag: tag.name in ("h2", "h3", "b", "strong", "p")
                                and "dna" in tag.get_text(strip=True).lower())
    if dna_heading:
        dna_table = dna_heading.find_next("table")
        if dna_table:
            dna_rows = [r for r in dna_table.find_all("tr")
                        if r.find_all("td", class_="display_border")]
            if dna_rows:
                state.add_log(f"Hospital: found {len(dna_rows)} DNA sample(s) — snapshotting for investigation.")
                _save_casework_snapshot("dna_samples", page_html)

    for patient_name, mode in skipped:
        if _case_skip_logged_once(("hospital", patient_name.lower(), mode)):
            state.add_log(f"Hospital: skipping {patient_name} — not allowed by target "
                          f"'{_CASE_TARGET_LABEL.get(mode, mode)}'.")

    if not available:
        return

    # Pick first match in priority order; fall back to first available if no config
    chosen = None
    if priority:
        for task_type in priority:
            if task_type in available:
                chosen = available[task_type]
                break
    if not chosen and not tasks:
        chosen = next(iter(available.values()))
    if not chosen:
        return

    label, url, patient = chosen
    state.add_log(f"Hospital case work: {label}.")
    _nav(url, state)

    soup = BeautifulSoup(browser.page().content(), "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    job = _hospital_injury_to_type(label)
    if success:
        msg = success.get_text(strip=True)
        state.add_log(f"Hospital case work result: {msg}")
        action_log.record(state, "case_work", "hospital", "success", target=patient,
                          amount=action_log.parse_amount(msg), message=msg, job=job, injury=label)
    elif fail:
        msg = fail.get_text(strip=True)
        state.add_log(f"Hospital case work failed: {msg}")
        action_log.record(state, "case_work", "hospital", "fail", target=patient,
                          message=msg, job=job, injury=label)
    else:
        state.add_log("Hospital case work: submitted.")
        action_log.record(state, "case_work", "hospital", "success", target=patient,
                          message="Submitted (no result message)", job=job, injury=label)
    _refresh_state(state)


def _fire_result_log(state: GameState, page, label: str, job: str = "", target: str = ""):
    """Read the success/fail div from the current page and log the outcome."""
    soup = BeautifulSoup(page.content(), "html.parser")
    success = soup.find("div", id="success")
    fail    = soup.find("div", id="fail")
    if success:
        msg = success.get_text(strip=True)
        state.add_log(f"{label} result: {msg}")
        action_log.record(state, "case_work", "fire", "success", target=target,
                          amount=action_log.parse_amount(msg), message=msg, job=job)
    elif fail:
        msg = fail.get_text(strip=True)
        state.add_log(f"{label} failed: {msg}")
        action_log.record(state, "case_work", "fire", "fail", target=target, message=msg, job=job)
    else:
        state.add_log(f"{label}: submitted (no result div).")
        action_log.record(state, "case_work", "fire", "success", target=target,
                          message="Submitted (no result message)", job=job)
    _refresh_state(state)


# Default priority when no config is present: fires, then police investigations,
# then inspections. Both fires and investigations live on the display=fires page
# and are scraped in a single visit, so ordering costs no extra navigation.
_FIRE_DEFAULT_TASKS = [
    {"type": "fires",          "enabled": True},
    {"type": "investigations", "enabled": True},
    {"type": "inspections",    "enabled": True},
]


def handle_check_fire_cases(action: Action, state: GameState):
    page = browser.page()

    tasks = getattr(action, "tasks", None) or _FIRE_DEFAULT_TASKS
    order = [t.get("type") for t in tasks if t.get("enabled", True)]
    if not order:
        return

    # ── Scrape the fires page once: it carries BOTH active fires and the
    # investigations requested by police officers. Scraping them together means
    # an investigation is never missed just because attending a fire started the
    # case cooldown before we got around to looking.
    attend_links, investigate_links = [], []
    if "fires" in order or "investigations" in order:
        _nav(_u("/localcity/firestation.asp?display=fires"), state)
        if not _check_session(state):
            return

        soup = BeautifulSoup(page.content(), "html.parser")
        table = soup.find("table", style=lambda s: s and "90%" in s)
        if table:
            for row in table.find_all("tr"):
                link = row.find("a", href=lambda h: h and "FightFire" in h)
                if link:
                    href = link["href"]
                    if not href.startswith("http"):
                        href = _u("/localcity/") + href
                    victim_td = row.find("td", class_="display_border")
                    victim = victim_td.get_text(strip=True) if victim_td else "?"
                    attend_links.append((victim, href))

        for link in soup.find_all("a", href=lambda h: h and "display=investigate&id=" in h):
            href = link["href"]  # BeautifulSoup already decodes &amp; → &
            if not href.startswith("http"):
                href = _u("/localcity/") + href.lstrip("/")
            investigate_links.append(href)

    # ── Work the enabled categories in the configured priority order, stopping
    # as soon as the case timer is spent.
    for kind in order:
        if not state.timer_ready("case"):
            return

        if kind == "fires":
            if not attend_links:
                continue
            victim, url = attend_links[-1]
            state.add_log(f"Fire case work: attending fire for {victim}.")
            _nav(url, state)
            _fire_result_log(state, page, "Fire case work", job="fire", target=victim)

        elif kind == "investigations":
            if not investigate_links:
                continue
            state.add_log("Fire case work: performing investigation.")
            _nav(investigate_links[-1], state)  # last requested investigation
            _fire_result_log(state, page, "Fire investigation", job="investigation")

        elif kind == "inspections":
            _nav(_u("/localcity/firestation.asp?display=inspections"), state)
            if not _check_session(state):
                return

            soup = BeautifulSoup(page.content(), "html.parser")
            table = soup.find("table", style=lambda s: s and "90%" in s)
            inspect_link = None
            if table:
                for row in table.find_all("tr"):
                    link = row.find("a", href=lambda h: h and "inspect" in h)
                    if link:
                        href = link["href"]  # BeautifulSoup already decodes &amp; → &
                        if not href.startswith("http"):
                            href = _u("/localcity/") + href.lstrip("/")
                        inspect_link = href
                        break

            if not inspect_link:
                continue
            state.add_log("Fire case work: performing inspection.")
            _nav(inspect_link, state)
            _fire_result_log(state, page, "Fire inspection", job="inspection")


def handle_clear_jail_duty_queue(action: Action, state: GameState):
    page = browser.page()
    _nav(_u("/jail/duties.asp"), state)

    if not _check_session(state):
        return

    _ensure_auto_earn_mode(page)

    btn = page.query_selector("button.mm-earn-queue-clear-btn")
    if not btn:
        state.add_log("Clear jail duty queue button not found.")
        return

    btn.click()
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    state.add_log("Jail duty queue cleared.")

    from tasks.jail_duties import duty_is_manual
    jail_cfg = cfg.load().get("jail", {})
    if not duty_is_manual(jail_cfg):
        handle_jail_duties(Action("jail_duties", duty=jail_cfg.get("duty", "laundry")), state)


# Jail-duty fallback order (highest tier → lowest). If the selected duty isn't
# available, step down from its position to the first available option
# (e.g. Workshop → Kitchen → Laundry).
_JAIL_DUTY_ORDER = ["digtunnel", "makeshank", "workshop", "kitchen", "laundry"]


def _pick_jail_duty(duty: str, available: list) -> "str | None":
    if duty in available:
        return duty
    if duty in _JAIL_DUTY_ORDER:
        for d in _JAIL_DUTY_ORDER[_JAIL_DUTY_ORDER.index(duty):]:
            if d in available:
                return d
    return available[-1] if available else None


_JAIL_DUTY_LABELS = {"makeshank": "Make Shank", "digtunnel": "Dig a tunnel",
                     "workshop": "Workshop", "kitchen": "Kitchen", "laundry": "Laundry"}


def _handle_jail_duty_manual(duty: str, state: GameState):
    """One Work on the manual jail-duty form (/jail/duties.asp) — used for Make
    Shank / Dig a tunnel, and for every duty in manual duty mode. If the auto
    queue is active (manual panel hidden), clear the queue and toggle to manual
    first. Steps down to the next available duty like the auto queue does."""
    page = browser.page()
    _nav(_u("/jail/duties.asp"), state)
    if not _check_session(state):
        return

    # If auto form is visible (queue active), clear it first. ("attached": the
    # panels are always in the page, one of them hidden.)
    try:
        page.wait_for_selector("div.mm-earn-mode-auto", state="attached", timeout=5000)
    except Exception:
        pass
    auto_div = page.query_selector("div.mm-earn-mode-auto")
    if auto_div:
        auto_style = auto_div.get_attribute("style") or ""
        if "display: none" not in auto_style and "display:none" not in auto_style:
            handle_clear_jail_duty_queue(Action("clear_jail_duty_queue"), state)
            _nav(_u("/jail/duties.asp"), state)
            if not _check_session(state):
                return

    try:
        page.wait_for_selector("div.mm-earn-mode-manual", state="attached", timeout=5000)
    except Exception:
        state.add_log("Jail duties: manual panel not found.")
        return
    manual = page.query_selector("div.mm-earn-mode-manual")
    if manual is None:
        state.add_log("Jail duties: manual panel not found.")
        return

    style = manual.get_attribute("style") or ""
    if "display: none" in style or "display:none" in style:
        # Toggle to manual mode.
        page.evaluate("document.querySelector('#mm_earn_mode_toggle').click()")
        try:
            page.wait_for_function(
                "() => { const el = document.querySelector('div.mm-earn-mode-manual'); "
                "return el && !el.style.display.includes('none'); }",
                timeout=5000,
            )
        except Exception:
            pass
        state.add_log("Jail duties: switched to MANUAL mode.")

    available = [r.get_attribute("value") or "" for r in
                 page.query_selector_all("div.mm-earn-mode-manual input[name='job']")]
    if not available:
        available = [r.get_attribute("value") or "" for r in page.query_selector_all("input[name='job']")]
    chosen = _pick_jail_duty(duty, [a for a in available if a])
    if not chosen:
        state.add_log(f"Jail duties: '{duty}' option not found.")
        return
    if chosen != duty:
        state.add_log(f"Jail duties: '{duty}' unavailable — stepping down to '{chosen}'.")
    duty = chosen
    browser.check_radio(page, f"input[name='job'][value='{duty}']")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    label = _JAIL_DUTY_LABELS.get(duty, duty)
    soup = BeautifulSoup(page.content(), "html.parser")
    success = soup.find("div", id="success")
    fail    = soup.find("div", id="fail")
    if success:
        msg = success.get_text(strip=True)
        state.add_log(f"Jail duty ({label}): {msg}")
        action_log.record(state, "jail_duty", label, "success", message=msg)
    elif fail:
        msg = fail.get_text(strip=True)
        state.add_log(f"Jail duty ({label}) failed: {msg}")
        action_log.record(state, "jail_duty", label, "fail", message=msg)
    else:
        state.add_log(f"Jail duty ({label}): submitted.")
        action_log.record(state, "jail_duty", label, "success", message="Submitted (no result message)")


def handle_jail_duties(action: Action, state: GameState):
    duty = action.params["duty"]
    from tasks.jail_duties import duty_is_manual
    if duty_is_manual({**cfg.load().get("jail", {}), "duty": duty}):
        _handle_jail_duty_manual(duty, state)
        return

    page = browser.page()
    _nav(_u("/jail/duties.asp"), state)

    if not _check_session(state):
        return

    _ensure_auto_earn_mode(page)

    soup = BeautifulSoup(page.content(), "html.parser")
    auto_panel = soup.find("div", class_="mm-earn-mode-auto")
    available_values = []
    if auto_panel:
        sel = auto_panel.find("select", attrs={"name": "schedule_earn_identifier"})
        if sel:
            available_values = [o.get("value", "") for o in sel.find_all("option")]

    chosen = _pick_jail_duty(duty, available_values)
    if not chosen:
        state.add_log("Jail duties: no duty options available on page.")
        return
    if chosen != duty:
        state.add_log(f"Jail duties: '{duty}' unavailable — stepping down to '{chosen}'.")

    cap_span = soup.find("span", class_="mm-earn-queue-cap")
    current_count = 0
    if cap_span:
        try:
            current_count = int(cap_span.get_text(strip=True).split("/")[0].strip())
        except (ValueError, IndexError):
            pass

    if current_count >= 50:
        state.add_log(f"Jail duty queue at {current_count}/200, no top-up needed.")
        return

    top_up = 200 - current_count
    state.add_log(f"Jail duty queue at {current_count}/200, topping up by {top_up} ({chosen}).")
    page.select_option("select[name='schedule_earn_identifier']", chosen)
    page.fill("input[name='schedule_count']", str(top_up))
    page.click("button.mm-earn-add-btn")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    state.add_log("Jail duty queue topped up.")


def handle_jail_action(action: Action, state: GameState):
    jail_action = action.params["action"]
    page = browser.page()
    _nav(_u("/jail/contraband.asp"), state)

    if not _check_session(state):
        return

    # If the selected action isn't available, fall back to gym workout.
    order = [jail_action] + [a for a in ("gym",) if a != jail_action]
    chosen = next((a for a in order
                   if page.query_selector(f"input[type='radio'][value='{a}']")), None)
    if not chosen:
        state.add_log(f"Jail action: no radio available (wanted '{jail_action}').")
        return
    if chosen != jail_action:
        state.add_log(f"Jail action: '{jail_action}' unavailable — falling back to '{chosen}'.")
    jail_action = chosen

    browser.check_radio(page, f"input[type='radio'][value='{jail_action}']")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    soup = BeautifulSoup(browser.page().content(), "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    if success:
        state.add_log(f"Jail action ({jail_action}): {success.get_text(strip=True)}")
        action_log.record(state, "jail", jail_action, "success", message=success.get_text(strip=True))
    elif fail:
        state.add_log(f"Jail action ({jail_action}) failed: {fail.get_text(strip=True)}")
        action_log.record(state, "jail", jail_action, "fail", message=fail.get_text(strip=True))
    else:
        state.add_log(f"Jail action ({jail_action}): submitted.")
        action_log.record(state, "jail", jail_action, "success", message="Submitted (no result message)")


_JAIL_CONSUME_PRIORITY = ["porn", "booze", "cigarettes"]


def handle_jail_consume(action: Action, state: GameState):
    page = browser.page()
    _nav(_u("/jail/contraband.asp"), state)

    if not _check_session(state):
        return

    # Auto-pick highest-priority consumable the character actually has
    jcons = state.jail_consumables or {}
    consumable = next((c for c in _JAIL_CONSUME_PRIORITY if jcons.get(c, 0) > 0), None)
    if not consumable:
        state.add_log("Jail consume: no suitable consumables available.")
        return

    radio_value = _JAIL_RADIO_VALUE.get(consumable, consumable)
    radio = page.query_selector(f"input[type='radio'][value='{radio_value}']")
    if not radio:
        state.add_log(f"Jail consume: radio for '{consumable}' ({radio_value}) not found on page.")
        return

    browser.check_radio(page, f"input[type='radio'][value='{radio_value}']")
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    soup = BeautifulSoup(browser.page().content(), "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    name = JAIL_CONSUMABLE_NAMES.get(consumable, consumable.title())
    if success:
        state.add_log(f"Jail consume {name}: {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Jail consume {name} failed: {fail.get_text(strip=True)}")
    else:
        state.add_log(f"Jail consume {name}: submitted.")


def handle_deposit(action: Action, state: GameState):
    min_cash = int(action.params.get("min_cash_on_hand", 0))
    amount = (state.clean_money or 0) - min_cash
    if amount <= 0:
        state.add_log(f"Deposit: nothing to deposit (clean money {state.clean_money}, min {min_cash}).")
        return
    DEPOSIT_URL = _u("/income/bank.asp?option=deposit")
    page = browser.page()
    page.goto(DEPOSIT_URL, wait_until="domcontentloaded", timeout=15000)
    page.fill("input[name='deposit']", str(amount))
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)
    _refresh_state(state)
    state.add_log(f"Deposit: deposited ${amount:,}.")


def _disable_bank_invest(state: GameState, msg: str):
    state.add_log(msg)
    c = cfg.load()
    c.setdefault("banking", {})["auto_invest_enabled"] = False
    cfg.save(c)
    import settings_rev; settings_rev.bump()


def handle_bank_invest(action: Action, state: GameState):
    import re
    from datetime import datetime
    from tasks.banking import save_mature_date
    import config as cfg

    bank_cfg = cfg.load().get("banking", {})
    term = bank_cfg.get("investment_term", "3,2.25")
    raw_amount = str(bank_cfg.get("invest_amount", 0))
    amount = int(re.sub(r"[^0-9]", "", raw_amount) or "0")
    # 0 (or blank) means "as much as possible": the $1,500,000 cap, or the
    # whole bank balance if that's less (clamped below).
    if amount < 1:
        amount = 1500000
    BANK_URL = _u("/income/bank.asp")
    INVEST_URL = _u("/income/bank.asp?option=invest")
    page = browser.page()

    page.goto(BANK_URL, wait_until="domcontentloaded", timeout=15000)
    # Refresh so the closing balance reflects any just-matured investment or deposit.
    page.reload(wait_until="domcontentloaded", timeout=15000)
    soup = BeautifulSoup(page.content(), "html.parser")
    closing_bal = 0
    for span in soup.find_all("span"):
        strong = span.find("strong")
        if strong and "Closing Balance" in strong.get_text():
            bal_text = span.get_text().replace("Closing Balance:", "").strip()
            bal_m = re.search(r"\$([\d,]+)", bal_text)
            if bal_m:
                closing_bal = int(bal_m.group(1).replace(",", ""))
            break
    _dbg(state, f"Banking: bank balance ${closing_bal:,} (refreshed).")

    if closing_bal < 1:
        _disable_bank_invest(state, "Banking: bank balance is $0 — auto-invest turned off.")
        return
    amount = min(amount, 1500000, closing_bal)

    page.goto(INVEST_URL, wait_until="domcontentloaded", timeout=15000)

    soup = BeautifulSoup(page.content(), "html.parser")
    mature_td = None
    for td in soup.find_all("td"):
        strong = td.find("strong")
        if strong and "Mature Date" in strong.get_text():
            mature_td = td
            break
    if mature_td:
        raw_text = mature_td.get_text(separator=" ", strip=True)
        date_text = raw_text.replace("Mature Date:", "").strip()
        if date_text and date_text != "N/A":
            try:
                mature_dt = datetime.strptime(date_text, "%m/%d/%Y %I:%M:%S %p")
                mature_ts = mature_dt.timestamp()
                server_now = state._estimated_server_time()
                if server_now and mature_dt > server_now:
                    save_mature_date(mature_ts)
                    state.add_log(f"Banking: investment still active, matures at {date_text}.")
                    return
            except ValueError:
                pass

    page.select_option("select[name='terms']", term)
    page.fill("input[name='amount']", str(amount))
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)

    page.goto(INVEST_URL, wait_until="domcontentloaded", timeout=15000)
    soup = BeautifulSoup(page.content(), "html.parser")
    for td in soup.find_all("td"):
        strong = td.find("strong")
        if strong and "Mature Date" in strong.get_text():
            raw_text = td.get_text(separator=" ", strip=True)
            date_text = raw_text.replace("Mature Date:", "").strip()
            if date_text and date_text != "N/A":
                try:
                    mature_dt = datetime.strptime(date_text, "%m/%d/%Y %I:%M:%S %p")
                    save_mature_date(mature_dt.timestamp())
                    state.add_log(f"Banking: invested ${amount:,} at term {term}, matures at {date_text}.")
                    return
                except ValueError:
                    _disable_bank_invest(state, f"Banking: invested ${amount:,} at term {term} but couldn't read "
                                                f"the mature date ('{date_text}') — auto-invest turned off.")
                    return
            break
    # No mature date after submitting means the investment didn't go through
    # (e.g. amount below the bank's minimum). Without a mature date the task
    # would re-run every tick, so turn it off instead of looping.
    _disable_bank_invest(state, f"Banking: investing ${amount:,} at term {term} didn't go through "
                                f"(bank balance ${closing_bal:,}) — auto-invest turned off.")


def _stash_held_weapon(state: GameState, label: str) -> bool:
    """Navigate to profile, check home city + apartment, then stash weapon in slot #1."""
    page = browser.page()
    if not state.in_home_city():
        state.add_log(f"{label}: not in home city — skipping stash, stopping loop.")
        return False
    _nav(_u("/profile/default.asp"), state)
    profile_soup = BeautifulSoup(page.content(), "html.parser")
    apt_found = False
    for tbl in profile_soup.select("#holder_content > table.item_table"):
        for row in tbl.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2 and cells[-2].get_text(strip=True).rstrip(":") == "Apartment":
                apt_found = True
                break
        if apt_found:
            break
    if not apt_found:
        state.add_log(f"{label}: no apartment on profile — skipping stash, stopping loop.")
        return False
    stash_link = page.query_selector("a[href='/weapons.asp?action=stash1']")
    if not stash_link:
        state.add_log(f"{label}: stash #1 link not found — stopping.")
        return False
    stash_link.click()
    page.wait_for_load_state("domcontentloaded")
    stash_soup = BeautifulSoup(page.content(), "html.parser")
    if stash_soup.find("div", id="fail"):
        state.add_log(f"{label}: stash failed — stopping.")
        return False
    state.add_log(f"{label}: stashed in slot #1.")
    return True


def handle_check_bionics(action: Action, state: GameState):
    from tasks.bionics import BIONIC_PRICES, REVERSE_ORDER
    import config as cfg
    wanted = cfg.load().get("bionics", {}).get("wanted_items", [])
    task = action.params.get("_task")

    if not wanted:
        state.add_log("Bionics: no wanted items configured.")
        return

    # Items to consider — use configured priority_order if set, else default REVERSE_ORDER
    priority_cfg = cfg.load().get("bionics", {}).get("priority_order", [])
    if priority_cfg:
        ordered_wanted = [i for i in priority_cfg if i in wanted]
    else:
        ordered_wanted = [i for i in REVERSE_ORDER if i in wanted]
    page = browser.page()

    def _parse_store() -> dict:
        soup = BeautifulSoup(page.content(), "html.parser")
        items = {}
        for row in soup.select("table tr"):
            radio = row.find("input", {"name": "bionic", "type": "radio"})
            if not radio:
                continue
            item_val = radio.get("value", "")
            tds = row.find_all("td")
            if len(tds) < 4:
                continue
            stock_text = tds[3].get_text(strip=True)
            try:
                stock = int(stock_text)
            except ValueError:
                continue
            items[item_val] = {"price": BIONIC_PRICES.get(item_val, 0), "stock": stock}
        if task is not None:
            views_p = soup.find("p", class_="center")
            if views_p:
                vm = re.search(r"Current Views:\s*(\d+)\s*/\s*(\d+)", views_p.get_text())
                if vm:
                    task.last_views = (int(vm.group(1)), int(vm.group(2)))
        return items

    def _nav_to_store():
        _nav(_u("/localcity/bionics.asp"), state)

    def _withdraw_for(price: int):
        if state.clean_money < price:
            needed = min(price - state.clean_money, state.bank_balance)
            if needed > 0:
                state.add_log(f"Bionics: withdrawing ${needed:,}.")
                handle_withdraw(Action("withdraw", amount=needed), state)

    def _in_stock_affordable():
        return [i for i in ordered_wanted
                if store.get(i, {}).get("stock", 0) > 0
                and BIONIC_PRICES[i] <= state.clean_money + state.bank_balance]

    # Step 4: Pre-withdraw for most expensive wanted item using fixed prices
    max_wanted_price = max((BIONIC_PRICES[i] for i in ordered_wanted), default=0)
    _withdraw_for(max_wanted_price)

    # Step 5: Navigate to store
    _nav_to_store()
    if not _check_session(state):
        return

    # Step 6: Parse store, record last_checked
    store = _parse_store()
    if task is not None:
        from tasks.bionics import save_bionics_state
        prev_ingame = task.last_checked_ingame
        prev_checked_at = task.last_checked_at
        prev_server = task.last_checked_server
        task.last_checked_at = time.time()
        state_updates = {"last_checked_at": task.last_checked_at}

        # Restock detection — compare stock counts against last snapshot
        b = cfg.load().get("bionics", {})
        # With "Use hub restock times" on, only a restock approved on the hub moves the window.
        if b.get("auto_restock", False) and task.last_stock and not _hub_restocks_only("bionics"):
            restocked = [
                item for item, d in store.items()
                if d.get("stock", 0) > task.last_stock.get(item, 0)
            ]
            if restocked and state.ingame_mins is not None:
                igm        = state.ingame_mins
                start_mins = (igm + _window_start_offset(prev_ingame, igm)) % (24 * 60)
                end_mins   = (igm + 13 * 60 + 30) % (24 * 60)
                new_start  = f"{start_mins // 60:02d}:{start_mins % 60:02d}"
                new_end    = f"{end_mins   // 60:02d}:{end_mins   % 60:02d}"
                c = cfg.load()
                c["bionics"]["use_time_window"] = True
                c["bionics"]["window_start"]    = new_start
                c["bionics"]["window_end"]      = new_end
                cfg.save(c)
                import settings_rev; settings_rev.bump()
                msg = (f"Bionics restock detected ({', '.join(restocked)}) — "
                       f"buy window set to {new_start}–{new_end} in-game.")
                state.add_log(msg)
                _notify(state, "bionics_restock", msg)

        _share_restock(state, "bionics", task, store, prev_server, prev_checked_at,
                       views=task.last_views[0] if task.last_views else None)

        # Update last_stock snapshot
        task.last_stock = {item: d.get("stock", 0) for item, d in store.items()}
        state_updates["last_stock"] = task.last_stock
        if state.ingame_mins is not None:
            task.last_checked_ingame = state.ingame_mins
            state_updates["last_checked_ingame"] = state.ingame_mins
        _note_check_time(state, task, state_updates)
        save_bionics_state(state_updates)

    # Log anything currently in stock, regardless of whether the user wants it
    all_in_stock = [i for i, d in store.items() if d.get("stock", 0) > 0]
    if all_in_stock:
        msg = f"Bionics: in stock — {', '.join(all_in_stock)}."
        state.add_log(msg)
        _notify(state, "bionics_in_stock", msg)

    # Step 7: Filter wanted items in stock (reverse order)
    can_buy = _in_stock_affordable()
    if not [i for i in ordered_wanted if store.get(i, {}).get("stock", 0) > 0]:
        state.add_log("Bionics: no wanted items in stock.")
        return

    # Step 8: Affordability
    if not can_buy:
        in_stock = [i for i in ordered_wanted if store.get(i, {}).get("stock", 0) > 0]
        state.add_log(f"Bionics: in stock but cannot afford — {', '.join(f'{i} ${BIONIC_PRICES[i]:,}' for i in in_stock)}.")
        return

    # Step 9: Purchase loop
    purchased = []
    while can_buy:
        target = can_buy[0]
        price = BIONIC_PRICES[target]
        state.add_log(f"Bionics: purchasing {target} for ${price:,}.")
        browser.check_radio(page, f"input[name='bionic'][value='{target}']")
        page.click("input[type='submit'][name='B1'][value='Purchase']")
        page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

        result_soup = BeautifulSoup(page.content(), "html.parser")
        success_div = result_soup.find("div", id="success")
        fail_div    = result_soup.find("div", id="fail")

        if success_div:
            msg = f"Bionics: purchased {target} — {success_div.get_text(strip=True)}"
            state.add_log(msg)
            _notify(state, "bionics_purchased", msg)
            purchased.append(target)
            store[target] = {"price": price, "stock": 0}
        elif fail_div:
            state.add_log(f"Bionics: purchase failed — {fail_div.get_text(strip=True)}")
            break
        else:
            state.add_log("Bionics: unexpected page after purchase — aborting.")
            break

        can_buy = _in_stock_affordable()
        if not can_buy:
            break

        # Stash before next purchase (guarded: home city + apartment required)
        if not _stash_held_weapon(state, "Bionics"):
            break

        # Withdraw for next item, then wait 30s, then navigate back
        next_price = BIONIC_PRICES[can_buy[0]]
        _withdraw_for(next_price)
        state.add_log("Bionics: waiting 30s before next purchase.")
        time.sleep(30)

        _nav_to_store()
        if not _check_session(state):
            break
        store = _parse_store()
        can_buy = _in_stock_affordable()

    if purchased:
        state.add_log(f"Bionics session complete — purchased: {', '.join(purchased)}.")


def handle_check_weapon_store(action: Action, state: GameState):
    import config as cfg
    ws_cfg = cfg.load().get("weapon_store", {})
    wanted = ws_cfg.get("wanted_items", [])
    task = action.params.get("_task")

    if not wanted:
        state.add_log("Weapon Store: no wanted items configured.")
        return

    page = browser.page()

    def _parse_store() -> dict:
        soup = BeautifulSoup(page.content(), "html.parser")
        items = {}
        for row in soup.select("table tr"):
            radio = row.find("input", {"name": "weapon", "type": "radio"})
            if not radio:
                continue
            item_val = radio.get("value", "")
            tds = row.find_all("td")
            if len(tds) < 4:
                continue
            price_text = tds[2].get_text(strip=True)
            stock_text = tds[3].get_text(strip=True)
            try:
                price = int(re.sub(r"[^0-9]", "", price_text) or 0)
                stock = int(stock_text)
            except ValueError:
                continue
            items[item_val] = {"price": price, "stock": stock}
        return items

    def _nav_to_store():
        _nav(_u("/localcity/weaponshop.asp"), state)

    def _withdraw_for(price: int):
        if state.clean_money < price:
            needed = min(price - state.clean_money, state.bank_balance)
            if needed > 0:
                state.add_log(f"Weapon Store: withdrawing ${needed:,}.")
                handle_withdraw(Action("withdraw", amount=needed), state)

    def _in_stock_affordable():
        return [i for i in ordered_wanted
                if store.get(i, {}).get("stock", 0) > 0
                and store.get(i, {}).get("price", 0) <= state.clean_money + state.bank_balance]

    # Build ordered_wanted from priority_order config, falling back to wanted order
    priority_cfg = ws_cfg.get("priority_order", [])
    if priority_cfg:
        ordered_wanted = [i for i in priority_cfg if i in wanted]
    else:
        ordered_wanted = list(wanted)

    # Pre-withdraw for the most expensive wanted item (using current store prices requires
    # visiting first, so we make a best-effort with whatever cash we have and withdraw later)
    _nav_to_store()
    if not _check_session(state):
        return

    store = _parse_store()
    if task is not None:
        from tasks.weapon_store import save_weapon_store_state
        prev_ingame = task.last_checked_ingame
        prev_checked_at = task.last_checked_at
        prev_server = task.last_checked_server
        task.last_checked_at = time.time()
        state_updates = {"last_checked_at": task.last_checked_at}

        # Restock detection
        ws = cfg.load().get("weapon_store", {})
        # With "Use hub restock times" on, only a restock approved on the hub moves the window.
        if ws.get("auto_restock", False) and task.last_stock and not _hub_restocks_only("weapon_store"):
            restocked = [
                item for item, d in store.items()
                if d.get("stock", 0) > task.last_stock.get(item, 0)
            ]
            if restocked and state.ingame_mins is not None:
                igm        = state.ingame_mins
                start_mins = (igm + _window_start_offset(prev_ingame, igm)) % (24 * 60)
                end_mins   = (igm + 13 * 60 + 30) % (24 * 60)
                new_start  = f"{start_mins // 60:02d}:{start_mins % 60:02d}"
                new_end    = f"{end_mins   // 60:02d}:{end_mins   % 60:02d}"
                c = cfg.load()
                c["weapon_store"]["use_time_window"] = True
                c["weapon_store"]["window_start"]    = new_start
                c["weapon_store"]["window_end"]      = new_end
                cfg.save(c)
                import settings_rev; settings_rev.bump()
                msg = (f"Weapon Store restock detected ({', '.join(restocked)}) — "
                       f"buy window set to {new_start}–{new_end} in-game.")
                state.add_log(msg)
                _notify(state, "weapon_store_restock", msg)

        _share_restock(state, "weapon_store", task, store, prev_server, prev_checked_at)

        if state.ingame_mins is not None:
            task.last_checked_ingame = state.ingame_mins
            state_updates["last_checked_ingame"] = state.ingame_mins
        task.last_stock = {item: d.get("stock", 0) for item, d in store.items()}
        state_updates["last_stock"] = task.last_stock
        _note_check_time(state, task, state_updates)
        save_weapon_store_state(state_updates)

    all_in_stock = [i for i, d in store.items() if d.get("stock", 0) > 0]
    if all_in_stock:
        msg = f"Weapon Store: in stock — {', '.join(all_in_stock)}."
        state.add_log(msg)
        _notify(state, "weapon_store_in_stock", msg)

    can_buy = _in_stock_affordable()
    if not [i for i in ordered_wanted if store.get(i, {}).get("stock", 0) > 0]:
        state.add_log("Weapon Store: no wanted items in stock.")
        return

    if not can_buy:
        in_stock = [i for i in ordered_wanted if store.get(i, {}).get("stock", 0) > 0]
        parts = [f"{i} ${store[i]['price']:,}" for i in in_stock]
        state.add_log(f"Weapon Store: in stock but cannot afford — {', '.join(parts)}.")
        return

    # Purchase loop
    purchased = []
    while can_buy:
        target = can_buy[0]
        price = store[target]["price"]
        _withdraw_for(price)
        state.add_log(f"Weapon Store: purchasing {target} for ${price:,}.")
        browser.check_radio(page, f"input[name='weapon'][value='{target}']")
        page.click("input[type='submit'][name='B1'][value='Purchase']")
        page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)

        result_soup = BeautifulSoup(page.content(), "html.parser")
        success_div = result_soup.find("div", id="success")
        fail_div    = result_soup.find("div", id="fail")

        if success_div:
            msg = f"Weapon Store: purchased {target} — {success_div.get_text(strip=True)}"
            state.add_log(msg)
            _notify(state, "weapon_store_purchased", msg)
            purchased.append(target)
            store[target] = {"price": price, "stock": 0}
        elif fail_div:
            state.add_log(f"Weapon Store: purchase failed — {fail_div.get_text(strip=True)}")
            break
        else:
            state.add_log("Weapon Store: unexpected page after purchase — aborting.")
            break

        can_buy = _in_stock_affordable()
        if not can_buy:
            break

        # Stash before next purchase (guarded: home city + apartment required)
        if not _stash_held_weapon(state, "Weapon Store"):
            break

        # Withdraw for next item, wait 30s, navigate back
        next_price = store[can_buy[0]]["price"]
        _withdraw_for(next_price)
        state.add_log("Weapon Store: waiting 30s before next purchase.")
        time.sleep(30)

        _nav_to_store()
        if not _check_session(state):
            break
        store = _parse_store()
        can_buy = _in_stock_affordable()

    if purchased:
        state.add_log(f"Weapon Store session complete — purchased: {', '.join(purchased)}.")


def handle_withdraw(action: Action, state: GameState):
    import re as _re_w
    amount = int(action.params.get("amount", 0))
    if amount <= 0:
        state.add_log("Withdraw: amount must be greater than zero.")
        return
    BANK_URL = _u("/income/bank.asp")
    WITHDRAW_URL = _u("/income/bank.asp?option=withdrawal")
    page = browser.page()

    page.goto(BANK_URL, wait_until="domcontentloaded", timeout=15000)
    soup = BeautifulSoup(page.content(), "html.parser")
    closing_bal = 0
    for span in soup.find_all("span"):
        strong = span.find("strong")
        if strong and "Closing Balance" in strong.get_text():
            bal_text = span.get_text().replace("Closing Balance:", "").strip()
            bal_m = _re_w.search(r"\$([\d,]+)", bal_text)
            if bal_m:
                closing_bal = int(bal_m.group(1).replace(",", ""))
            break

    amount = min(amount, closing_bal)
    if amount < 1:
        state.add_log(f"Withdraw: bank balance too low (${closing_bal:,}).")
        return

    page.goto(WITHDRAW_URL, wait_until="domcontentloaded", timeout=15000)
    page.fill("input[name='withdrawal']", str(amount))
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)
    _refresh_state(state)
    state.add_log(f"Withdraw: withdrew ${amount:,}.")


# ---------------------------------------------------------------------------
# Executor
def _jailbreak_result(soup) -> str:
    """Extract the result message from a jailbreak.asp response page.

    The result sits inside the right-hand td.s1 as one or more <p> tags.
    """
    # The first td.s1 is often an empty spacer cell, so look through them all.
    parts = []
    for td in soup.find_all("td", class_="s1"):
        parts += [p.get_text(" ", strip=True) for p in td.find_all("p") if p.get_text(strip=True)]
    return " ".join(" ".join(parts).split())


# Text the game shows once a jail break has been planned successfully.
_JAILBREAK_PLANNED_TEXT = "partner has been notified of the jail break"


def _jailbreak_planned(soup) -> bool:
    text = " ".join(soup.get_text(" ", strip=True).split()).lower()
    return _JAILBREAK_PLANNED_TEXT in text


def handle_jailbreak_plan(action: Action, state: GameState):
    try:
        _jailbreak_plan(action, state)
    finally:
        # Release the hold Auto Jail Time placed while waiting for this plan to run.
        if state.auto_jail_hold:
            state.auto_jail_hold = False
            if not action.params.get("hold_action_timer", False):
                state.hold_action_timer = False


def _jailbreak_plan(action: Action, state: GameState):
    target = action.params.get("target", "")
    partner = action.params.get("partner", "")
    hold = action.params.get("hold_action_timer", False)

    # A partner is required to plan a jail break.
    if not (partner or "").strip():
        state.add_log("Jail break plan: no partner set — skipping.")
        return

    # Only gangsters can plan a jail break away from their home city.
    if "gangster" not in (state.occupation or "").lower() and not state.in_home_city():
        state.add_log("Jail break plan: non-gangster cannot plan outside home city — skipping.")
        return

    page = browser.page()
    page.goto(_u("/income/jailbreak.asp"), wait_until="domcontentloaded", timeout=15000)
    url = browser.current_url()

    if "jailbreak.asp" not in url:
        soup = BeautifulSoup(page.content(), "html.parser")
        msg = _jailbreak_result(soup) or url
        state.add_log(f"Jail break plan failed: {msg}")
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    select = soup.find("select", attrs={"name": "jailbreak"})
    if not select:
        state.add_log("Jail break plan: form not found on page.")
        return

    option_values = [o.get("value", "") for o in select.find_all("option") if o.get("value")]

    if "execute" in option_values or "calloff" in option_values:
        state.add_log("Jail break plan failed: a jail break is already planned — execute or call off first.")
        return

    if "plannew" not in option_values:
        state.add_log("Jail break plan: 'Plan a new jail break' option not available.")
        return

    page.select_option("select[name='jailbreak']", "plannew")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)

    # Fill target and partner on the planning form
    page.fill("input[name='escaper']", target)
    page.fill("input[name='partner']", partner)
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)

    soup = BeautifulSoup(page.content(), "html.parser")
    msg = _jailbreak_result(soup)
    if _jailbreak_planned(soup):
        state.add_log(f"Jail break planned (target: {target}, partner: {partner}): "
                      f"partner notified. Arrange a time for all three to be online.")
        state.hold_action_timer = hold
    else:
        state.add_log(f"Jail break plan failed (target: {target}, partner: {partner}): "
                      f"{msg or 'no confirmation from the game.'}")
        if hold:
            state.hold_action_timer = False
    _refresh_state(state)


def handle_jailbreak_execute(action: Action, state: GameState):
    page = browser.page()
    page.goto(_u("/income/jailbreak.asp"), wait_until="domcontentloaded", timeout=15000)
    url = browser.current_url()

    if "jailbreak.asp" not in url:
        soup = BeautifulSoup(page.content(), "html.parser")
        msg = _jailbreak_result(soup) or url
        state.add_log(f"Jail break execute failed: {msg}")
        state.hold_action_timer = False
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    select = soup.find("select", attrs={"name": "jailbreak"})
    if not select:
        state.add_log("Jail break execute: form not found.")
        state.hold_action_timer = False
        return

    option_values = [o.get("value", "") for o in select.find_all("option") if o.get("value")]
    if "execute" not in option_values:
        state.add_log("Jail break execute: no jail break planned to execute.")
        state.hold_action_timer = False
        return

    page.select_option("select[name='jailbreak']", "execute")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)

    soup = BeautifulSoup(page.content(), "html.parser")
    msg = _jailbreak_result(soup)
    state.add_log(f"Jail break executed: {msg or 'submitted.'}")
    state.hold_action_timer = False
    _refresh_state(state)
    action_log.record(state, "jail", "jailbreak", "fail" if "fail" in (msg or "").lower() else "success",
                      message=msg or "Submitted (no result message)")


def handle_jailbreak_calloff(action: Action, state: GameState):
    page = browser.page()
    page.goto(_u("/income/jailbreak.asp"), wait_until="domcontentloaded", timeout=15000)
    url = browser.current_url()

    if "jailbreak.asp" not in url:
        soup = BeautifulSoup(page.content(), "html.parser")
        msg = _jailbreak_result(soup) or url
        state.add_log(f"Jail break call off failed: {msg}")
        state.hold_action_timer = False
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    select = soup.find("select", attrs={"name": "jailbreak"})
    if not select:
        state.add_log("Jail break call off: form not found.")
        state.hold_action_timer = False
        return

    option_values = [o.get("value", "") for o in select.find_all("option") if o.get("value")]
    if "calloff" not in option_values:
        state.add_log("Jail break call off: no jail break to call off.")
        state.hold_action_timer = False
        return

    page.select_option("select[name='jailbreak']", "calloff")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)

    soup = BeautifulSoup(page.content(), "html.parser")
    msg = _jailbreak_result(soup)
    state.add_log(f"Jail break called off: {msg or 'submitted.'}")
    state.hold_action_timer = False
    _refresh_state(state)


# ---------------------------------------------------------------------------
# Drug trade handler
# ---------------------------------------------------------------------------

def handle_check_drug_trade(action: Action, state: GameState):
    import config as cfg
    c = cfg.load()
    autobuy = c.get("autobuy", {})
    if not autobuy.get("enabled", False):
        return

    drug_cfg = autobuy.get("drugs", {})

    _nav(_u("/income/drugtrade.asp"), state)
    if not _check_session(state):
        return

    soup = BeautifulSoup(state.page_html, "html.parser")

    # Only offers made to us — our own sent offers share the page and have View links too.
    offer_ids = _received_offer_ids(soup)

    if not offer_ids:
        state.add_log("Drug trade: no offers found.")
        return

    state.add_log(f"Drug trade: found {len(offer_ids)} offer(s).")

    for offer_id in offer_ids:
        offer_url = _u("/income/drugtrade.asp") + f"?display=offer&offerid={offer_id}"
        _nav(offer_url, state)
        if not _check_session(state):
            return

        soup = BeautifulSoup(state.page_html, "html.parser")

        # Parse price
        price_tag = soup.find("font", attrs={"size": "5"})
        if not price_tag:
            state.add_log(f"Drug trade offer {offer_id}: price not found, skipping.")
            continue
        try:
            offer_price = int(re.sub(r"[^0-9]", "", price_tag.get_text()))
        except ValueError:
            state.add_log(f"Drug trade offer {offer_id}: could not parse price, skipping.")
            continue

        # Parse items — all item_info tds share one <tr>, all item_content tds share the next.
        # Pair them by index to get the right qty for each drug.
        items = []
        info_tds = soup.find_all("td", class_="item_info")
        content_tds = soup.find_all("td", class_="item_content")
        for i, item_td in enumerate(info_tds):
            for img in item_td.find_all("img"):
                img.decompose()
            raw_name = item_td.get_text(strip=True).lower()
            drug_key = _DRUG_TRADE_NAME_MAP.get(raw_name)
            qty = 0
            if i < len(content_tds):
                try:
                    qty = int(re.sub(r"[^0-9]", "", content_tds[i].get_text()))
                except ValueError:
                    pass
            items.append((raw_name, drug_key, qty))

        if not items:
            state.add_log(f"Drug trade offer {offer_id}: no items parsed, skipping.")
            continue

        # Compute total willing-to-pay across all items in this offer
        total_willing = 0
        decline_reasons = []
        for raw_name, drug_key, qty in items:
            if drug_key is None:
                state.add_log(f"Drug trade offer {offer_id}: unknown drug '{raw_name}' — treating as $0.")
                decline_reasons.append(f"unknown drug '{raw_name}'")
                continue

            dcfg = drug_cfg.get(drug_key, {})
            max_price = dcfg.get("max_price", 0)
            max_qty = dcfg.get("max_qty", 0)
            held = state.consumables.get(drug_key, 0)

            if max_qty == 0:
                decline_reasons.append(f"{drug_key} max_qty=0")
                # willing stays $0
            elif held >= max_qty:
                decline_reasons.append(f"{drug_key} held {held}>={max_qty}")
                # willing stays $0
            else:
                total_willing += max_price * qty

        item_summary = ", ".join(
            f"{qty}x {raw_name}" for raw_name, _, qty in items
        )
        state.add_log(
            f"Drug trade offer {offer_id} [{item_summary}] "
            f"price=${offer_price:,} willing=${total_willing:,}"
        )

        if total_willing < offer_price:
            reason = "; ".join(decline_reasons) if decline_reasons else "price too high"
            state.add_log(f"Drug trade offer {offer_id}: not accepting ({reason}).")
            continue

        # Funding check — use dirty money; if short, withdraw clean money from bank
        if state.dirty_money < offer_price:
            needed = offer_price - state.dirty_money - state.clean_money
            withdraw_amount = max(needed, 0)
            if withdraw_amount > 0:
                state.add_log(
                    f"Drug trade: dirty money short (${state.dirty_money:,}), "
                    f"withdrawing ${withdraw_amount:,} from bank."
                )
                handle_withdraw(Action("withdraw", amount=withdraw_amount), state)
            if state.dirty_money + state.clean_money < offer_price:
                state.add_log(
                    f"Drug trade offer {offer_id}: insufficient funds after withdrawal "
                    f"(have dirty=${state.dirty_money:,} clean=${state.clean_money:,}, "
                    f"need=${offer_price:,}) — skipping offer."
                )
                continue

        # Accept
        accept_url = _u("/income/drugtrade.asp") + f"?action=accept&offerid={offer_id}"
        _nav(accept_url, state)
        state.add_log(f"Drug trade offer {offer_id}: accepted [{item_summary}] for ${offer_price:,}.")
        bought = {}
        for raw_name, drug_key, qty in items:
            name = drug_key or raw_name
            bought[name] = bought.get(name, 0) + qty
        _record_drug_trade(state, "drug_buy", "trade_offer", True, f"offer {offer_id} accepted",
                           "", offer_price, bought)


# ---------------------------------------------------------------------------
# Drug dealing: contacts, buying, offers, smuggling and the !middle flow
# ---------------------------------------------------------------------------

DRUG_KEYS = ("marijuana", "ecstasy", "acid", "speed", "ice", "heroin", "cocaine")
DEALS_LINK_RE = re.compile(r"/income/deals\.asp\?action=list&id=\d+")


def _parse_middling_drug_name(raw: str) -> "str | None":
    """Map a drug name as the game shows it ("P / ICE", "Heroin", ...) to our key."""
    raw_lower = raw.strip().lower()
    mapping = {
        "marijuana": "marijuana",
        "ecstasy": "ecstasy",
        "acid": "acid",
        "speed": "speed",
        "p / ice": "ice",
        "p/ ice": "ice",
        "heroin": "heroin",
        "cocaine": "cocaine",
    }
    for k, v in mapping.items():
        if k in raw_lower:
            return v
    return None


def _parse_int(text: str) -> int:
    digits = re.sub(r"[^0-9]", "", text)
    return int(digits) if digits else 0


def _drug_rows(soup, min_cells: int):
    """Yield (drug_key, cells) for each drug row: direct cells only, and only rows led
    by a drug image — an outer layout row would otherwise match a drug name somewhere
    inside its nested table."""
    seen = set()
    for row in soup.find_all("tr"):
        tds = row.find_all("td", recursive=False)
        if len(tds) < min_cells or tds[1].find("table"):
            continue
        img = tds[0].find("img")
        if not img or "/drugs/" not in img.get("src", ""):
            continue
        key = _parse_middling_drug_name(tds[1].get_text(strip=True).split("(")[0])
        if key and key not in seen:
            seen.add(key)
            yield key, tds


def _parse_drug_contacts(soup):
    """Contacts on /income/deals.asp.  Returns [{name, link}]."""
    contacts = []
    seen = set()
    for a in soup.find_all("a", href=re.compile(r"deals\.asp\?action=list")):
        name = a.get_text(strip=True)
        href = a.get("href", "")
        if not name or not href or name.lower() in seen:
            continue
        seen.add(name.lower())
        if not href.startswith("/"):
            href = "/income/" + href
        contacts.append({"name": name, "link": href})
    return contacts


def _parse_contact_stock(soup):
    """A contact's drug list.  Returns [{key, name, price, available, owned, buy_field}]."""
    stock = []
    for key, tds in _drug_rows(soup, 6):
        input_el = tds[5].find("input")
        if not input_el:
            continue
        stock.append({
            "key": key,
            "name": tds[1].get_text(strip=True).split("(")[0].strip(),
            "price": _parse_int(tds[2].get_text(strip=True)),
            "available": _parse_int(tds[3].get_text(strip=True)),
            "owned": _parse_int(tds[4].get_text(strip=True)),
            "buy_field": input_el.get("name", ""),
        })
    return stock


def _parse_sell_form(soup):
    """Drug rows on the drugtrade.asp?display=sell form: {key: {"field", "carrying"}}."""
    rows = {}
    for key, tds in _drug_rows(soup, 4):
        inp = tds[3].find("input")
        if inp:
            rows[key] = {"field": inp.get("name", ""), "carrying": _parse_int(tds[2].get_text(strip=True))}
    return rows


_OFFERS_RECEIVED_RE = re.compile(r"offers\s+rec(ie|ei)ved", re.I)   # the game spells it "recieved"
_OFFERS_SENT_RE = re.compile(r"offers\s+sent", re.I)


def _drugtrade_section_links(soup, received: bool) -> list:
    """Links in the "Offers recieved" or "Offers sent" section of /income/drugtrade.asp.
    Both share the page, each starting at a <strong> heading; [] if the heading is missing."""
    start = soup.find("strong", string=_OFFERS_RECEIVED_RE if received else _OFFERS_SENT_RE)
    if start is None:
        return []
    links = []
    for el in start.find_all_next(["a", "strong"]):
        if el.name == "strong" and re.match(r"\s*offers\s", el.get_text(" ", strip=True), re.I):
            break   # the other section's heading
        if el.name == "a":
            links.append(el)
    return links


def _received_offer_ids(soup) -> list:
    """Offer IDs from the View buttons in the "Offers recieved" section only."""
    ids = []
    for a in _drugtrade_section_links(soup, received=True):
        m = re.search(r"offerid=(\d+)", a.get("href", ""))
        if m and "viewbutton_small" in (a.get("class") or []) and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def _drug_result_div(soup):
    """The page's #success/#fail action result, skipping drugtrade.asp's empty-section
    placeholders ("You have no offers from anyone!") that sit right under an
    "Offers …:" heading."""
    for div in soup.find_all("div", id=["success", "fail"]):
        prev = div.find_previous_sibling()
        if prev is not None and prev.name in ("p", "strong") and \
                re.match(r"\s*offers\s", prev.get_text(" ", strip=True), re.I):
            continue
        if div.find_parent(class_=re.compile(r"^show")):
            continue
        return div
    return None


def _outgoing_offer_customers(soup) -> set:
    """Lower-cased customers of our own open offers on /income/drugtrade.asp — the rows
    with a Cancel link (only our outgoing offers can be cancelled)."""
    names = set()
    for cancel in soup.find_all("a", href=re.compile(r"drugtrade\.asp\?display=cancel")):
        row = cancel.find_parent("tr")
        user = row.find("a", href=re.compile(r"u\.asp\?u=")) if row else None
        if user:
            names.add(user.get_text(strip=True).lower())
    return names


def _submit_form(state, submit_selector) -> bool:
    """Click a submit button and wait for the response page.  False if logged out."""
    page = browser.page()
    # Drug forms submit from the drug window while the main window keeps going —
    # hold the action lock so the two windows' result messages can't cross.
    with _game_action_lock:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            page.click(submit_selector)
    if not _check_session(state):
        return False
    _refresh_state(state)
    return True


def _read_result():
    """(ok, message) from the current page's #success/#fail div — ok is None if absent."""
    div = _drug_result_div(BeautifulSoup(browser.page().content(), "html.parser"))
    if div is None:
        return None, "submitted, but the page showed no result message"
    return div.get("id") == "success", div.get_text(" ", strip=True)


def _submit_and_read_result(state, submit_selector):
    if not _submit_form(state, submit_selector):
        return False, "Session expired"
    return _read_result()


def _check_buy(stock, drugs):
    """(cost, None) for buying drugs ({key: qty}) from a parsed stock list, or (0, error)."""
    by_key = {s["key"]: s for s in stock}
    cost = 0
    for key, qty in drugs.items():
        s = by_key.get(key)
        if not s:
            return 0, f"{key} isn't on sale here"
        if qty > s["available"]:
            return 0, f"only {s['available']} {s['name']} on sale (asked for {qty})"
        cost += qty * s["price"]
    return cost, None


def _buy_drugs(state, link, stock, drugs, submit_selector="input[type='submit'][value='Buy']",
               seller="", kind=""):
    """Buy from the page already loaded (a contact's list or the drug house; stock = its
    parsed list), first withdrawing from the bank if cash on hand + dirty money won't cover
    it.  drugs: {key: qty}.  Returns (ok, message).  The buy goes in the action log as
    drug_buy (kind: drug_house, contact or middle; target: the seller)."""
    if not kind:
        kind = "drug_house" if link == _DRUG_HOUSE_PATH else "contact"
    ok, msg, cost = _buy_drugs_inner(state, link, stock, drugs, submit_selector)
    _record_drug_trade(state, "drug_buy", kind, ok, msg, seller, cost, drugs)
    return ok, msg


def _record_drug_trade(state, category, kind, ok, msg, target, amount, drugs):
    if msg == "Session expired":
        return
    action_log.record(state, category, kind, "fail" if ok is False else "success",
                      target=target, amount=amount if ok is not False else None, message=msg,
                      drugs=dict(drugs), units=sum(drugs.values()))


def _buy_drugs_inner(state, link, stock, drugs, submit_selector):
    """_buy_drugs without the logging.  Returns (ok, message, cost)."""
    cost, err = _check_buy(stock, drugs)
    if err:
        return False, err, 0
    have = state.clean_money + state.dirty_money
    if have < cost:
        state.add_log(f"Drug buy: costs ${cost:,} but only ${have:,} on hand "
                      f"(cash ${state.clean_money:,} + dirty ${state.dirty_money:,}) — "
                      f"withdrawing ${cost - have:,} from the bank.")
        handle_withdraw(Action("withdraw", amount=cost - have), state)
        # Back to the contact's page: its header gives fresh cash/dirty figures (the withdraw
        # handler doesn't wait for its result page) and what's on sale may have changed.
        _nav(_u(link), state)
        if not _check_session(state):
            return False, "Session expired", cost
        stock = _parse_contact_stock(BeautifulSoup(state.page_html, "html.parser"))
        cost, err = _check_buy(stock, drugs)
        if err:
            return False, err, cost
        have = state.clean_money + state.dirty_money
        if have < cost:
            return False, f"not enough money — costs ${cost:,}, have ${have:,} after trying the bank", cost
    by_key = {s["key"]: s for s in stock}
    page = browser.page()
    for key, qty in drugs.items():
        page.fill(f"input[name='{by_key[key]['buy_field']}']", str(qty))
    ok, msg = _submit_and_read_result(state, submit_selector)
    return ok, msg, cost


def _on_sell_page() -> bool:
    from urllib.parse import urlparse, parse_qs
    u = urlparse(browser.current_url())
    return u.path.lower() == "/income/drugtrade.asp" and parse_qs(u.query).get("display") == ["sell"]


def _open_sell_form(state):
    """(soup, form) for the sell page — reuses the current page when the bot is already
    on it with the form loaded, otherwise navigates.  soup is None if logged out."""
    page = browser.page()
    if _on_sell_page():
        soup = BeautifulSoup(page.content(), "html.parser")
        form = _parse_sell_form(soup)
        if form:
            return soup, form
    _nav(_u("/income/drugtrade.asp?display=sell"), state)
    if not _check_session(state):
        return None, {}
    soup = BeautifulSoup(page.content(), "html.parser")
    return soup, _parse_sell_form(soup)


def _create_offer(state, buyer, price, drugs, kind="offer"):
    """Offer drugs to a player from the sell page.  drugs: {key: qty}.  Returns (ok, message).
    A failed offer goes in the action log as drug_sell; a successful one is recorded when the
    buyer's "Drug Trade Offer Accepted" journal arrives (tasks.middling.handle_offer_journal)."""
    from tasks import middling
    ok, msg = _create_offer_inner(state, buyer, price, drugs)
    if ok is False:
        _record_drug_trade(state, "drug_sell", kind, ok, msg, buyer, price, drugs)
    else:
        middling.note_offer(buyer, price, drugs, kind)
    return ok, msg


def _create_offer_inner(state, buyer, price, drugs):
    soup, form = _open_sell_form(state)
    if soup is None:
        return False, "Session expired"
    page = browser.page()
    if not form or not page.query_selector("input[name='username']"):
        div = _drug_result_div(soup)
        return False, div.get_text(" ", strip=True) if div else "sell form not found"
    for key, qty in drugs.items():
        row = form.get(key)
        if not row:
            return False, f"{key} isn't on the sell form"
        if qty > row["carrying"]:
            return False, f"only carrying {row['carrying']} {key} (offering {qty})"
    page.fill("input[name='username']", buyer)
    page.fill("input[name='price']", str(price))
    # Every drug field, so nothing typed on a reused page from an earlier attempt rides along.
    for key, row in form.items():
        page.fill(f"input[name='{row['field']}']", str(drugs.get(key, 0)))
    return _submit_and_read_result(state, "input[type='submit'][value='Sell']")


def _drug_reply(action, state, label, ok, message, **extra):
    """Log a drug action's outcome and hand it back to the UI request, if any."""
    state.add_log(f"{label} failed: {message}" if ok is False else f"{label}: {message}")
    result_q = action.params.get("result_queue")
    if result_q is not None:
        result_q.put({"ok": ok is not False, "message": message, **extra})


def handle_send_blind_eye(action: Action, state: GameState):
    """Bribe a customs official to smuggle the drugs being carried."""
    from tasks.middling import drug_trade_blockers
    from state import is_gangster
    target = action.params.get("target", "")
    price = action.params.get("price", 0)
    label = f"Smuggling bribe to {target}"

    blockers = drug_trade_blockers(state, rank=False, home_city=False)
    if not is_gangster(state.occupation, state.rank):
        blockers.append("Occupation isn't Gangster")
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not target or not 1000 <= price <= 99999:
        return _drug_reply(action, state, label, False, "needs an official and a bribe of $1,000–$99,999")

    _nav(_u("/income/smuggledrugs.asp"), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    page = browser.page()
    submit = "form[action='smuggledrugs.asp'] input[name='B1']"
    if not page.query_selector("input[name='action'][value='bribe']"):
        ok, msg = _read_result()
        return _drug_reply(action, state, label, False, msg if ok is not None else "smuggling form not found")
    browser.check_radio(page, "input[name='action'][value='bribe']")
    if not _submit_form(state, submit):
        return _drug_reply(action, state, label, False, "Session expired")

    if not page.query_selector("input[name='customsofficial']"):
        ok, msg = _read_result()
        return _drug_reply(action, state, label, ok if ok is not None else False,
                           msg if ok is not None else "bribe form not found")
    page.fill("input[name='customsofficial']", target)
    page.fill("input[name='amount']", str(price))
    ok, msg = _submit_and_read_result(state, submit)
    _drug_reply(action, state, label, ok, msg)


def handle_load_drug_contacts(action: Action, state: GameState):
    from tasks.middling import drug_trade_blockers
    label = "Drug contacts"
    blockers = drug_trade_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    _nav(_u("/income/deals.asp"), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    contacts = _parse_drug_contacts(BeautifulSoup(state.page_html, "html.parser"))
    if not contacts:
        # Keep the saved list — an empty parse may just be a page that didn't load right.
        return _drug_reply(action, state, label, False, "No contacts available")
    known = {c["name"].lower() for c in cfg.drug_contacts_get()}
    new = [c["name"] for c in contacts if c["name"].lower() not in known]
    cfg.drug_contacts_set(contacts)
    msg = f"{len(contacts)} saved" + (f" — new: {', '.join(new)}" if new else " — no new contacts")
    _drug_reply(action, state, label, True, msg, contacts=contacts)


def handle_load_carrying_stock(action: Action, state: GameState):
    """Drugs we're carrying, read from the sell page (always visited fresh)."""
    from tasks.middling import drug_trade_blockers
    label = "Drug stock"
    blockers = drug_trade_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    _nav(_u("/income/drugtrade.asp?display=sell"), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    form = _parse_sell_form(soup)
    if not form:
        div = _drug_result_div(soup)
        return _drug_reply(action, state, label, False,
                           div.get_text(" ", strip=True) if div else "sell form not found")
    carrying = {k: v["carrying"] for k, v in form.items()}
    total = sum(carrying.values())
    _drug_reply(action, state, label, True, f"carrying {total} unit(s)", carrying=carrying)


def handle_load_contact_stock(action: Action, state: GameState):
    from tasks.middling import drug_trade_blockers
    link = action.params.get("link", "")
    label = "Drug contact stock"
    blockers = drug_trade_blockers(state, rank=False, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not DEALS_LINK_RE.fullmatch(link):
        return _drug_reply(action, state, label, False, "unknown contact link")
    _nav(_u(link), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    soup = BeautifulSoup(state.page_html, "html.parser")
    stock = _parse_contact_stock(soup)
    if not stock:
        div = _drug_result_div(soup)
        return _drug_reply(action, state, label, False,
                           div.get_text(" ", strip=True) if div else "couldn't read the contact's drug list")
    _drug_reply(action, state, label, True, f"{len(stock)} drugs listed", stock=stock)


def handle_buy_contact_drugs(action: Action, state: GameState):
    from tasks.middling import drug_trade_blockers
    link = action.params.get("link", "")
    drugs = action.params.get("drugs", {})
    label = "Drug buy"
    blockers = drug_trade_blockers(state)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not DEALS_LINK_RE.fullmatch(link) or not drugs:
        return _drug_reply(action, state, label, False, "needs a contact and at least one drug")
    _nav(_u(link), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    stock = _parse_contact_stock(BeautifulSoup(state.page_html, "html.parser"))
    if not stock:
        return _drug_reply(action, state, label, False, "couldn't read the contact's drug list")
    ok, msg = _buy_drugs(state, link, stock, drugs)
    _drug_reply(action, state, label, ok, msg)


def handle_create_drug_offer(action: Action, state: GameState):
    from tasks.middling import drug_trade_blockers
    target = action.params.get("target", "")
    price = action.params.get("price", 0)
    drugs = action.params.get("drugs", {})
    label = f"Drug offer to {target}"
    blockers = drug_trade_blockers(state)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not target or not drugs or price <= 0:
        return _drug_reply(action, state, label, False, "needs a customer, a price and at least one drug")
    ok, msg = _create_offer(state, target, price, drugs)
    _drug_reply(action, state, label, ok, msg)


# ---------------------------------------------------------------------------
# Drug house (supply side: Sgarrista and up)
# ---------------------------------------------------------------------------

_DRUG_HOUSE_PATH = "/income/drughouse.asp"


def _drug_house_submit_selector(stock) -> str:
    """The submit button of the form holding the drug house's qty inputs — matched by the
    form rather than the button's label, so it works whatever the button says."""
    return f"form:has(input[name='{stock[0]['buy_field']}']) input[type='submit']"


def _load_drug_house(state):
    """Open the drug house and parse it.  (stock, None) or (None, error message)."""
    _nav(_u(_DRUG_HOUSE_PATH), state)
    if not _check_session(state):
        return None, "Session expired"
    soup = BeautifulSoup(state.page_html, "html.parser")
    stock = _parse_contact_stock(soup)
    if not stock:
        div = _drug_result_div(soup)
        return None, div.get_text(" ", strip=True) if div else "couldn't read the drug house's drug list"
    return stock, None


def handle_load_drug_house_stock(action: Action, state: GameState):
    from tasks.middling import drug_house_blockers
    label = "Drug house stock"
    blockers = drug_house_blockers(state)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    stock, err = _load_drug_house(state)
    if err:
        return _drug_reply(action, state, label, False, err)
    in_stock = sum(s["available"] for s in stock)
    _note_drug_house_stock(state, stock)
    _drug_reply(action, state, label, True, f"{in_stock} unit(s) in stock", stock=stock)


def handle_buy_drug_house(action: Action, state: GameState):
    from tasks.middling import drug_house_blockers
    drugs = action.params.get("drugs", {})
    label = "Drug house buy"
    blockers = drug_house_blockers(state)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not drugs:
        return _drug_reply(action, state, label, False, "needs at least one drug")
    stock, err = _load_drug_house(state)
    if err:
        return _drug_reply(action, state, label, False, err)
    ok, msg = _buy_drugs(state, _DRUG_HOUSE_PATH, stock, drugs,
                         submit_selector=_drug_house_submit_selector(stock))
    extra = {}
    if ok is not False:
        # Fresh figures for the table (stock and purchased change after a buy).
        fresh, _ = _load_drug_house(state)
        if fresh:
            extra["stock"] = fresh
            _note_drug_house_stock(state, fresh)
    _drug_reply(action, state, label, ok, msg, **extra)


def handle_add_drug_contact(action: Action, state: GameState):
    from tasks.middling import drug_house_blockers
    name = (action.params.get("name") or "").strip()
    label = f"Add drug contact {name}"
    blockers = drug_house_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not name:
        return _drug_reply(action, state, label, False, "needs a name")
    _nav(_u("/income/contacts.asp"), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    page = browser.page()
    if not page.query_selector("input[name='newcontact']"):
        div = _drug_result_div(BeautifulSoup(state.page_html, "html.parser"))
        return _drug_reply(action, state, label, False,
                           div.get_text(" ", strip=True) if div else "new contact form not found")
    page.fill("input[name='newcontact']", name)
    ok, msg = _submit_and_read_result(
        state, "form:has(input[name='newcontact']) input[type='submit']")
    extra = {}
    if ok:
        _nav(_u(_CONTACTS_PATH), state)
        if _check_session(state):
            contacts = _save_dealer_contacts(BeautifulSoup(state.page_html, "html.parser"))
            if contacts:
                extra["contacts"] = contacts
    _drug_reply(action, state, label, ok, msg, **extra)


# ---------------------------------------------------------------------------
# Dealer contacts and their prices (/income/contacts.asp, drug house ranks)
# ---------------------------------------------------------------------------

CONTACT_PRICES_LINK_RE = re.compile(r"/income/contacts\.asp\?action=prices&id=\d+")
_CONTACTS_PATH = "/income/contacts.asp"


def _parse_dealer_contacts(soup) -> list:
    """Dealer contacts on /income/contacts.asp: [{name, link, deals}]. The game marks
    names with a trailing '*'; it's dropped (the Notify link carries the bare name)."""
    contacts, seen = [], set()
    for a in soup.find_all("a", href=re.compile(r"contacts\.asp\?action=prices&id=\d+")):
        name = a.get_text(strip=True).rstrip("*").strip()
        m = re.search(r"action=prices&id=(\d+)", a.get("href", ""))
        if not name or not m or name.lower() in seen:
            continue
        seen.add(name.lower())
        row = a.find_parent("tr")
        tds = row.find_all("td", recursive=False) if row else []
        deals = _parse_int(tds[2].get_text(strip=True)) if len(tds) > 2 else 0
        contacts.append({"name": name, "link": f"{_CONTACTS_PATH}?action=prices&id={m.group(1)}",
                         "deals": deals})
    return contacts


def _parse_contact_prices(soup) -> list:
    """A dealer contact's price form: [{key, name, owned, price, min, max, field}]."""
    rows = []
    for key, tds in _drug_rows(soup, 4):
        inp = tds[3].find("input", attrs={"type": "text"})
        if not inp:
            continue
        rng = re.search(r"Min\.\s*\$([\d,]+)\s*-\s*Max\.\s*\$([\d,]+)", tds[3].get_text(" ", strip=True))
        rows.append({
            "key": key,
            "name": tds[1].get_text(strip=True).split("(")[0].strip(),
            "owned": _parse_int(tds[2].get_text(strip=True)),
            "price": _parse_int(inp.get("value", "")),
            "min": _parse_int(rng.group(1)) if rng else 0,
            "max": _parse_int(rng.group(2)) if rng else 0,
            "field": inp.get("name", ""),
        })
    return rows


def _save_dealer_contacts(soup) -> list:
    contacts = _parse_dealer_contacts(soup)
    if contacts:
        cfg.dealer_contacts_set(contacts)
    return contacts


def handle_load_dealer_contacts(action: Action, state: GameState):
    from tasks.middling import drug_house_blockers
    label = "Dealer contacts"
    blockers = drug_house_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    _nav(_u(_CONTACTS_PATH), state)
    if not _check_session(state):
        return _drug_reply(action, state, label, False, "Session expired")
    soup = BeautifulSoup(state.page_html, "html.parser")
    contacts = _parse_dealer_contacts(soup)
    if not contacts:
        # An empty list is real only if the page is the contacts page — keep the saved
        # list otherwise (redirect, page that didn't load right).
        if soup.find("input", attrs={"name": "newcontact"}):
            cfg.dealer_contacts_set([])
            return _drug_reply(action, state, label, True, "no contacts yet", contacts=[])
        return _drug_reply(action, state, label, False, "couldn't read the contacts page")
    cfg.dealer_contacts_set(contacts)
    _drug_reply(action, state, label, True, f"{len(contacts)} saved", contacts=contacts)


def _open_contact_prices(state, link):
    """Open a contact's price page.  (rows, None) or (None, error)."""
    if not CONTACT_PRICES_LINK_RE.fullmatch(link or ""):
        return None, "unknown contact link"
    _nav(_u(link), state)
    if not _check_session(state):
        return None, "Session expired"
    soup = BeautifulSoup(state.page_html, "html.parser")
    rows = _parse_contact_prices(soup)
    if not rows:
        div = _drug_result_div(soup)
        return None, div.get_text(" ", strip=True) if div else "couldn't read the contact's price form"
    return rows, None


def handle_load_contact_prices(action: Action, state: GameState):
    from tasks.middling import drug_house_blockers
    label = "Contact prices"
    blockers = drug_house_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    rows, err = _open_contact_prices(state, action.params.get("link", ""))
    if err:
        return _drug_reply(action, state, label, False, err)
    _drug_reply(action, state, label, True, f"{len(rows)} drugs", prices=rows)


def handle_set_contact_prices(action: Action, state: GameState):
    """Fill a contact's price form and submit it — for every contact at once when
    everyone=True (the form's "All contacts" checkbox)."""
    from tasks.middling import drug_house_blockers
    prices = action.params.get("prices", {})
    everyone = bool(action.params.get("everyone", False))
    link = action.params.get("link", "")
    label = "Update all contact prices" if everyone else "Update contact prices"
    blockers = drug_house_blockers(state, home_city=False)
    if blockers:
        return _drug_reply(action, state, label, False, "; ".join(blockers))
    if not prices:
        return _drug_reply(action, state, label, False, "needs at least one price")
    if everyone and not link:
        saved = cfg.dealer_contacts_get()
        if not saved:
            _nav(_u(_CONTACTS_PATH), state)
            if not _check_session(state):
                return _drug_reply(action, state, label, False, "Session expired")
            saved = _save_dealer_contacts(BeautifulSoup(state.page_html, "html.parser"))
        if not saved:
            return _drug_reply(action, state, label, False, "no contacts to update")
        link = saved[0]["link"]
    rows, err = _open_contact_prices(state, link)
    if err:
        return _drug_reply(action, state, label, False, err)
    by_key = {r["key"]: r for r in rows}
    for key, price in prices.items():
        r = by_key.get(key)
        if not r:
            return _drug_reply(action, state, label, False, f"{key} isn't on the price form")
        if r["max"] and not r["min"] <= price <= r["max"]:
            return _drug_reply(action, state, label, False,
                               f"{r['name']} must be ${r['min']:,} – ${r['max']:,} (got ${price:,})")
    page = browser.page()
    for key, price in prices.items():
        page.fill(f"input[name='{by_key[key]['field']}']", str(price))
    box = "input[type='checkbox'][name='everyone']"
    if page.query_selector(box):
        page.set_checked(box, everyone)
    elif everyone:
        return _drug_reply(action, state, label, False, "the All contacts checkbox wasn't on the form")
    ok, msg = _submit_and_read_result(state, "input[type='submit'][value='Update Prices']")
    extra = {}
    if ok is not False and CONTACT_PRICES_LINK_RE.fullmatch(link):
        fresh, _ = _open_contact_prices(state, link)
        if fresh:
            extra["prices"] = fresh
    _drug_reply(action, state, label, ok, msg, **extra)


def handle_do_middling(action: Action, state: GameState):
    """One !middle round: buy up to 100 drugs from the runner (cocaine upwards — all of them
    if fewer are on sale; only the listed drugs when the command named some) and offer them
    to the buyer at cost. The run dict (tasks.middling) carries the command, its sender and
    the rounds so far. A plain command replies to the sender after its one round; an --all
    run waits for the buyer to accept, then goes again until the runner is out of drugs."""
    from tasks import middling
    run = action.params.get("run") or {
        "runner": action.params.get("runner", ""), "buyer": action.params.get("buyer", ""),
        "drugs": action.params.get("drugs") or [], "all": False}
    run.setdefault("rounds", [])
    if not run["runner"] or not run["buyer"]:
        state.add_log("Middling: missing runner or buyer name.")
        return
    try:
        status, msg, rnd = _middle_round(state, run)
    except Exception as e:
        run["stop_reason"] = f"error: {e}"
        _middle_reply(state, run, middling.finish_run(run))
        raise
    if status == "offered":
        run["rounds"].append(rnd)
        if run.get("all"):
            state.add_log(f"Middling: round {len(run['rounds'])} offered to {run['buyer']} — "
                          f"waiting for the accept journal.")
            middling.wait_for_buyer(run)
            return
    elif status == "empty" and run["rounds"]:
        pass  # an --all run that has bought the runner out: done
    else:
        run["stop_reason"] = msg
    _middle_reply(state, run, middling.finish_run(run))


def _middle_reply(state, run, body):
    """Drug window: send the run's result to the !middle sender from this tab."""
    state.add_log(f"Middling: {body.splitlines()[0]}")
    if run.get("sender"):
        try:
            handle_middle_notify(Action("middle_notify", to=run["sender"],
                                        conv_id=run.get("conv_id", ""), body=body), state)
        except Exception as e:
            state.add_log(f"Middling: couldn't reply to {run['sender']}: {e}")


def _middle_round(state, run):
    """Buy from the runner and offer to the buyer. Returns (status, message, round):
    status "offered" (round = {drugs: [{key, name, qty, price}], cost}), "empty" (the runner
    has none of the wanted drugs left) or "failed"."""
    runner, buyer = run["runner"], run["buyer"]
    wanted = set(run.get("drugs") or [])

    mid_cfg = cfg.load().get("middling", {})
    max_on_hand = mid_cfg.get("max_on_hand", 500)
    price_limits = mid_cfg.get("prices", {})

    # Our own open offer to this buyer blocks a new one
    _nav(_u("/income/drugtrade.asp"), state)
    if not _check_session(state):
        return "failed", "session expired", None
    if buyer.lower() in _outgoing_offer_customers(BeautifulSoup(state.page_html, "html.parser")):
        return "failed", f"an offer to {buyer} is already open", None

    _nav(_u("/income/deals.asp"), state)
    if not _check_session(state):
        return "failed", "session expired", None
    contacts = _parse_drug_contacts(BeautifulSoup(state.page_html, "html.parser"))
    runner_contact = next((c for c in contacts if c["name"].lower() == runner.lower()), None)
    if not runner_contact:
        return "failed", f"{runner} is not one of my contacts", None
    runner = run["runner"] = runner_contact["name"]

    _nav(_u(runner_contact["link"]), state)
    if not _check_session(state):
        return "failed", "session expired", None
    drug_stock = _parse_contact_stock(BeautifulSoup(state.page_html, "html.parser"))
    if not drug_stock:
        return "failed", f"couldn't read {runner}'s drug list", None
    candidates = [d for d in drug_stock if not wanted or d["key"] in wanted]
    if not any(d["available"] > 0 for d in candidates):
        if wanted:
            return "empty", (f"{runner} has none of the requested drugs "
                             f"({', '.join(sorted(wanted))}) for sale"), None
        return "empty", f"{runner} has no drugs for sale", None

    # Plan up to 100 units from the bottom of the list (cocaine first); if fewer are on sale,
    # take everything there is.
    buy_plan = {}
    remaining = 100
    for d in reversed(candidates):
        if remaining <= 0:
            break
        if d["available"] <= 0:
            continue
        qty = min(d["available"], remaining)
        buy_plan[d["key"]] = {"qty": qty, "price": d["price"], "name": d["name"]}
        remaining -= qty
    units = 100 - remaining

    total_held = sum(d["owned"] for d in drug_stock)
    if total_held + units > max_on_hand:
        return "failed", (f"too many drugs on hand ({total_held} held + {units} = "
                          f"{total_held + units}, max {max_on_hand})"), None

    # Only the drugs actually being bought are held to the price limits
    for key, info in buy_plan.items():
        max_price = price_limits.get(key, 0)
        if max_price > 0 and info["price"] > max_price:
            return "failed", (f"{info['name']} costs ${info['price']:,}, "
                              f"over my max of ${max_price:,}"), None

    total_price = sum(v["qty"] * v["price"] for v in buy_plan.values())
    quantities = {k: v["qty"] for k, v in buy_plan.items()}
    summary = ", ".join(f"{v['qty']}x {k}" for k, v in buy_plan.items())
    state.add_log(f"Middling: buying from {runner}: {summary} (total ${total_price:,})")

    ok, msg = _buy_drugs(state, runner_contact["link"], drug_stock, quantities,
                         seller=runner, kind="middle")
    if ok is False:
        return "failed", f"buying from {runner} failed: {msg}", None
    state.add_log(f"Middling: buy from {runner} — {msg}")

    ok, msg = _create_offer(state, buyer, total_price, quantities, kind="middle")
    if ok is False:
        return "failed", (f"bought {units} drugs from {runner} for ${total_price:,} but the "
                          f"offer to {buyer} failed: {msg}"), None
    state.add_log(f"Middling: sell to {buyer} — {msg}")
    rnd = {"drugs": [{"key": k, "name": v["name"], "qty": v["qty"], "price": v["price"]}
                     for k, v in buy_plan.items()],
           "cost": total_price}
    return "offered", msg, rnd


def handle_middle_notify(action: Action, state: GameState):
    """Reply to a !middle sender: in the conversation the command came from, or a new
    message when that isn't known (drug window)."""
    to_name = action.params.get("to", "")
    conv_id = str(action.params.get("conv_id", "") or "")
    body = action.params.get("body", "")
    if not to_name or not body:
        return
    page = browser.page()
    if conv_id.isdigit():
        _nav(_u(f"/communications/comms.asp?display=viewconv&id={conv_id}"), state)
        if not _check_session(state):
            return
        if page.query_selector("textarea[name='newmessagebody']"):
            page.fill("textarea[name='newmessagebody']", body)
            ok, msg = _submit_and_read_result(state, "input[name='B1']")
            state.add_log(f"Middling: replied to {to_name}" + (f" — {msg}" if ok is not None else ""))
            return
    _nav(_u("/communications/compose.asp"), state)
    if not _check_session(state):
        return
    page.fill("input[name='toname']", to_name)
    page.fill("input[name='msgsubject']", "middle")
    page.fill("textarea[name='messagebody']", body)
    page.select_option("select[name='msgtype']", "character")
    ok, msg = _submit_and_read_result(state, "input[name='B1']")
    state.add_log(f"Middling: messaged {to_name}" + (f" — {msg}" if ok is not None else ""))


# ---------------------------------------------------------------------------
# Blind eye handler
# ---------------------------------------------------------------------------

def handle_blind_eye(action: Action, state: GameState):
    import config as cfg
    q = cfg.blind_eye_queue_peek()
    if not q:
        state.add_log("Blind eye: queue is empty.")
        return

    _nav(_u("/income/blindeye.asp"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(state.page_html, "html.parser")
    select = soup.find("select", attrs={"name": "gangster"})
    if not select:
        for name in list(q):
            cfg.blind_eye_queue_remove(name)
        state.add_log("Blind eye: no gangster selector found on page, queue cleared.")
        return

    options = {opt.get_text(strip=True): opt.get("value", "")
               for opt in select.find_all("option") if opt.get("value", "Please") != "Please"}

    for name in list(q):
        if name in options:
            page = browser.page()
            page.select_option("select[name='gangster']", options[name])
            with _game_action_lock:
                page.click("input[type='submit'][name='B1']")
                page.wait_for_load_state("domcontentloaded")
            _refresh_state(state)
            result_soup = BeautifulSoup(state.page_html, "html.parser")
            success = result_soup.find("div", id="success")
            fail = result_soup.find("div", id="fail")
            if success:
                state.add_log(f"Blind eye ({name}): {success.get_text(strip=True)}")
            elif fail:
                state.add_log(f"Blind eye ({name}): {fail.get_text(strip=True)}")
            else:
                text = result_soup.get_text(" ", strip=True)[:200]
                state.add_log(f"Blind eye ({name}): {text}")
            cfg.blind_eye_queue_remove(name)
            return

        cfg.blind_eye_queue_remove(name)
        state.add_log(f"Blind eye ({name}): not found in selector, removed from queue.")

    state.add_log("Blind eye: no queued names matched the selector.")


# ---------------------------------------------------------------------------
# Journal handlers
# ---------------------------------------------------------------------------

def _extract_action_urls_from_soup(soup, entry_id):
    """Find accept/decline URLs for a journal entry by its ID."""
    accept_url = decline_url = ""
    label = soup.find("label", attrs={"for": entry_id})
    if not label:
        return accept_url, decline_url
    row = label.find_parent("tr")
    if not row:
        return accept_url, decline_url
    sibling = row.find_next_sibling("tr")
    if not sibling:
        return accept_url, decline_url
    for a in sibling.find_all("a", href=True):
        href = a["href"]
        if "actionevent.asp" not in href:
            continue
        if "action=accept" in href:
            accept_url = href
        elif "action=decline" in href:
            decline_url = href
    return accept_url, decline_url


def handle_check_journals(action: Action, state: GameState):
    from tasks.journal import (
        _load_journals, _save_journals, _parse_journal_rows,
        _new_entries_on_page, _is_last_page, _next_page_url,
        dispatch_journal_action,
    )
    char = state.own_name
    if not char:
        return

    data = _load_journals(char)
    url = _u("/journal/journal.asp")
    changed = False

    while True:
        _nav(url, state)
        soup = BeautifulSoup(state.page_html, "html.parser")

        new_entries = _new_entries_on_page(soup)
        all_entries = _parse_journal_rows(soup)

        for e in new_entries:
            if e["id"] not in data:
                e["type"] = "events"
                data[e["id"]] = e
                changed = True
                dispatch_journal_action(e, state)

        all_new = len(new_entries) == len(all_entries) and len(all_entries) > 0
        last = _is_last_page(soup)

        if all_new and not last:
            next_url = _next_page_url(soup)
            if next_url:
                url = next_url
                continue

        # Backfill non-new entries on this final page
        for e in all_entries:
            if e["id"] not in data:
                e["type"] = "events"
                data[e["id"]] = e
                changed = True
        break

    if changed:
        _save_journals(char, data)
        state.journals_updated_at = time.time()

    # Always check the requests page — the journal indicator doesn't reliably
    # distinguish events from requests, and the count badge may not appear.
    _nav(_u("/journal/journal.asp?display=requests"), state)
    req_soup = BeautifulSoup(state.page_html, "html.parser")
    req_entries = _parse_journal_rows(req_soup)
    live_ids = {e["id"] for e in req_entries}

    for e in req_entries:
        if e["id"] not in data:
            e["type"] = "requests"
            accept_url, decline_url = _extract_action_urls_from_soup(req_soup, e["id"])
            if accept_url:
                e["accept_url"] = accept_url
            if decline_url:
                e["decline_url"] = decline_url
            data[e["id"]] = e
            changed = True
            dispatch_journal_action(e, state)
        elif data[e["id"]].get("status") == "inactive":
            data[e["id"]].pop("status", None)
            changed = True

    for eid, entry in data.items():
        if entry.get("type") == "requests" and entry.get("status") != "inactive" and eid not in live_ids:
            entry["status"] = "inactive"
            changed = True

    if changed:
        _save_journals(char, data)
        state.journals_updated_at = time.time()
        state.add_log(f"Journals: {len(req_entries)} active request(s) found — checked requests page.")

    state.has_new_journals = False


def handle_archive_journals(action: Action, state: GameState):
    from tasks.journal import (
        _load_journals, _save_journals, _parse_journal_rows,
        _is_last_page, _next_page_url,
    )
    char = state.own_name
    if not char:
        return

    max_pages = action.params.get("pages")  # None = archive all
    data = _load_journals(char)
    url = _u("/journal/journal.asp")
    page_num = 1
    changed = False

    while True:
        _nav(url, state)
        soup = BeautifulSoup(state.page_html, "html.parser")

        for e in _parse_journal_rows(soup):
            if e["id"] not in data:
                data[e["id"]] = e
                changed = True

        if _is_last_page(soup):
            break
        if max_pages is not None and page_num >= max_pages:
            break

        next_url = _next_page_url(soup)
        if not next_url:
            break
        url = next_url
        page_num += 1

    if changed:
        _save_journals(char, data)
        state.journals_updated_at = time.time()


def handle_journal_action(action: Action, state: GameState):
    action_url = action.params.get("url", "")
    entry_id = action.params.get("entry_id", "")
    action_type = action.params.get("action_type", "")
    if not action_url:
        state.add_log("Journal action: no URL provided.")
        return
    if action_url.startswith("http"):
        full = action_url
    elif action_url.startswith("/"):
        full = _u(action_url)
    else:
        full = _u("/journal/" + action_url.replace(" ", "%20"))
    _nav(full, state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(state.page_html, "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    if success:
        state.add_log(f"Journal {action_type} (#{entry_id}): {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Journal {action_type} (#{entry_id}): {fail.get_text(strip=True)}")
    else:
        text = soup.get_text(" ", strip=True)[:200]
        state.add_log(f"Journal {action_type} (#{entry_id}): {text}")


# ---------------------------------------------------------------------------
# Communications handlers
# ---------------------------------------------------------------------------

_LAUNDER_OCCUPATIONS = {"Bank Teller", "Loan Officer", "Bank Manager"}
_LAUNDER_ADD_RE = re.compile(r"\badd\b", re.I)


def handle_check_comms(action: Action, state: GameState):
    from tasks.communications import (
        _load_comms, _save_comms, parse_inbox_rows, parse_thread,
        inbox_next_page_url,
    )
    char = state.own_name
    if not char:
        return

    data = _load_comms(char)
    url = _u("/communications/comms.asp?display=inbox")
    changed = False
    # Nothing stored yet (first check): the whole inbox looks new, so don't
    # forward it to the hub.
    import comms_forward
    data_existed = bool(data)
    forward = data_existed and comms_forward.enabled()

    while True:
        _nav(url, state)
        if not _check_session(state):
            return
        soup = BeautifulSoup(state.page_html, "html.parser")

        for conv in parse_inbox_rows(soup):
            cid = conv["conv_id"]
            existing = data.get(cid, {})
            new_count = conv.get("message_count", 0)
            old_count = existing.get("message_count", 0)

            is_new_conv = cid not in data
            if is_new_conv or new_count != old_count or not existing.get("messages"):
                thread_url = _u(f"/communications/comms.asp?display=viewconv&id={cid}")
                _nav(thread_url, state)
                if not _check_session(state):
                    return
                thread_soup = BeautifulSoup(state.page_html, "html.parser")
                thread_data = parse_thread(thread_soup)

                conv["messages"] = thread_data.get("messages", [])
                if not conv.get("subject"):
                    conv["subject"] = thread_data.get("subject", "")
                data[cid] = conv
                changed = True

                if is_new_conv or new_count > old_count:
                    if forward:
                        try:
                            comms_forward.queue(char, conv, comms_forward.new_incoming(
                                cid, existing.get("messages", []), conv["messages"], char))
                        except Exception as e:
                            state.add_log(f"Comms: couldn't queue messages for the hub: {e}")
                    import config as cfg
                    c_snap = cfg.load()
                    if c_snap.get("notifications", {}).get("new_message", False):
                        sender = conv.get("other_player", "Unknown")
                        state.push_notification("new_message", f"New message from {sender}: {conv.get('subject', '')}")

                    from tasks.middling import MIDDLING_RANKS
                    from state import norm_rank
                    msgs = conv.get("messages", [])
                    # Only the dealing ranks can run !middle: anyone else ignores requests.
                    if (c_snap.get("middling", {}).get("enabled", False)
                            and norm_rank(state.rank) in MIDDLING_RANKS):
                        from tasks.middling import parse_middle_command, validate_middle_players, _middling_queue
                        old_msg_count = existing.get("_middling_parsed_count", 0)
                        latest_msg = msgs[0] if msgs else {}  # game lists threads newest-first
                        m_sender = latest_msg.get("from", "Unknown")
                        if (msgs and len(msgs) > old_msg_count
                                and m_sender.lower() != (state.own_name or "").lower()):
                            body_text = latest_msg.get("body", "")
                            from tasks.middling import looks_like_bot_reply, is_blacklisted, is_restricted
                            parsed = parse_middle_command(body_text)
                            if parsed and looks_like_bot_reply(body_text):
                                parsed = None
                            elif parsed and is_blacklisted(m_sender, c_snap):
                                state.add_log(f"Middling command from {m_sender} ignored: on the middling blacklist")
                                parsed = None
                            elif parsed and is_restricted(m_sender, c_snap):
                                from tasks.middling import notify_sender, may_send_rejection, RESTRICTED_REPLY
                                state.add_log(f"Middling command from {m_sender} rejected: not on the Friendly list")
                                if may_send_rejection(cid):
                                    notify_sender(state, {"sender": m_sender, "conv_id": cid}, RESTRICTED_REPLY)
                                else:
                                    state.add_log("Middling: rejection reply skipped (already replied to this conversation recently)")
                                parsed = None
                            elif parsed:
                                from tasks.middling import describe_command, notify_sender, may_send_rejection, reply_label
                                parsed.update(sender=m_sender, conv_id=cid)
                                cmd_txt = describe_command(parsed)
                                if _middling_queue is not None:
                                    err = validate_middle_players(parsed["runner"], parsed["buyer"])
                                    if parsed["unknown"]:
                                        err = f"unknown drug(s): {', '.join(parsed['unknown'])}"
                                    if err:
                                        state.add_log(f"Middling command from {m_sender} rejected: {err}")
                                        if may_send_rejection(cid):
                                            notify_sender(state, parsed, f"{reply_label(parsed)} failed: {err}.")
                                        else:
                                            state.add_log("Middling: rejection reply skipped (already replied to this conversation recently)")
                                    else:
                                        _middling_queue.put(parsed)
                                        state.add_log(f"Middling command queued from {m_sender}: {cmd_txt}")
                            conv["_middling_parsed_count"] = len(msgs)
                        elif "_middling_parsed_count" in existing:
                            conv["_middling_parsed_count"] = existing["_middling_parsed_count"]
                    else:
                        # Mark what arrived as seen, so a request sent while the bot couldn't
                        # middle isn't run later once it can.
                        conv["_middling_parsed_count"] = len(msgs)

                    # Banking careers: a new message saying "add" asks to be
                    # added as a laundering contact — establish a deal with
                    # the sender. Skipped on the very first inbox read.
                    if data_existed and state.occupation in _LAUNDER_OCCUPATIONS:
                        msgs = conv.get("messages", [])
                        old_n = existing.get("_launder_parsed_count", len(existing.get("messages", [])))
                        new_msgs = msgs[:max(len(msgs) - old_n, 0)]  # newest-first
                        own = (state.own_name or "").lower()
                        for m in new_msgs:
                            sender = m.get("from", "")
                            if (sender and sender.lower() != own
                                    and _LAUNDER_ADD_RE.search(m.get("body", ""))):
                                import bot as _bot
                                _bot.request_add_launder(sender)
                                state.add_log(f"Comms: {sender} asked to be added — queued launder contact.")
                                break
                        conv["_launder_parsed_count"] = len(msgs)
            else:
                for k, v in conv.items():
                    if k != "messages":
                        data[cid][k] = v

        next_url = inbox_next_page_url(soup)
        if next_url:
            url = next_url
            continue
        break

    if changed:
        _save_comms(char, data)
        state.comms_updated_at = time.time()

    state.has_new_comms = False
    state.add_log(f"Comms: checked inbox, {len(data)} conversation(s) stored.")


def handle_send_comms(action: Action, state: GameState):
    to_name = action.params.get("to", "")
    subject = action.params.get("subject", "")
    body = action.params.get("body", "")
    if not to_name or not body:
        state.add_log("Comms send: missing recipient or body.")
        return

    _nav(_u("/communications/compose.asp"), state)
    if not _check_session(state):
        return

    page = browser.page()
    page.fill("input[name='toname']", to_name)
    page.fill("input[name='msgsubject']", subject)
    page.fill("textarea[name='messagebody']", body)
    page.select_option("select[name='msgtype']", "character")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    html = page.content()
    parse_state(html, browser.current_url(), state)

    soup = BeautifulSoup(state.page_html, "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    if success:
        state.add_log(f"Comms: sent message to {to_name} — {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Comms: send failed — {fail.get_text(strip=True)}")
    else:
        state.add_log(f"Comms: sent message to {to_name} (subject: {subject})")


def handle_reply_comms(action: Action, state: GameState):
    from tasks.communications import _load_comms, _save_comms
    conv_id = action.params.get("conv_id", "")
    body = action.params.get("body", "")
    if not conv_id or not body:
        state.add_log("Comms reply: missing conv_id or body.")
        return

    _nav(_u(f"/communications/comms.asp?display=viewconv&id={conv_id}"), state)
    if not _check_session(state):
        return

    page = browser.page()
    page.fill("textarea[name='newmessagebody']", body)
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    html = page.content()
    parse_state(html, browser.current_url(), state)

    soup = BeautifulSoup(state.page_html, "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    if success:
        state.add_log(f"Comms: replied to conversation #{conv_id} — {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Comms: reply failed — {fail.get_text(strip=True)}")
    else:
        state.add_log(f"Comms: replied to conversation #{conv_id}")

    # Re-read the thread to update stored messages
    char = state.own_name
    if char:
        from tasks.communications import parse_thread
        _nav(_u(f"/communications/comms.asp?display=viewconv&id={conv_id}"), state)
        thread_soup = BeautifulSoup(state.page_html, "html.parser")
        thread_data = parse_thread(thread_soup)
        data = _load_comms(char)
        if conv_id in data:
            data[conv_id]["messages"] = thread_data.get("messages", [])
            data[conv_id]["message_count"] = len(thread_data.get("messages", []))
        _save_comms(char, data)
        state.comms_updated_at = time.time()


def handle_archive_comms(action: Action, state: GameState):
    from tasks.communications import (
        _load_comms, _save_comms, parse_inbox_rows,
        inbox_next_page_url,
    )
    char = state.own_name
    if not char:
        return

    max_pages = action.params.get("pages")
    data = _load_comms(char)
    url = _u("/communications/comms.asp?display=inbox")
    page_num = 1
    changed = False

    while True:
        _nav(url, state)
        if not _check_session(state):
            return
        soup = BeautifulSoup(state.page_html, "html.parser")

        for conv in parse_inbox_rows(soup):
            cid = conv["conv_id"]
            if cid not in data:
                data[cid] = conv
                data[cid]["messages"] = []
                changed = True

        next_url = inbox_next_page_url(soup)
        if not next_url:
            break
        if max_pages is not None and page_num >= max_pages:
            break
        url = next_url
        page_num += 1

    if changed:
        _save_comms(char, data)
        state.comms_updated_at = time.time()
    state.add_log(f"Comms: archived {len(data)} conversation(s).")


# ---------------------------------------------------------------------------
# Warrant handlers
# ---------------------------------------------------------------------------

def handle_check_warrants(action: Action, state: GameState):
    result_queue = action.params.get("result_queue")
    _nav(_u("/localcity/warrants.asp"), state)
    if not _check_session(state):
        if result_queue is not None:
            result_queue.put([])
        return

    soup = BeautifulSoup(state.page_html, "html.parser")
    table = soup.find("table", class_="mm-list-table")
    warrants = []
    if table:
        for row in table.find_all("tr"):
            cells = row.find_all("td", class_="display_border")
            if len(cells) < 6:
                continue
            turn_in_a = row.find("a", class_="box")
            href = turn_in_a["href"] if turn_in_a else ""
            if href and not href.startswith("http"):
                href = urls.BASE_URL + href
            warrants.append({
                "case_id":   cells[0].get_text(strip=True),
                "crime":     cells[1].get_text(strip=True),
                "victim":    cells[2].get_text(strip=True),
                "fine":      cells[3].get_text(strip=True),
                "jail_time": cells[4].get_text(strip=True),
                "css":       cells[5].get_text(strip=True),
                "defense":   cells[6].get_text(strip=True) if len(cells) > 6 else "",
                "turn_in_url": href,
            })

    state.add_log(f"Warrants: found {len(warrants)} active warrant(s).")
    if result_queue is not None:
        result_queue.put(warrants)


def handle_turn_in_warrant(action: Action, state: GameState):
    url = action.params["url"]
    case_id = action.params.get("case_id", "")
    jail_time = action.params.get("jail_time", "")
    css = action.params.get("css", "")
    fine = action.params.get("fine", "")
    defense = action.params.get("defense", "")
    details = ", ".join(p for p in [
        f"jail: {jail_time}" if jail_time else "",
        f"CS: {css}" if css else "",
        f"fine: {fine}" if fine else "",
        f"defense: {defense}" if defense else "",
    ] if p)
    _nav(url, state)
    soup = BeautifulSoup(state.page_html, "html.parser")
    success = soup.find("div", id="success")
    fail = soup.find("div", id="fail")
    detail_str = f" ({details})" if details else ""
    if success:
        state.add_log(f"Warrant {case_id}{detail_str}: turned in — {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Warrant {case_id}{detail_str}: failed — {fail.get_text(strip=True)}")
    else:
        state.add_log(f"Warrant {case_id}{detail_str}: submitted.")


# ---------------------------------------------------------------------------
# Illness handler
# ---------------------------------------------------------------------------

def handle_apply_illness_treatment(action: Action, state: GameState):
    _nav(_u("/localcity/hospital.asp?display=apply"), state)
    if not _check_session(state):
        return
    page = browser.page()
    soup = BeautifulSoup(page.content(), "html.parser")
    sel = soup.find("select", {"name": "display"})
    if not sel:
        state.add_log("Illness: treatment form not found — may already be on waiting list or no illness present.")
        return
    page.select_option("select[name='display']", "Yes")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded", timeout=10000)
    _refresh_state(state)
    soup2 = BeautifulSoup(page.content(), "html.parser")
    content = soup2.get_text(" ", strip=True)
    if "waiting list" in content.lower() or "applied" in content.lower() or "treatment" in content.lower():
        state.add_log("Illness: successfully applied for flu treatment.")
    else:
        state.add_log("Illness: submitted form but could not confirm result.")


# ---------------------------------------------------------------------------
# Travel / vehicle handlers
# ---------------------------------------------------------------------------

_GYM_URL = "/localcity/businesses.asp?name=Gym"
_TRAVEL_URL = "/travel/travel.asp"
_REPAIRS_URL = "/localcity/repairs.asp"
_DEPART_URL = "/travel/depart.asp"
_AIRPORT_URL = "/travel/airport.asp"
_TRAVEL_MIN_CLEAN = 5000
_CHICAGO = "Chicago"
_NO_VEHICLE_TEXT = "you don't own a vehicle, it's parked or it's stashed in your vehicles vault"

_pending_vehicle_travel_target: str = ""


def get_pending_vehicle_travel_target() -> str:
    return _pending_vehicle_travel_target


def clear_pending_vehicle_travel_target():
    global _pending_vehicle_travel_target
    _pending_vehicle_travel_target = ""


# Deferred travel: a manual travel requested while the travel timer wasn't free.
_deferred_travel: "dict | None" = None


def get_deferred_travel() -> "dict | None":
    return _deferred_travel


def urgent_travel_pending() -> bool:
    """True while an urgent trip is deferred until the travel timer is free."""
    return bool(_deferred_travel and _deferred_travel.get("urgent"))


def clear_deferred_travel():
    global _deferred_travel
    _deferred_travel = None


# Outcome of the last handle_travel call, for the City > Airport tab:
# {"ok": bool, "code": str, "message": str}. code "airport_unavailable" means
# airport.asp redirected to local.asp (the tab's retry option waits on it).
_last_travel_outcome: "dict | None" = None


def last_travel_outcome() -> "dict | None":
    return _last_travel_outcome


def _set_travel_outcome(ok: bool, code: str, message: str):
    global _last_travel_outcome
    _last_travel_outcome = {"ok": ok, "code": code, "message": message}

_CASINO_URL = "/localcity/businesses.asp?name=Casino"
_BEIRUT = "Beirut"


def _is_beirut(city: str) -> bool:
    return (city or "").strip().lower().startswith("beirut")
_CASINO_STOP_TEXT = "don't you think"
_CASINO_RADIO_VALUE = {"slots": "slot", "blackjack": "blackjack"}

_CARD_RANK_VALUE = {
    "a": 11, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
    "10": 10, "t": 10, "j": 10, "q": 10, "k": 10,
}


def _card_rank_value(img_src: str) -> "int | None":
    """Parse a card image filename like 'js.gif' or '10c.gif' into a blackjack rank value."""
    m = re.search(r"/([0-9]{1,2}|[ajqkt])([cdhs])\.gif", img_src, re.I)
    if not m:
        return None
    return _CARD_RANK_VALUE.get(m.group(1).lower())


def _parse_repair_cost(html: str) -> "int | None":
    """Repair price from repairs.asp, e.g. "The Auckland vehicle repair shop is
    currently fixing Galactic Neros for <font color="gold">$9,833</font>." """
    soup = BeautifulSoup(html, "html.parser")
    for font in soup.find_all("font", color="gold"):
        para = font.find_parent("p")
        context = para.get_text(" ", strip=True).lower() if para else ""
        if "repair shop" not in context or "fixing" not in context:
            continue
        m = re.search(r"\$([\d,]+)", font.get_text())
        if m:
            return int(m.group(1).replace(",", ""))
    return None


# Vehicle repairs are done by the city's Construction Company. While the company
# is itself under repair the repairs page shows "The <City> Construction Company
# is currently closed for business while under going repairs. Try again later.."
_REPAIR_SHOP_CLOSED = -2  # handle_check_vehicle result: hold travel


def _construction_company_closed(soup) -> bool:
    fail = soup.find("div", id="fail")
    if not fail:
        return False
    text = fail.get_text(" ", strip=True).lower()
    return "construction company" in text and "closed for business" in text


def _hold_travel_construction_closed(state: GameState, who: str):
    """Construction Company closed: put own-vehicle travel on hold until the
    repairs journal arrives (same wait and fallback as a booked repair)."""
    _mark_vehicle_in_repair()
    state.add_log(f"{who}: Construction Company is closed for repairs — travel on hold until "
                  f"the vehicle repaired journal arrives (max {_VEHICLE_REPAIR_FALLBACK // 60}m).")


def handle_check_vehicle(action: Action, state: GameState) -> int:
    _nav(_u(_REPAIRS_URL), state)
    if not _check_session(state):
        return 0
    if "/localcity/local.asp" in browser.current_url():
        state.add_log("Check vehicle: repairs unavailable (local.asp redirect).")
        state.vehicle_health = None
        return -1  # distinct from 0 so travel can proceed anyway
    soup = BeautifulSoup(state.page_html, "html.parser")
    if _NO_VEHICLE_TEXT in state.page_html.lower():
        state.add_log("Check vehicle: no vehicle available.")
        state.vehicle_health = None
        return 0
    if _construction_company_closed(soup):
        _hold_travel_construction_closed(state, "Check vehicle")
        return _REPAIR_SHOP_CLOSED
    # Game shows this div when vehicle is at full health and needs no repairs
    no_repairs = soup.find("div", id="fail")
    if no_repairs and "doesn't need any repairs" in no_repairs.get_text():
        state.vehicle_health = 100
        state.add_log("Check vehicle: health 100% (no repairs needed).")
        return 100
    bar = soup.find("div", id="respect_bar")
    if not bar:
        state.add_log("Check vehicle: could not find health bar.")
        state.vehicle_health = None
        return 0
    m = re.search(r"(\d+)", bar.get_text())
    pct = int(m.group(1)) if m else 0
    state.vehicle_health = pct
    cost = _parse_repair_cost(state.page_html)
    cost_txt = f", repair cost ${cost:,}" if cost is not None else ""
    state.add_log(f"Check vehicle: health {pct}%{cost_txt}.")
    return pct


def handle_repair_vehicle(action: Action, state: GameState) -> bool:
    if _REPAIRS_URL not in (state.current_url or ""):
        _nav(_u(_REPAIRS_URL), state)
    if not _check_session(state):
        return False
    if "/localcity/local.asp" in browser.current_url():
        state.add_log("Repair vehicle: repairs unavailable (local.asp redirect).")
        return False
    if _NO_VEHICLE_TEXT in state.page_html.lower():
        state.add_log("Repair vehicle: no vehicle to repair.")
        return False
    repair_soup = BeautifulSoup(state.page_html, "html.parser")
    if _construction_company_closed(repair_soup):
        _hold_travel_construction_closed(state, "Repair vehicle")
        return False
    no_repairs = repair_soup.find("div", id="fail")
    if no_repairs and "doesn't need any repairs" in no_repairs.get_text():
        state.add_log("Repair vehicle: vehicle doesn't need any repairs.")
        return False
    if repair_soup.find("select", attrs={"name": "display"}) is None:
        # No booking form: the vehicle is already booked in for repairs. Clicking
        # the missing form would just time out, so wait for the repair instead.
        _mark_vehicle_in_repair()
        state.add_log("Repair vehicle: vehicle is already booked in for repairs — "
                      f"waiting for the repairs journal (max {_VEHICLE_REPAIR_FALLBACK // 60}m).")
        return True
    cost = _parse_repair_cost(state.page_html)
    if cost is None:
        state.add_log("Repair vehicle: could not parse repair cost — attempting repair anyway.")
    elif state.clean_money < cost:
        state.add_log(f"Repair vehicle: costs ${cost:,} but only ${state.clean_money:,} on hand, "
                      f"withdrawing ${cost:,}.")
        handle_withdraw(Action("withdraw", amount=cost), state)
        if state.clean_money < cost:
            state.add_log("Repair vehicle: insufficient funds — skipping.")
            return False
        # Withdrawing leaves the browser on the bank page — return to the repair form.
        _nav(_u(_REPAIRS_URL), state)
        if not _check_session(state):
            return False
    page = browser.page()
    page.select_option("select[name='display']", "Yes")
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    if _NO_VEHICLE_TEXT in state.page_html.lower():
        state.add_log("Repair vehicle: booking failed.")
        return False
    _mark_vehicle_in_repair()
    state.add_log("Repair vehicle: repair booked successfully.")
    return True


# City (lower-cased) -> monotonic time until which travel there is paused,
# set when travel.asp / airport.asp shows the city closed (lockdown).
_closed_city_until: "dict[str, float]" = {}
_CLOSED_CITY_COOLDOWN = 3600


def closed_city_cooldown_active(city: str) -> bool:
    """True while travel to `city` is paused because it was found closed.
    Only that city is paused; travel elsewhere is unaffected."""
    return time.monotonic() < _closed_city_until.get((city or "").lower(), 0.0)


def closed_city_cooldowns() -> "set[str]":
    """Lower-cased cities currently paused because they were found closed."""
    now = time.monotonic()
    return {c for c, until in _closed_city_until.items() if now < until}


def _closed_city_cooldown(state: GameState, target: str, reason: str):
    """A closed destination pauses travel to that city for 1 hour, so
    auto-travel tasks stop retrying it every cycle."""
    _closed_city_until[target.lower()] = time.monotonic() + _CLOSED_CITY_COOLDOWN
    state.add_log(f"Travel: {target} is closed ({reason}) — not travelling, "
                  f"pausing travel to {target} for 1 hour.")


def _drug_stock_travel_check(state: GameState) -> bool:
    """Pre-travel check for drug house ranks: False (travel blocked) while carrying
    drug house stock, unless the Drugs-tab override is on."""
    from tasks.middling import DRUG_HOUSE_RANKS
    from state import norm_rank
    if norm_rank(state.rank) not in DRUG_HOUSE_RANKS or _drug_stock_override():
        return True
    if drug_stock_travel_block_active():
        state.add_log(f"Travel: carrying drug house stock — travel blocked "
                      f"({drug_stock_travel_block_remaining() // 60 + 1}m left).")
        return False
    _nav(_u(_DRUG_HOUSE_PATH), state)
    if not _check_session(state):
        return False
    stock = _parse_contact_stock(BeautifulSoup(state.page_html, "html.parser"))
    if not stock:
        state.add_log("Travel: couldn't read the drug house to check for stock — travelling anyway.")
        return True
    carried = _note_drug_house_stock(state, stock)
    if carried > 0:
        msg = (f"Travel: carrying {carried} unit(s) of drug house stock — travel blocked for "
               f"{DRUG_STOCK_TRAVEL_BLOCK_SECS // 60}m.")
        _notify(state, "drug_stock_travel_block", msg)
        return False
    return True


_travel_halt_logged_at: "float | None" = None


def travel_halted() -> bool:
    """True while City > Travel > "Halt all travel" is on: the bot makes no
    trips of any kind (smart travel, auto-travel, airport tab, urgent trips)."""
    return bool(cfg.load().get("travel", {}).get("halt_all", False))


def handle_travel(action: Action, state: GameState) -> int:
    """Travel to action.params["target_city"]; records the outcome for
    last_travel_outcome(). Steps that don't set an outcome themselves fall
    back to the last "Travel:" log line."""
    global _last_travel_outcome, _travel_halt_logged_at
    _last_travel_outcome = None
    if travel_halted():
        target = action.params.get("target_city", "")
        msg = "Travel is halted (City > Travel) — not travelling" + (f" to {target}." if target else ".")
        # Callers retry every cycle; keep the log to one line per 10 minutes.
        if _travel_halt_logged_at is None or time.monotonic() - _travel_halt_logged_at >= 600:
            _travel_halt_logged_at = time.monotonic()
            state.add_log(msg)
        _set_travel_outcome(False, "halted", msg)
        return 0
    log_len = len(state.log)
    result = _handle_travel(action, state)
    if _last_travel_outcome is None:
        msg = next((e.split("] ", 1)[-1] for e in reversed(state.log[log_len:])
                    if "Travel" in e), "")
        _set_travel_outcome(bool(result), "ok" if result else "failed", msg)
    return result


def _handle_travel(action: Action, state: GameState) -> int:
    global _travel_warrant_cooldown_until, _deferred_travel, _pending_vehicle_travel_target
    target = action.params.get("target_city", "")
    method = action.params.get("method", "airport")
    # A lockdown doesn't stop the character going to its own home city, and the
    # user can choose to ignore lockdowns altogether.
    is_home = bool(target) and target.lower() == (state.home_city or "").lower()
    ignore_closed = is_home or bool(cfg.load().get("travel", {}).get("ignore_closed", False))
    closed_ok_note = "home city, lockdown doesn't apply" if is_home else "override on"

    if not target:
        state.add_log("Travel: no target city specified.")
        return 0

    if state.current_city.lower() == target.lower():
        state.add_log(f"Travel: already in {target}.")
        return 1

    if not ignore_closed and closed_city_cooldown_active(target):
        state.add_log(f"Travel: {target} was closed — travel there paused (1 hour cooldown).")
        return 0

    # Urgent travel (e.g. home to make a top job forum post) ignores the
    # warrant cooldown and turns in every warrant that carries no jail time.
    urgent = bool(action.params.get("urgent"))

    # An urgent trip waiting on the travel timer goes first: no other travel
    # (smart travel, etc.) may take the timer or replace it.
    if not urgent and urgent_travel_pending():
        state.add_log(f"Travel: urgent travel to {_deferred_travel['target_city']} is waiting for the "
                      f"travel timer — skipping travel to {target}.")
        return 0

    # Pre-travel warrant check
    if not urgent and time.monotonic() < _travel_warrant_cooldown_until:
        state.add_log("Travel: warrant cooldown active — skipping travel.")
        return 0

    if not _drug_stock_travel_check(state):
        return 0

    warrant_mode = cfg.load().get("jail", {}).get("auto_warrant_handling", "none")
    result_q = queue.Queue()
    handle_check_warrants(Action("check_warrants", result_queue=result_q), state)
    try:
        warrants = result_q.get(timeout=10)
    except queue.Empty:
        warrants = []

    if warrants:
        def _jail_time_nonzero(s: str) -> bool:
            s = s.strip().lower()
            return bool(s) and s not in ("0", "—", "-", "none", "no jail", "")

        turned_in_ids = set()
        for w in warrants:
            defense = w.get("defense", "").strip().lower()
            jail_nz = _jail_time_nonzero(w.get("jail_time", ""))
            is_failed = defense == "failed"

            if defense not in ("failed", "no"):
                if defense:
                    state.add_log(
                        f"Warrant {w['case_id']}: unexpected defense value "
                        f"'{w['defense']}' — skipping."
                    )
                continue

            should_turn_in = (
                warrant_mode == "all"
                or (warrant_mode == "failed_no_jail"   and is_failed and not jail_nz)
                or (warrant_mode == "failed_incl_jail" and is_failed)
                or (urgent and not jail_nz)
            )

            if should_turn_in:
                handle_turn_in_warrant(
                    Action("turn_in_warrant", url=w["turn_in_url"], case_id=w["case_id"],
                           jail_time=w.get("jail_time", ""), css=w.get("css", ""),
                           fine=w.get("fine", ""), defense=w.get("defense", "")),
                    state,
                )
                turned_in_ids.add(w["case_id"])

        remaining = [w for w in warrants if w["case_id"] not in turned_in_ids]
        if remaining:
            ids = ", ".join(w["case_id"] for w in remaining)
            if urgent:
                # The caller retries; don't block everyone else's travel for an hour.
                msg = (f"Travel: {len(remaining)} outstanding warrant(s) with jail time ({ids}) — "
                       f"can't travel to {target}.")
                state.add_log(msg)
                _notify(state, "warrants_outstanding", msg)
                return 0
            msg = (f"Travel: {len(remaining)} outstanding warrant(s) ({ids}) — "
                   f"aborting travel for 1 hour.")
            state.add_log(msg)
            _travel_warrant_cooldown_until = time.monotonic() + 3600
            _notify(state, "warrants_outstanding", msg)
            return 0

    # If the travel timer isn't free, defer this travel until it is (state is
    # fresh from the warrant-check navigation above). A missing timer entry means
    # travel is available (the game only shows the timer while on cooldown).
    if "travel" in state.timers and not state.timer_ready("travel"):
        _deferred_travel = {"target_city": target, "method": method}
        if urgent:
            _deferred_travel["urgent"] = True
        state.add_log(f"Travel: travel timer not ready — {'urgent ' if urgent else ''}travel to {target} "
                      f"deferred until it's free.")
        _set_travel_outcome(False, "deferred",
                            f"Travel timer not ready — travel to {target} will run when it's free.")
        return 0

    # Black market: buy low here to sell high at the target (never blocks the trip).
    if not urgent:
        black_market_pre_travel(state, target)

    # Travel fails silently without enough cash on hand — top up from the bank first.
    if state.clean_money < _TRAVEL_MIN_CLEAN:
        state.add_log(f"Travel: clean money ${state.clean_money:,} below ${_TRAVEL_MIN_CLEAN:,}, "
                      f"withdrawing ${_TRAVEL_MIN_CLEAN:,}.")
        handle_withdraw(Action("withdraw", amount=_TRAVEL_MIN_CLEAN), state)

    if method == "own_vehicle":
        global _no_vehicle_cooldown_until
        if time.monotonic() < _no_vehicle_cooldown_until:
            state.add_log("Travel: no-vehicle cooldown active — skipping travel.")
            return 0
        if vehicle_repair_pending():
            state.add_log(f"Travel: vehicle is in for repairs — skipping travel to {target} "
                          f"(up to {vehicle_repair_remaining() // 60 + 1}m left).")
            return 0
        pct = handle_check_vehicle(Action("check_vehicle"), state)
        if pct == _REPAIR_SHOP_CLOSED:
            _pending_vehicle_travel_target = target
            state.add_log(f"Travel: travel to {target} on hold — resumes when the vehicle repaired journal arrives.")
            return 0
        if pct == -1:
            # Repairs page redirected to local.asp — attempt travel anyway.
            state.add_log("Travel: repairs page unavailable (local redirect) — attempting travel anyway.")
        elif state.vehicle_health is None:
            _no_vehicle_cooldown_until = time.monotonic() + 3600
            state.add_log("Travel: no vehicle available — entering 1 hour cooldown.")
            return 0
        elif pct == 0:
            ok = handle_repair_vehicle(Action("repair_vehicle"), state)
            if ok:
                _pending_vehicle_travel_target = target
                state.add_log(f"Travel: vehicle sent for repair — travel to {target} deferred until repair complete.")
                return 1
            return 0

        # Navigate to travel.asp and parse available destinations
        _nav(_u(_TRAVEL_URL), state)
        if not _check_session(state):
            return 0
        dest = travel_parser.find_destination(
            travel_parser.parse_vehicle_destinations(state.page_html), target)
        if not dest:
            state.add_log(f"Travel: {target} not available on travel.asp.")
            return 0
        if not dest["open"]:
            if not ignore_closed or not dest["href"]:
                _closed_city_cooldown(state, target, dest["reason"])
                return 0
            state.add_log(f"Travel: {target} is closed ({dest['reason']}) — {closed_ok_note}, travelling anyway.")
        match_href = dest["href"]
        url = _u(match_href) if match_href.startswith("/") else urls.BASE_URL + "/travel/" + match_href
        _nav(url, state)
        if not _check_session(state):
            return 0
        soup = BeautifulSoup(state.page_html, "html.parser")
        if _construction_company_closed(soup):
            _hold_travel_construction_closed(state, "Travel")
            _pending_vehicle_travel_target = target
            return 0
        breakdown = soup.find(lambda tag: tag.name and "out of the blue, your" in tag.get_text(strip=True).lower())
        if breakdown:
            state.add_log(f"Travel: vehicle broke down en route to {target} — booking repair.")
            ok = handle_repair_vehicle(Action("repair_vehicle"), state)
            if ok:
                _pending_vehicle_travel_target = target
                state.add_log(f"Travel: repair booked — travel to {target} deferred until repair complete.")
                return 1
            return 0
        state.add_log(f"Travel: departing to {target} by vehicle.")
        # After travelling, re-check the vehicle and book a repair if it broke down.
        post_pct = handle_check_vehicle(Action("check_vehicle"), state)
        if state.vehicle_health is not None and post_pct == 0:
            state.add_log("Travel: vehicle broken down after travel — booking repair.")
            handle_repair_vehicle(Action("repair_vehicle"), state)
        return 1

    # Airport method
    _nav(_u(_AIRPORT_URL), state)
    if not _check_session(state):
        return 0
    if "local.asp" in browser.current_url():
        reason = _page_fail_text(state.page_html)
        msg = (f"Travel: airport not available — {reason}" if reason
               else "Travel: airport not available (redirected to local, no fail message).")
        state.add_log(msg)
        _set_travel_outcome(False, "airport_unavailable", msg.split(": ", 1)[1])
        return 0

    soup = BeautifulSoup(state.page_html, "html.parser")

    # Already holding a seat on the next flight? (Bookings table row with our
    # name, or the Cancel Booking button.)
    booked = travel_parser.own_airport_booking(state.page_html, state.own_name)
    if booked:
        _set_flight_timer(soup, state)
        where = booked["destination"]
        if where and where.lower() != target.lower():
            state.add_log(f"Travel: already booked on the next flight to {where} — "
                          f"not booking {target}.")
            return 0
        msg = (f"Flight to {where or target} already booked"
               f"{' (ticket #' + booked['ticket'] + ')' if booked['ticket'] else ''}.")
        state.add_log(f"Travel: {msg[0].lower()}{msg[1:]}")
        _set_travel_outcome(True, "already_booked", msg)
        return 1

    dest_select = soup.find("select", attrs={"name": "destination"})
    if not dest_select:
        state.add_log("Travel: could not find destination selector.")
        return 0

    dest = travel_parser.find_destination(
        travel_parser.parse_airport_destinations(state.page_html), target)
    if not dest:
        state.add_log(f"Travel: {target} not available in airport dropdown.")
        return 0
    if not dest["open"]:
        # A disabled <option> can't be selected, so the override can't help there.
        if not ignore_closed or dest["reason"] == "disabled in dropdown":
            _closed_city_cooldown(state, target, dest["reason"])
            return 0
        state.add_log(f"Travel: {target} is closed ({dest['reason']}) — {closed_ok_note}, travelling anyway.")

    match = dest["name"]
    minutes = dest["minutes"] or "?"
    page = browser.page()
    page.select_option("select[name='destination']", match)
    # Scope the click to the booking form: the bookings form above it has its
    # own name="action" submit (Cancel Booking) once a seat is held.
    page.click("form:has(select[name='destination']) input[type='submit'][name='action']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    html = browser.page().content()
    ok, msg = travel_parser.airport_booking_result(html)
    if ok is False:
        state.add_log(f"Travel: flight to {target} not booked — {msg}")
        return 0
    if ok is None and not travel_parser.own_airport_booking(html, state.own_name):
        state.add_log(f"Travel: flight to {target} not booked — no confirmation on the airport page.")
        return 0

    _set_flight_timer(BeautifulSoup(html, "html.parser"), state)
    state.add_log(f"Travel: flight to {target} booked ({minutes} min travel time).")
    _set_travel_outcome(True, "booked", f"Flight to {target} booked ({minutes} min travel time).")
    return 1


def _page_fail_text(html: str) -> str:
    """Text of the page's #fail message(s), or ""."""
    soup = BeautifulSoup(html or "", "html.parser")
    return " ".join(d.get_text(" ", strip=True) for d in soup.find_all("div", id="fail")).strip()


def _set_flight_timer(soup, state: GameState):
    """Parse data-date-end from the airport's "Next flight leaves in" timer
    (<div class="timer_tip" data-date-end=... data-text-end="Taking off...">)
    and store it in state."""
    from state import SERVER_TIME_FMT
    import time as _time
    timer_div = soup.find(attrs={"data-date-end": True, "data-text-end": True})
    if not timer_div:
        return
    end_str = timer_div.get("data-date-end", "").strip()
    try:
        from datetime import datetime
        end_dt = datetime.strptime(end_str, SERVER_TIME_FMT)
        if state.server_time:
            delta = (end_dt - state.server_time).total_seconds()
            state.flight_departs_at = _time.time() + delta
    except (ValueError, TypeError):
        pass


# ---------------------------------------------------------------------------
# Gym handler
# ---------------------------------------------------------------------------


def handle_gym(action: Action, state: GameState):
    import config as cfg
    import time
    from tasks.gym import save_last_gym_use

    gym_cfg = cfg.load().get("gym", {})
    activity = gym_cfg.get("activity", "weights")
    auto_travel = gym_cfg.get("auto_travel", False)

    # Travel to Chicago if needed
    if state.current_city != _CHICAGO:
        if travel_halted():
            return
        if not auto_travel:
            state.add_log("Gym: not in Chicago and auto-travel is off — skipping.")
            return
        global _gym_travel_cooldown_until
        state.add_log("Gym: travelling to Chicago...")
        method = "own_vehicle"
        result = handle_travel(Action("travel", target_city=_CHICAGO, method=method), state)
        if result == 0:
            _gym_travel_cooldown_until = time.monotonic() + 3600
            state.add_log("Gym: travel to Chicago failed — skipping gym for 1 hour.")
            action_log.record(state, "gym", activity, "fail", message="Travel to Chicago failed")
            return
        if state.current_city != _CHICAGO:
            _gym_travel_cooldown_until = time.monotonic() + 3600
            state.add_log(f"Gym: still not in Chicago after travel ({state.current_city}) — skipping gym for 1 hour.")
            return

    # Navigate to gym page
    _nav(_u(_GYM_URL), state)
    if not _check_session(state):
        return

    soup = BeautifulSoup(state.page_html, "html.parser")

    # Check if membership purchase form is shown
    membership_form = soup.find("select", attrs={"name": "option"})
    if membership_form and any(
        o.get("value") == "purchase" for o in membership_form.find_all("option")
    ):
        # Parse cost
        cost = 0
        cost_p = soup.find("p", string=re.compile(r"current cost", re.I))
        if cost_p:
            m = re.search(r"\$([\d,]+)", cost_p.get_text())
            if m:
                cost = int(m.group(1).replace(",", ""))

        if cost > 0 and state.clean_money < cost:
            needed = cost - state.clean_money
            state.add_log(f"Gym: need ${cost:,} for membership, have ${state.clean_money:,} — withdrawing ${needed:,}.")
            handle_withdraw(Action("withdraw", amount=needed), state)
            if state.clean_money < cost:
                state.add_log("Gym: still insufficient funds after withdrawal — skipping.")
                action_log.record(state, "gym", activity, "fail",
                                  message=f"Not enough money for membership (${cost:,})")
                return

        # Purchase membership
        page = browser.page()
        page.select_option("select[name='option']", "purchase")
        with _game_action_lock:
            page.click("input[type='submit'][name='B1']")
            page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)
        state.add_log(f"Gym: purchased membership (${cost:,}).")
        action_log.record(state, "gym", "membership", "success", amount=-cost if cost else None,
                          message=f"Purchased gym membership (${cost:,})")

        # Navigate back to gym activity page
        _nav(_u(_GYM_URL), state)
        if not _check_session(state):
            return
        soup = BeautifulSoup(state.page_html, "html.parser")

    # Do the activity
    activity_select = soup.find("select", attrs={"name": "option"})
    if not activity_select or not any(
        o.get("value") == activity for o in activity_select.find_all("option")
    ):
        state.add_log(f"Gym: activity '{activity}' not available on page.")
        action_log.record(state, "gym", activity, "fail", message="Activity not available on gym page")
        return

    page = browser.page()
    page.select_option("select[name='option']", activity)
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    save_last_gym_use(time.time())
    state.add_log(f"Gym: completed activity '{activity}'.")
    gym_ok, gym_msg = _game_result_message(state.page_html or browser.page().content())
    action_log.record(state, "gym", activity, "fail" if gym_ok is False else "success",
                      message=gym_msg if gym_ok is not None else "Completed")


def _casino_stopped(soup: "BeautifulSoup") -> bool:
    fail_div = soup.find("div", id="fail")
    if fail_div and _CASINO_STOP_TEXT in fail_div.get_text(" ", strip=True).lower():
        return True
    return _CASINO_STOP_TEXT in soup.get_text(" ", strip=True).lower()


def _parse_casino_release(soup: "BeautifulSoup", state: GameState) -> "float | None":
    """Extract the 'Try again after <date>!' timestamp from the casino fail div, anchored to wall clock."""
    from state import SERVER_TIME_FMT
    from datetime import datetime
    fail_div = soup.find("div", id="fail")
    text = fail_div.get_text(" ", strip=True) if fail_div else soup.get_text(" ", strip=True)
    m = re.search(r"Try again after (.+?)!", text, re.I)
    if not m or not state.server_time:
        return None
    try:
        release_dt = datetime.strptime(m.group(1).strip(), SERVER_TIME_FMT)
    except (ValueError, TypeError):
        return None
    offset = (release_dt - state.server_time).total_seconds()
    return time.time() + offset


def _handle_casino_stop(soup: "BeautifulSoup", state: GameState, label: str):
    from tasks.casino import save_casino_release_at
    from datetime import datetime
    release_at = _parse_casino_release(soup, state)
    if release_at is not None:
        save_casino_release_at(release_at)
        state.add_log(f"{label}: session over, locked out until {datetime.fromtimestamp(release_at).strftime('%Y-%m-%d %H:%M:%S')}.")
    else:
        # No readable "Try again after" time: wait 10 minutes rather than
        # reloading the casino every few seconds.
        save_casino_release_at(time.time() + 10 * 60)
        state.add_log(f"{label}: session over — trying again in 10 minutes.")


def _play_slots(state: GameState, bet_amount: int):
    page = browser.page()
    bet = max(100, min(99999, bet_amount))
    while True:
        soup = BeautifulSoup(page.content(), "html.parser")
        if not soup.find("input", attrs={"name": "bet"}):
            if _casino_stopped(soup):
                _handle_casino_stop(soup, state, "Casino (Slots)")
            else:
                state.add_log("Casino (Slots): bet input not found — stopping.")
            return
        page.fill("input[name='bet']", str(bet))
        page.click("input[name='B1']")
        page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)
        if not _check_session(state):
            return

        result_soup = BeautifulSoup(page.content(), "html.parser")
        if _casino_stopped(result_soup):
            _handle_casino_stop(result_soup, state, "Casino (Slots)")
            return
        if not result_soup.find("input", attrs={"name": "bet"}):
            state.add_log("Casino (Slots): no further bet form — stopping.")
            return


def _play_blackjack_hand(state: GameState, bet_amount: int) -> bool:
    """Play a single hand to completion. Returns True if another hand can be started."""
    page = browser.page()
    bet = max(100, min(50000, bet_amount))

    soup = BeautifulSoup(page.content(), "html.parser")
    if not soup.find("input", attrs={"name": "bet"}):
        if _casino_stopped(soup):
            _handle_casino_stop(soup, state, "Casino (Blackjack)")
        else:
            state.add_log("Casino (Blackjack): bet input not found — stopping.")
        return False
    page.fill("input[name='bet']", str(bet))
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    if not _check_session(state):
        return False

    while True:
        soup = BeautifulSoup(page.content(), "html.parser")
        if _casino_stopped(soup):
            _handle_casino_stop(soup, state, "Casino (Blackjack)")
            return False

        total_match = re.search(r"Current Card total\s*=\s*(\d+)", soup.get_text(" "), re.I)
        result_buttons = soup.find_all("input", attrs={"name": "result"})
        if not total_match or not result_buttons:
            outcome = soup.find("font", attrs={"color": re.compile("red|green", re.I)})
            if outcome:
                state.add_log(f"Casino (Blackjack): {outcome.get_text(strip=True)}")
            else:
                state.add_log("Casino (Blackjack): hand resolved.")

            continue_btn = soup.find("input", attrs={"name": "B1", "value": re.compile("continue", re.I)})
            if continue_btn:
                page.click("input[name='B1'][value='Continue']")
                page.wait_for_load_state("domcontentloaded")
                _refresh_state(state)
                if not _check_session(state):
                    return False
                continue_soup = BeautifulSoup(page.content(), "html.parser")
                if _casino_stopped(continue_soup):
                    _handle_casino_stop(continue_soup, state, "Casino (Blackjack)")
                    return False
            return True

        player_total = int(total_match.group(1))
        dealer_card_value = None
        dealer_label = soup.find(string=re.compile(r"Blackjack Machines 1st card", re.I))
        if dealer_label:
            dealer_img = dealer_label.find_next("img")
            if dealer_img:
                dealer_card_value = _card_rank_value(dealer_img.get("src", ""))

        if player_total >= 17:
            action_value = "Stay"
        elif player_total <= 11:
            action_value = "Hit"
        else:
            dealer_strong = dealer_card_value is None or dealer_card_value >= 7
            action_value = "Hit" if dealer_strong else "Stay"

        if not any(b.get("value") == action_value for b in result_buttons):
            state.add_log(f"Casino (Blackjack): '{action_value}' button not available — stopping.")
            return False

        page.click(f"input[name='result'][value='{action_value}']")
        page.wait_for_load_state("domcontentloaded")
        _refresh_state(state)
        if not _check_session(state):
            return False


def handle_casino(action: Action, state: GameState):
    casino_cfg = cfg.load().get("casino", {})
    activity = casino_cfg.get("activity", "slots")
    bet_amount = int(casino_cfg.get("bet_amount", 100))
    auto_travel = casino_cfg.get("auto_travel", False)

    radio_value = _CASINO_RADIO_VALUE.get(activity, "slot")

    def _load_casino_page():
        _nav(_u(_CASINO_URL), state)
        if not _check_session(state):
            return None
        return BeautifulSoup(browser.page().content(), "html.parser")

    def _has_casino_form(soup) -> bool:
        return bool(soup and soup.find("input", attrs={"name": "casinooption"}))

    soup = None
    if not _is_beirut(state.current_city):
        if not auto_travel or travel_halted():
            return
        # The remembered location can be stale or misread: load the casino page
        # first (which also re-reads the location) before deciding to travel.
        soup = _load_casino_page()
        if soup is None:
            return
        if not (_is_beirut(state.current_city) or _has_casino_form(soup)):
            where = state.current_city or "unknown"
            state.add_log(f"Casino: travelling to Beirut (location shows {where})...")
            result = handle_travel(Action("travel", target_city=_BEIRUT, method="own_vehicle"), state)
            if result == 0:
                _casino_back_off(10)
                state.add_log("Casino: travel to Beirut failed — trying again in 10 minutes.")
                return
            if not _is_beirut(state.current_city):
                _casino_back_off(10)
                state.add_log(f"Casino: still not in Beirut after travel ({state.current_city}) — trying again in 10 minutes.")
                return
            soup = None

    if soup is None or not _has_casino_form(soup):
        soup = _load_casino_page()
        if soup is None:
            return

    page = browser.page()
    if not soup.find("input", attrs={"name": "casinooption", "value": radio_value}):
        if _casino_stopped(soup):
            _handle_casino_stop(soup, state, "Casino")
            return
        fail_div = soup.find("div", id="fail")
        reason = f" Page says: {fail_div.get_text(' ', strip=True)[:150]}" if fail_div else ""
        _casino_back_off(10)
        state.add_log(f"Casino: could not find the '{activity}' option on the casino page — "
                      f"trying again in 10 minutes.{reason}")
        return
    if not _select_radio(page, "casinooption", radio_value):
        state.add_log(f"Casino: couldn't select the '{activity}' option — not submitting.")
        return
    page.click("input[name='B1']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    if not _check_session(state):
        return
    if "/localcity/local.asp" in browser.current_url():
        from tasks.casino import save_casino_release_at
        release_at = time.time() + 10 * 60
        save_casino_release_at(release_at)
        state.add_log("Casino: unavailable (redirected to local city) — retrying in 10 minutes.")
        return
    if not _check_session(state):
        return

    if activity == "blackjack":
        while _play_blackjack_hand(state, bet_amount):
            pass
    else:
        _play_slots(state, bet_amount)


_ENG_SECTION_KEYS = {
    "new building requests":    "construct_apartment",
    "business repairs":         "repair_business",
    "vehicle repair requests":  "repair_vehicle",
    "vault construction requests": "construct_vault",
}


def _eng_requester(radio) -> str:
    """Best-effort requester username for an engineering job radio.

    Prefers a profile link (``username=...``) in the radio's table row, then
    falls back to the first non-numeric cell text in that row.
    """
    row = radio.find_parent("tr") or radio.parent
    if row is None:
        return ""
    import re as _re
    for a in row.find_all("a", href=True):
        m = _re.search(r"username=([^&#]+)", a["href"], _re.I)
        if m:
            return m.group(1).strip()
    val = radio.get("value", "")
    for td in row.find_all("td"):
        txt = td.get_text(strip=True)
        if txt and not txt.isdigit() and txt != val:
            return txt
    return ""


def _eng_is_own_job(radio, own_name: str) -> bool:
    """True if this engineering job was requested by our own character."""
    own = (own_name or "").strip().lower()
    if not own:
        return False
    if radio.get("value", "").strip().lower() == own:
        return True
    if _eng_requester(radio).strip().lower() == own:
        return True
    row = radio.find_parent("tr")
    if row is not None:
        for a in row.find_all("a"):
            if a.get_text(strip=True).lower() == own:
                return True
    return False


def _click_eng_submit(page, radio_name: str, radio_value: str):
    """Click the first submit button that follows the given radio in DOM order."""
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.evaluate(f"""() => {{
            const radio = document.querySelector(
                'input[type="radio"][name="{radio_name}"][value="{radio_value}"]'
            );
            if (!radio) return;
            const allEls = Array.from(document.querySelectorAll('*'));
            const radioIdx = allEls.indexOf(radio);
            const btn = allEls.slice(radioIdx + 1).find(
                el => el.tagName === 'INPUT' && el.type === 'submit'
            );
            if (btn) btn.click();
        }}""");


def _finish_eng(state: GameState, job: str = "", target: str = ""):
    html = browser.page().content()
    _save_casework_snapshot("engineering_result", html)
    result_soup = BeautifulSoup(html, "html.parser")
    # The result div lives inside div#content but before div#shop_holder.
    # Search that outer region so section-level fail divs don't shadow it.
    pre_body = []
    content_div = result_soup.find("div", id="content")
    if content_div:
        for child in content_div.children:
            if hasattr(child, "get") and child.get("id") == "shop_holder":
                break
            pre_body.append(str(child))
    search_root = BeautifulSoup("".join(pre_body), "html.parser") if pre_body else result_soup
    # Collect all success/fail divs in document order and pick the topmost one
    all_divs = search_root.find_all("div")
    result_div = None
    is_success = False
    for div in all_divs:
        div_id = div.get("id", "")
        div_cls = set(div.get("class", []))
        if div_id == "success" or "success" in div_cls or div_cls >= {"info", "green"}:
            result_div = div
            is_success = True
            break
        if div_id == "fail" or "fail" in div_cls or div_cls >= {"info", "red"}:
            result_div = div
            is_success = False
            break
    if result_div:
        prefix = "Engineering result" if is_success else "Engineering failed"
        msg = result_div.get_text(strip=True)
        state.add_log(f"{prefix}: {msg}")
        action_log.record(state, "case_work", "engineering", "success" if is_success else "fail",
                          target=target, amount=action_log.parse_amount(msg) if is_success else None,
                          message=msg, job=job)
    else:
        state.add_log("Engineering case work: submitted.")
        action_log.record(state, "case_work", "engineering", "success", target=target,
                          message="Submitted (no result message)", job=job)
    _refresh_state(state)


def handle_check_engineering_cases(action: Action, state: GameState):
    if not state.timers.get("case", {}).get("ready", True):
        return

    tasks = action.params.get("tasks", [])
    # Build priority list; repair_business uses enabled flag, others use target
    priority = []
    task_cfg = {}
    for t in tasks:
        typ = t["type"]
        if typ == "repair_business":
            if t.get("enabled", True) is not False:
                priority.append(typ)
            task_cfg[typ] = t
        else:
            if t.get("target", "all") != "none":
                priority.append(typ)
            task_cfg[typ] = t

    page = browser.page()
    _nav(_u("/income/construction.asp"), state)
    if not _check_session(state):
        return

    html = page.content()
    soup = BeautifulSoup(html, "html.parser")
    _save_casework_snapshot("engineering", html)

    # Split page into sections by column_title divs
    sections = {}  # type_key -> list of tags between this title and the next
    current_key = None
    current_tags = []
    holder = soup.find("div", id="holder_content")
    children = holder.children if holder else soup.children
    for tag in children:
        if hasattr(tag, "get") and "column_title" in tag.get("class", []):
            if current_key:
                sections[current_key] = current_tags
            heading = tag.get_text(strip=True).lower()
            current_key = next((v for k, v in _ENG_SECTION_KEYS.items() if k in heading), None)
            current_tags = []
        elif current_key is not None:
            current_tags.append(tag)
    if current_key:
        sections[current_key] = current_tags

    def _section_soup(tags):
        combined = "".join(str(t) for t in tags)
        return BeautifulSoup(combined, "html.parser")

    def _target_ok(username, task_type):
        import case_targets
        mode = case_targets.normalize(task_cfg.get(task_type, {}).get("target", "all"))
        if case_targets.allowed(username, mode):
            return True
        if _case_skip_logged_once(("engineering", username.lower(), mode)):
                state.add_log(f"Engineering: skipping '{username}' — not allowed by target "
                          f"'{_CASE_TARGET_LABEL.get(mode, mode)}'.")
        return False

    # Try each type in priority order
    for typ in priority:
        if typ not in sections:
            continue
        sec = _section_soup(sections[typ])

        if typ == "repair_business":
            radio = sec.find("input", {"type": "radio", "name": "Req_id"})
            if not radio:
                continue
            val = radio.get("value", "")
            state.add_log(f"Engineering: repair business job #{val}.")
            browser.check_radio(page, f"input[type='radio'][name='Req_id'][value='{val}']")
            _click_eng_submit(page, "Req_id", val)
            _finish_eng(state, job=f"repair business #{val}")
            return

        if typ == "construct_apartment":
            radios = sec.find_all("input", {"type": "radio", "name": "Req_username"})
            for radio in radios:
                username = radio.get("value", "")
                # Never build our own apartment.
                if _eng_is_own_job(radio, state.own_name):
                    continue
                if not _target_ok(username, typ):
                    continue
                state.add_log(f"Engineering: construct apartment for '{username}'.")
                browser.check_radio(page, f"input[type='radio'][name='Req_username'][value='{username}']")
                _click_eng_submit(page, "Req_username", username)
                _finish_eng(state, job="construct apartment", target=username)
                return
        else:
            radios = sec.find_all("input", {"type": "radio", "name": "Req_id"})
            for radio in radios:
                val = radio.get("value", "")
                username = _eng_requester(radio)
                # Never repair our own vehicle or build our own vault.
                if _eng_is_own_job(radio, state.own_name):
                    continue
                if username and not _target_ok(username, typ):
                    continue
                label = "repair vehicle" if typ == "repair_vehicle" else "construct vault"
                state.add_log(f"Engineering: {label} job #{val}" + (f" for '{username}'" if username else "") + ".")
                browser.check_radio(page, f"input[type='radio'][name='Req_id'][value='{val}']")
                _click_eng_submit(page, "Req_id", val)
                _finish_eng(state, job=f"{label} #{val}", target=username or "")
                return



def handle_fetch_respect(action: Action, state: GameState):
    from tasks.respect import save_respect_data
    import time as _time
    if not state.own_name:
        return
    page = browser.page()
    _nav(_u(f"/userprofile.asp?username={state.own_name}"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(page.content(), "html.parser")
    bar = soup.find("div", id="respect_bar")
    if bar:
        pct = bar.get_text(strip=True)
        save_respect_data(pct, _time.time())
        state.add_log(f"Respect: {pct}")
        import sync_client
        sc = cfg.load().get("sync", {})
        if sc.get("enabled") and sc.get("server_url") and sc.get("api_key"):
            sync_client.update_respect(sc["server_url"], state.own_name, pct)
    else:
        save_respect_data(None, _time.time())
    _nav(_u("/main.asp"), state)


# ---------------------------------------------------------------------------
# In-game settings (Status → Game Settings sub-tab)
# ---------------------------------------------------------------------------

PROFILE_PATH = "/profile/default.asp"
GAME_OPTIONS_PATH = "/profile/options.asp"
QUIT_JOB_PATH = "/profile/quitjob.asp"
GAME_OPTION_FIELDS = {"lawyer": "Personallawyer", "fee": "fee", "aggvalue": "aggvalue"}
# Submit button value on quitjob.asp for each quit kind
QUIT_BUTTONS = {"career": "Quit career", "training": "Quit study / training", "crew": "Leave crew"}


def _parse_game_options(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("#holder_content") or soup
    result = {}
    for key, name in GAME_OPTION_FIELDS.items():
        inp = root.find("input", attrs={"name": name})
        result[key] = (inp.get("value") or "") if inp else None
    return result


def _game_result_message(html: str) -> "tuple[bool | None, str]":
    """(success, message) from the page after a form submit — the usual
    #success / #fail boxes, else the main content text."""
    soup = BeautifulSoup(html, "html.parser")
    ok = soup.find("div", id="success")
    if ok:
        return True, ok.get_text(" ", strip=True)
    fail = soup.find("div", id="fail")
    if fail:
        return False, fail.get_text(" ", strip=True)
    holder = soup.select_one("#holder_content")
    text = holder.get_text(" ", strip=True) if holder else ""
    return None, text[:300]


def _open_profile_subpage(state: GameState, path: str, what: str):
    """Open a /profile/ sub-page (options.asp, quitjob.asp). The game only
    serves these when they're reached from the profile page, so visit
    /profile/default.asp first and follow its link to the page (or, if that
    link isn't visible, load the page with the profile page as the referrer)."""
    _nav(_u(PROFILE_PATH), state)
    if not _check_session(state):
        raise RuntimeError("Session expired.")
    page = browser.page()
    filename = path.rsplit("/", 1)[-1]
    link = page.locator(f"a[href*='{filename}']").first
    if link.count() and link.is_visible():
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            link.click()
    else:
        page.goto(_u(path), wait_until="domcontentloaded",
                  timeout=30000, referer=_u(PROFILE_PATH))
    _refresh_state(state)
    if not _check_session(state):
        raise RuntimeError("Session expired.")
    if filename not in browser.current_url():
        raise RuntimeError(f"{what} page didn't open (ended on {browser.current_url()}).")


def _open_game_options(state: GameState):
    """Open options.asp (via the profile page) and check the form is there."""
    _open_profile_subpage(state, GAME_OPTIONS_PATH, "Options")
    page = browser.page()
    html = page.content()
    if all(v is None for v in _parse_game_options(html).values()):
        success, message = _game_result_message(html)
        raise RuntimeError(f"Game refused the options page: {message}" if message
                           else "Options form not found on the page.")


def handle_fetch_game_options(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    try:
        _open_game_options(state)
        options = _parse_game_options(browser.page().content())
        if all(v is None for v in options.values()):
            raise RuntimeError("Options form not found on the page.")
        result_q.put({"options": options})
    except Exception as e:
        result_q.put(e)
        raise


def handle_save_game_options(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    values = action.params.get("values", {})
    try:
        _open_game_options(state)
        page = browser.page()
        for key, name in GAME_OPTION_FIELDS.items():
            if key in values:
                page.fill(f"#holder_content input[name='{name}']", str(values[key]))
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            page.click("#holder_content input[type='submit'][name='Submit']")
        _refresh_state(state)
        html = page.content()
        success, message = _game_result_message(html)
        if success is None:
            message = ""  # no result box — the fallback text would just be the form
        # The game stays on options.asp after saving and shows the stored
        # values — read them from this page. A field missing from the
        # response falls back to the value that was submitted.
        parsed = _parse_game_options(html)
        options = {k: (parsed[k] if parsed.get(k) is not None else str(values.get(k, "")))
                   for k in GAME_OPTION_FIELDS}
        changed = ", ".join(f"{k} {options.get(k)!r}" for k in values)
        state.add_log(f"Game options saved ({changed})" + (f" — {message}" if message else "."))
        result_q.put({"options": options, "success": success, "message": message})
    except Exception as e:
        result_q.put(e)
        raise


def handle_quit_game(action: Action, state: GameState):
    """Quit career / study-training / crew on quitjob.asp. The page nests its
    <form>s inside a table, so in the DOM each form is empty and the selects and
    buttons aren't its descendants — the browser still ties each button to its
    form, so clicking the real button submits correctly. If a button has no
    form owner at all, the nearest preceding form is submitted directly."""
    result_q = action.params.get("result_queue")
    what = action.params.get("what", "")
    try:
        button_value = QUIT_BUTTONS[what]
        _open_profile_subpage(state, QUIT_JOB_PATH, "Quit")
        page = browser.page()
        button = page.locator(f"input[type='submit'][value='{button_value}']")
        if button.count() == 0:
            _, message = _game_result_message(page.content())
            raise RuntimeError(f"'{button_value}' button not found on {browser.current_url()}"
                               + (f" — the game showed: {message}" if message else "."))
        # The quitoption select sits just before its button in the same cell.
        select = button.locator("xpath=preceding::select[@name='quitoption'][1]")
        select.select_option("yes")
        with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
            if button.evaluate("b => !!b.form"):
                button.click()
            else:
                # No form owner (forms left empty in the markup): submit the
                # nearest preceding form ourselves with quitoption=yes.
                submitted = button.evaluate("""b => {
                    const forms = [...document.querySelectorAll("form")]
                        .filter(f => f.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
                    const form = forms[forms.length - 1];
                    if (!form) return false;
                    const opt = document.createElement("input");
                    opt.type = "hidden"; opt.name = "quitoption"; opt.value = "yes";
                    form.appendChild(opt);
                    form.submit();
                    return true;
                }""")
                if not submitted:
                    raise RuntimeError("Could not find the form for this option.")
        _refresh_state(state)
        success, message = _game_result_message(page.content())
        state.add_log(f"{button_value}: {message or 'submitted.'}")
        result_q.put({"success": success, "message": message})
    except Exception as e:
        result_q.put(e)
        raise


_PROFILE_BIONIC_SLOTS = [("brain", "Brain"), ("eye", "Eyes"), ("heart", "Heart"),
                         ("arms", "Arms"), ("legs", "Legs")]


def _download_item_images(urls):
    """Cache any profile item artwork not yet on disk (best-effort)."""
    def _fetch(url):
        try:
            resp = browser.page().request.get(url, timeout=15000)
            return resp.body() if resp.ok else None
        except Exception:
            return None
    try:
        item_images.download_missing(urls, _fetch)
    except Exception as e:
        print(f"[profile] Item image download error: {e}")


def _parse_profile_page() -> dict:
    """Parse the profile/default.asp page currently in the browser."""
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    result = {}
    img_urls = []

    def _img_key(img) -> str:
        """Cache key for an <img>, remembering its URL for download."""
        src = (img.get("src") if img else "") or ""
        if not src:
            return ""
        url = urljoin(browser.current_url(), src)
        img_urls.append(quote(url, safe=":/?&=%#"))
        return item_images.key_for_url(url)

    info_table = soup.select_one("#account_profile table.item_table")
    if info_table:
        for row in info_table.find_all("tr"):
            cells = row.find_all("td")
            for i in range(0, len(cells) - 1, 2):
                label = cells[i].get_text(strip=True).rstrip(":")
                value = cells[i + 1].get_text(strip=True)
                result[label] = value

    bionics = []
    for part, slot in _PROFILE_BIONIC_SLOTS:
        div = soup.select_one(f"#account_bionics #player_bionic{part}")
        if not div:
            continue
        a = div.find("a", class_="title")
        title = (a.get("title") if a else "") or ""
        img = div.find("img")
        src = (img.get("src") if img else "") or ""
        installed = ("not installed" not in title.lower()
                     and "blank_profile_box" not in src)
        bionics.append({"slot": slot, "installed": installed, "img": _img_key(img)})
    result["bionics"] = bionics

    weapons = []
    for tbl in soup.select(".showWeapons table.item_table"):
        w = {}
        slot_div = tbl.select_one("td[colspan] div")
        if slot_div:
            w["slot"] = slot_div.get_text(strip=True)
        item_td = tbl.find("td", class_="item_content")
        if item_td:
            b = item_td.find("b")
            w["item"] = (b or item_td).get_text(strip=True)
            serial = re.search(r"Serial:\s*#?(\d+)", item_td.get_text(" ", strip=True))
            if serial:
                w["serial"] = serial.group(1)
        w["img"] = _img_key(tbl.select_one("td[rowspan] img"))
        dur_div = tbl.select_one(".item_shots_content div")
        if dur_div:
            w["durability"] = dur_div.get_text(strip=True)
        actions = []
        action_td = tbl.select_one("td.item_content[align='center']")
        if action_td:
            for a in action_td.find_all("a"):
                href = a.get("href", "")
                label = a.get_text(strip=True)
                if href and label:
                    actions.append({"label": label, "url": href})
        w["actions"] = actions
        if w:
            weapons.append(w)
    result["weapons"] = weapons

    apt = {}
    for tbl in soup.select("#holder_content > table.item_table"):
        for row in tbl.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2:
                label = cells[-2].get_text(strip=True).rstrip(":")
                value = cells[-1].get_text(strip=True)
                if label in ("Apartment", "Status", "Storage"):
                    apt[label] = value
        apt_link = tbl.select_one("td.item_content[colspan='3'] a")
        if apt_link:
            apt["action_url"] = apt_link.get("href", "")
            apt["action_label"] = apt_link.get_text(strip=True)
        if "Apartment:" in tbl.get_text() and tbl.select_one("td[rowspan] img"):
            apt["img"] = _img_key(tbl.select_one("td[rowspan] img"))
    if apt:
        result["apartment"] = apt

    vehicles = []
    for tbl in soup.select("#holder_content > table[cellspacing='2'].item_table"):
        v = {}
        for row in tbl.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2:
                label = cells[-2].get_text(strip=True).rstrip(":")
                if label in ("Type", "Condition", "Location", "Parking/security"):
                    v[label] = cells[-1].get_text(strip=True)
                elif label == "Action":
                    actions = []
                    for a in cells[-1].find_all("a"):
                        href = a.get("href", "")
                        lbl = a.get_text(strip=True)
                        if href and lbl:
                            actions.append({"label": lbl, "url": href})
                        vid = re.search(r"[?&]id=(\d+)", href)
                        if vid:
                            v["id"] = vid.group(1)
                    v["actions"] = actions
        if v.get("Type"):
            v["img"] = _img_key(tbl.select_one("td[rowspan] img"))
            vehicles.append(v)
    result["vehicles"] = vehicles

    pets = []
    for tbl in soup.select(".showPets table.item_table"):
        p = {}
        for row in tbl.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2:
                label = cells[0].get_text(strip=True).rstrip(":")
                val = cells[-1].get_text(strip=True)
                if label in ("Name", "Breed", "Age", "Fights won", "Fights lost"):
                    p[label] = val
        slot_div = tbl.select_one("td[colspan] div")
        if slot_div:
            p["slot"] = slot_div.get_text(strip=True)
        if p.get("Breed"):
            pets.append(p)
    result["pets"] = pets

    businesses = []
    for tbl in soup.select(".showBusinesses table.item_table"):
        for row in tbl.find_all("tr")[1:]:
            cells = row.find_all("td")
            if len(cells) >= 2:
                businesses.append({
                    "name": cells[0].get_text(strip=True),
                    "next_restock": cells[1].get_text(strip=True),
                })
    result["businesses"] = businesses

    misc = []
    for tbl in soup.select("#holder_content > table.item_table"):
        for td in tbl.select("td.item_info"):
            text = td.get_text(strip=True)
            if " - " in text:
                misc.append(text)
    result["misc"] = misc

    _download_item_images(img_urls)
    return result


def handle_fetch_profile(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    try:
        _nav(_u("/profile/default.asp"), state)
        result = _parse_profile_page()
        result["in_home_city"] = _apartment_reachable(state)
        if result_q is not None:
            result_q.put(result)
    except Exception as e:
        if result_q is not None:
            result_q.put(e)
        raise


def _with_profile(state: GameState, result: dict) -> dict:
    """Attach a freshly parsed profile to a Profile-tab task result. Parses
    the current page when the game already returned to profile/default.asp,
    otherwise revisits it."""
    try:
        if "/profile/default.asp" not in browser.current_url().lower():
            _nav(_u("/profile/default.asp"), state)
            if not _check_session(state):
                return result
        result["profile"] = _parse_profile_page()
        result["profile"]["in_home_city"] = _apartment_reachable(state)
    except Exception as e:
        state.add_log(f"Profile refresh failed: {e}")
    return result


_SELL_FORM = "form:has(input[name='action'][value='sellconfirm'])"


def _page_result_div(soup):
    """First #success/#fail div that reports an action result — skips the
    profile's own "You have no armours!"-style section placeholders."""
    for div in soup.find_all("div", id=["success", "fail"]):
        if div.find_parent(class_=re.compile(r"^show")):
            continue
        return div
    return None


def _report_sale_result(state: GameState, label: str) -> dict:
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    div = _page_result_div(soup)
    if div is None:
        msg = "submitted, but the page showed no result message."
        state.add_log(f"{label}: {msg}")
        return {"ok": True, "message": msg}
    msg = div.get_text(" ", strip=True)
    ok = div.get("id") == "success"
    state.add_log(f"{label}: {msg}" if ok else f"{label} failed: {msg}")
    return {"ok": ok, "message": msg}


def _submit_sale_form(state: GameState, label: str, hidden_name: str, expected: str,
                      buyer: str, price: int) -> dict:
    """Fill and submit the weapon/vehicle sell form on the current page.
    Refuses if the form's hidden `hidden_name` value isn't `expected`, so a
    stale profile never sells the wrong item."""
    if not _check_session(state):
        return {"ok": False, "message": "Session expired."}
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    hidden = soup.select_one(f"{_SELL_FORM} input[name='{hidden_name}']")
    if hidden is None:
        div = _page_result_div(soup)
        msg = div.get_text(" ", strip=True) if div else "sell form not found."
        state.add_log(f"{label} failed: {msg}")
        return {"ok": False, "message": msg}
    actual = (hidden.get("value") or "").strip()
    if actual.lower() != expected.strip().lower():
        msg = f"the sell page is for '{actual}', not '{expected}' — refresh the profile and try again."
        state.add_log(f"{label} cancelled: {msg}")
        return {"ok": False, "message": msg}
    page = browser.page()
    form = page.locator(_SELL_FORM)
    form.locator("input[name='name']").fill(buyer)
    form.locator("input[name='price']").fill(str(price))
    form.locator("input[name='B1']").click()
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    return _report_sale_result(state, label)


def handle_sell_weapon(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    url    = action.params.get("url", "")
    weapon = action.params.get("weapon", "")
    buyer  = action.params.get("buyer", "")
    price  = int(action.params.get("price", 0))
    label  = f"Sell weapon {weapon} to {buyer} for ${price:,}"
    state.add_log(f"{label}…")
    _nav(_u(url), state)
    result = _with_profile(state, _submit_sale_form(state, label, "type", weapon, buyer, price))
    if result_q is not None:
        result_q.put(result)


def handle_cancel_weapon_sale(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    label = "Cancel weapon sales"
    _nav(_u("/weapons.asp?action=cancelsale"), state)
    if not _check_session(state):
        result = {"ok": False, "message": "Session expired."}
    else:
        result = _with_profile(state, _report_sale_result(state, label))
    if result_q is not None:
        result_q.put(result)


def handle_sell_vehicle(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    vid     = str(action.params.get("vehicle_id", ""))
    vehicle = action.params.get("vehicle", "")
    buyer   = action.params.get("buyer", "")
    price   = int(action.params.get("price", 0))
    label   = f"Sell vehicle {vehicle} to {buyer} for ${price:,}"
    state.add_log(f"{label}…")
    _nav(_u(f"/vehicles.asp?action=sell&id={vid}"), state)
    result = _with_profile(state, _submit_sale_form(state, label, "id", vid, buyer, price))
    if result_q is not None:
        result_q.put(result)


_DISPOSE_FORM = "form:has(input[name='action'][value='disposeaction'])"


def _dispose_form_fields() -> "dict | None":
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    form = soup.select_one(_DISPOSE_FORM)
    if form is None:
        return None
    hidden = {i.get("name"): (i.get("value") or "").strip()
              for i in form.find_all("input", attrs={"type": "hidden"})}
    options = [{"value": o.get("value", ""), "label": o.get_text(strip=True)}
               for o in form.select("select[name='dispose'] option")]
    question = form.find(string=re.compile(r"dispose", re.I))
    return {"weapon": hidden.get("type", ""), "id": hidden.get("id", ""), "options": options,
            "question": question.strip() if question else ""}


def _open_dispose_page(state: GameState, url: str, label: str) -> "tuple[dict | None, dict | None]":
    """Navigate to a weapon dispose link. Returns (form fields, None) or
    (None, failure result)."""
    _nav(_u(url), state)
    if not _check_session(state):
        return None, {"ok": False, "message": "Session expired."}
    fields = _dispose_form_fields()
    if fields is None:
        div = _page_result_div(BeautifulSoup(browser.page().content(), "html.parser"))
        msg = div.get_text(" ", strip=True) if div else "dispose form not found."
        state.add_log(f"{label} failed: {msg}")
        return None, {"ok": False, "message": msg}
    return fields, None


def handle_fetch_dispose_weapon(action: Action, state: GameState):
    """Open a weapon's dispose page and return its confirmation form."""
    result_q = action.params.get("result_queue")
    fields, fail = _open_dispose_page(state, action.params.get("url", ""), "Dispose weapon")
    result = fail or {"ok": True, "message": "", "form": fields}
    if result_q is not None:
        result_q.put(result)


def handle_dispose_weapon(action: Action, state: GameState):
    """Confirm a weapon disposal (params: url, weapon, weapon_id from the
    fetched form). Refuses if the page is now for a different weapon."""
    result_q = action.params.get("result_queue")
    weapon = action.params.get("weapon", "")
    wid    = str(action.params.get("weapon_id", ""))
    label  = f"Dispose weapon {weapon}"
    fields, result = _open_dispose_page(state, action.params.get("url", ""), label)
    if fields is not None:
        if fields["weapon"].lower() != weapon.lower() or (wid and fields["id"] != wid):
            msg = f"the dispose page is for '{fields['weapon']}', not '{weapon}' — refresh the profile and try again."
            state.add_log(f"{label} cancelled: {msg}")
            result = {"ok": False, "message": msg}
        else:
            page = browser.page()
            form = page.locator(_DISPOSE_FORM)
            form.locator("select[name='dispose']").select_option("Yes")
            form.locator("input[name='B1']").click()
            page.wait_for_load_state("domcontentloaded")
            _refresh_state(state)
            result = _report_sale_result(state, label)
    result = _with_profile(state, result)
    if result_q is not None:
        result_q.put(result)


def handle_weapon_link(action: Action, state: GameState):
    """Follow a one-click weapon action link (stash / carry) and report it."""
    result_q = action.params.get("result_queue")
    label = f"{action.params.get('label', 'Weapon action')} {action.params.get('weapon', '')}".strip()
    _nav(_u(action.params.get("url", "")), state)
    if not _check_session(state):
        result = {"ok": False, "message": "Session expired."}
    else:
        result = _with_profile(state, _report_sale_result(state, label))
    if result_q is not None:
        result_q.put(result)


def handle_repair_vehicle_ui(action: Action, state: GameState):
    """Repair from the Profile tab, then revisit the profile."""
    result_q = action.params.get("result_queue")
    ok = handle_repair_vehicle(action, state)
    result = {"ok": bool(ok),
              "message": "Repair booked." if ok else "Repair not booked — see the log for why."}
    result = _with_profile(state, result)
    if result_q is not None:
        result_q.put(result)


_APARTMENT_URL = "/profile/dirty.asp"
# The stash page is recognised by its controls, not the form's action attribute.
_APT_MARKERS = "input[name='stashoption'], input[name='amount'], table#profile_dirty"


def _strong_ints(el) -> list:
    return [int(re.sub(r"[^\d]", "", b.get_text()) or 0) for b in el.find_all("strong")] if el else []


def _parse_apartment(state: GameState) -> "dict | None":
    """Stash figures and drug rows from the current dirty.asp page, or None
    if the stash form isn't there."""
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    if not soup.select_one(_APT_MARKERS):
        return None
    img_urls = []
    data = {"dirty_on_hand": state.dirty_money}

    money_td = soup.find(lambda t: t.name == "td" and "You currently have" in t.get_text())
    nums = _strong_ints(money_td)
    data["money_stashed"] = nums[0] if len(nums) > 0 else 0
    data["money_max"] = nums[1] if len(nums) > 1 else 0

    drug_div = soup.find(lambda t: t.name == "div" and "You can stash another" in t.get_text()
                         and not t.find("div"))
    nums = _strong_ints(drug_div)
    data["drug_room"] = nums[0] if len(nums) > 0 else 0
    data["drug_max"] = nums[1] if len(nums) > 1 else 0

    drugs = []
    for tr in soup.select("table#profile_dirty tr"):
        inputs = tr.find_all("input", attrs={"type": "text"})
        cells = tr.find_all("td")
        if len(inputs) != 2 or len(cells) < 6:
            continue
        img = cells[0].find("img")
        key = ""
        if img and img.get("src"):
            url = quote(urljoin(browser.current_url(), img["src"]), safe=":/?&=%#")
            img_urls.append(url)
            key = item_images.key_for_url(url)

        def _num(td):
            return int(re.sub(r"[^\d]", "", td.get_text()) or 0)

        drugs.append({
            "name": cells[1].get_text(strip=True),
            "img": key,
            "carrying": _num(cells[2]),
            "stashed": _num(cells[3]),
            "stash_input": inputs[0].get("name", ""),
            "stash_max": int(inputs[0].get("maxlength") or 3),
            "grab_input": inputs[1].get("name", ""),
            "grab_max": int(inputs[1].get("maxlength") or 3),
        })
    data["drugs"] = drugs
    _download_item_images(img_urls)
    return data


def _apartment_ready() -> bool:
    return browser.page().locator(_APT_MARKERS).count() > 0


def _apartment_reachable(state: GameState) -> bool:
    """False only when the bot knows it's outside the home city (the apartment
    can only be managed at home). Unknown cities don't hide it."""
    if not state.home_city or not state.current_city:
        return True
    return state.in_home_city()


_apartment_tab = None


def _apartment_page():
    """The dedicated tab the Apartment overlay works in (opened on first use)."""
    global _apartment_tab
    if _apartment_tab is None or _apartment_tab.is_closed():
        _apartment_tab = browser.new_page()
    return _apartment_tab


def _in_apartment_tab(handler):
    """Run an apartment handler against its own tab, so other bot tasks
    navigating the main tab never pull the stash page out from under it."""
    def run(action: Action, state: GameState):
        if not _apartment_reachable(state):
            return handler(action, state)  # refuses before navigating; no tab needed
        with browser.use_page(_apartment_page()):
            return handler(action, state)
    return run


def handle_close_apartment_tab(action: Action, state: GameState):
    global _apartment_tab
    result_q = action.params.get("result_queue")
    if _apartment_tab is not None:
        browser.close_page(_apartment_tab)
        _apartment_tab = None
    if result_q is not None:
        result_q.put({"ok": True, "message": ""})


def _open_apartment(state: GameState) -> "dict | None":
    """Open profile/dirty.asp so its stash form is on screen. Tries the URL
    directly, then via the profile's Enter/Manage link (the game may want
    the profile page as referrer). Returns a failure result dict (ok False)
    when the form still isn't there, else None."""
    if not _apartment_reachable(state):
        return {"ok": False, "message": f"You're in {state.current_city} — the apartment can only "
                                        f"be managed in your home city ({state.home_city})."}
    _nav(_u(_APARTMENT_URL), state)
    if not _check_session(state):
        return {"ok": False, "message": "Session expired."}
    if _apartment_ready():
        return None

    first_url = browser.current_url()
    _nav(_u("/profile/default.asp"), state)
    if not _check_session(state):
        return {"ok": False, "message": "Session expired."}
    page = browser.page()
    link = page.locator("a[href*='dirty.asp']")
    if link.count() > 0:
        link.first.click()
        page.wait_for_load_state("domcontentloaded")
    else:
        page.goto(_u(_APARTMENT_URL), referer=_u("/profile/default.asp"),
                  wait_until="domcontentloaded", timeout=30000)
    _refresh_state(state)
    if _apartment_ready():
        return None

    soup = BeautifulSoup(page.content(), "html.parser")
    div = _page_result_div(soup)
    if div:
        msg = div.get_text(" ", strip=True)
    else:
        heading = soup.select_one("#holder_top h1")
        where = heading.get_text(" ", strip=True) if heading else (soup.title.get_text(strip=True) if soup.title else "")
        msg = (f"the stash form wasn't on dirty.asp — the bot landed on {browser.current_url()}"
               f"{f' ({where})' if where else ''}; first try landed on {first_url}.")
    return {"ok": False, "message": msg}


def _apartment_submit(state: GameState, label: str, submit_selector: str) -> dict:
    page = browser.page()
    page.locator(submit_selector).first.click()
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    result = _report_sale_result(state, label)
    result["apartment"] = _parse_apartment(state)
    return result


def handle_fetch_apartment(action: Action, state: GameState):
    result_q = action.params.get("result_queue")
    result = _open_apartment(state)
    if result is None:
        result = {"ok": True, "message": "", "apartment": _parse_apartment(state)}
    else:
        state.add_log(f"Open apartment failed: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_apartment_money(action: Action, state: GameState):
    """Stash or grab dirty money (params: mode "stash"|"grab", amount)."""
    result_q = action.params.get("result_queue")
    mode   = action.params.get("mode", "")
    amount = int(action.params.get("amount", 0))
    label  = f"{'Stash' if mode == 'stash' else 'Grab'} dirty money ${amount:,}"
    result = _open_apartment(state)
    if result is None:
        page = browser.page()
        browser.check_radio(page, "#stashmoney" if mode == "stash" else "#grabmoney")
        page.fill("input[name='amount']", str(amount))
        result = _apartment_submit(state, label, "input[name='amount'] ~ input[type='submit']")
    else:
        state.add_log(f"{label} failed: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_stash_drugs(action: Action, state: GameState):
    """Fill the drug stash/grab boxes (params: values {input name: units}) and submit."""
    result_q = action.params.get("result_queue")
    values = {k: int(v) for k, v in (action.params.get("values") or {}).items() if int(v) > 0}
    label = "Stash/grab drugs"
    result = _open_apartment(state)
    if result is None:
        apt = _parse_apartment(state) or {}
        names = {d[k] for d in apt.get("drugs", []) for k in ("stash_input", "grab_input")}
        unknown = [k for k in values if k not in names]
        if unknown or not values:
            msg = (f"the page has no drug box named {', '.join(unknown)}." if unknown
                   else "no amounts entered.")
            state.add_log(f"{label} failed: {msg}")
            result = {"ok": False, "message": msg, "apartment": apt}
        else:
            parts = []
            for d in apt["drugs"]:
                s, g = values.get(d["stash_input"], 0), values.get(d["grab_input"], 0)
                if s:
                    parts.append(f"stash {s} {d['name']}")
                if g:
                    parts.append(f"grab {g} {d['name']}")
            label = f"Drugs ({', '.join(parts)})"
            page = browser.page()
            for name, v in values.items():
                page.fill(f"table#profile_dirty input[name='{name}']", str(v))
            result = _apartment_submit(state, label, "table#profile_dirty tr.none input[type='submit']")
    else:
        state.add_log(f"{label} failed: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_navigate(action: Action, state: GameState):
    url = action.params.get("url", "")
    if url:
        if url.startswith("/"):
            url = _u(url)
        _nav(url, state)


def _parse_event_consumables(soup, state: GameState):
    """Parse the #eventboss_collecteditems block into
    state.event_consumables = {name: {"qty": int, "url": str}}."""
    container = soup.find("div", id="eventboss_collecteditems")
    if not container:
        return
    items = {}
    for div in container.find_all("div", onclick=True):
        oc = div.get("onclick", "")
        tm = re.search(r"type=([A-Za-z0-9_]+)", oc)
        if not tm:
            continue
        name = tm.group(1)
        um = re.search(r"href='([^']+)'", oc)
        url = (um.group(1) if um else "").replace("&amp;", "&")
        qm = re.search(r"Collected:\s*(\d+)", div.get_text())
        qty = int(qm.group(1)) if qm else 0
        items[name] = {"qty": qty, "url": url}
    state.event_consumables = items


def handle_event_consume(action: Action, state: GameState):
    """Consume one event-boss item by following its consume URL."""
    name = action.params.get("name", "")
    url  = action.params.get("url", "")
    if not url:
        return
    if url.startswith("http"):
        full = url
    elif url.startswith("/"):
        full = _u(url)
    else:
        full = _u("/" + url)

    _nav(full, state)
    if not _check_session(state):
        return

    soup = BeautifulSoup(browser.page().content(), "html.parser")
    success = soup.find("div", id="success")
    fail    = soup.find("div", id="fail")
    if success:
        state.add_log(f"Event consume {name}: {success.get_text(strip=True)}")
        ec = (state.event_consumables or {}).get(name)
        if ec and ec.get("qty", 0) > 0:
            ec["qty"] -= 1  # keep local count accurate between bossevent visits
    elif fail:
        msg = fail.get_text(strip=True)
        state.add_log(f"Event consume {name} failed: {msg}")
        # Out of stock — zero it locally so we stop retrying until next visit.
        if any(p in msg.lower() for p in ("do not have", "don't have", "none left", "0x")):
            if name in (state.event_consumables or {}):
                state.event_consumables[name]["qty"] = 0
    else:
        state.add_log(f"Event consume {name}: submitted (no result div).")
    _refresh_state(state)


def _parse_whacks_survived(soup):
    """Whacks-survived count from a profile page, or None."""
    a = soup.find("a", id=re.compile(r"^award_survived"))
    if not a:
        return None
    m = re.search(r"(\d+)\s+survived whacks", a.get("title", ""))
    return int(m.group(1)) if m else None


_DEAD_STATUSES = {"murdered": "Murdered", "suicide": "Suicide"}


def _profile_status_field(soup) -> str:
    """Value of the profile's "Status:" field (e.g. Alive, Murdered, Suicide), or ""."""
    for td in soup.find_all(["td", "th"]):
        label = td.get_text(" ", strip=True).rstrip(":").strip().lower()
        if label == "status":
            val = td.find_next_sibling(["td", "th"])
            if val:
                return val.get_text(" ", strip=True)
    return ""


def _profile_death_cause(soup) -> str:
    """"Murdered" or "Suicide" when the profile's Status field says so, else ""."""
    return _DEAD_STATUSES.get(_profile_status_field(soup).strip().lower(), "")


def _parse_profile_status(soup) -> str:
    """Detect player status from profile page: alive, in-jail, murdered."""
    if _profile_death_cause(soup):
        return "murdered"
    text = soup.get_text(" ", strip=True).lower()
    if "has been murdered" in text or "rest in peace" in text:
        return "murdered"
    city_cell = soup.find("td", string=re.compile(r"Home\s*City", re.I))
    if city_cell:
        val = city_cell.find_next_sibling("td")
        if val and val.get_text(strip=True).lower() in ("heaven", "hell"):
            return "murdered"
    if "currently in jail" in text or "maximum security" in text:
        return "in-jail"
    return "alive"


def _parse_last_activity(soup) -> str:
    """Extract last-activity text from profile page, or empty string."""
    cell = soup.find("td", string=re.compile(r"Last\s*Activity", re.I))
    if cell:
        val = cell.find_next_sibling("td")
        if val:
            return val.get_text(strip=True)
    return ""


def _war_mode_is_server() -> bool:
    c = cfg.load()
    wm = c.get("war_mode", {})
    sc = c.get("sync", {})
    return (wm.get("mode") == "server"
            and sc.get("enabled") and sc.get("server_url") and sc.get("api_key"))


def handle_ws_monitor(action: Action, state: GameState):
    """Sweep the War Mode watch lists, parsing whacks-survived from each
    profile. In local mode, war_mode.record_ws stamps a whack + logs an event.
    In server mode, only reports to Player Hub (no local storage).
    Reports results to Player Hub if configured."""
    import war_mode
    import war_hub_client
    server_mode = _war_mode_is_server()
    if state.server_time is not None:
        war_mode.set_server_now(state.server_time)
    target = (action.params.get("target") or "").strip()
    # Names handed out by the hub (war_hub_tasks): check those, and hand the
    # readings back through result_queue instead of reporting them here.
    hub_names = action.params.get("names")
    result_queue = action.params.get("result_queue")
    if hub_names:
        server_mode = True
        pairs = [("", n) for n in hub_names]
    elif server_mode:
        pairs = war_mode.all_names_from_hub()
    else:
        pairs = war_mode.all_names()
    if target:
        pairs = [(s, n) for (s, n) in pairs if n.lower() == target.lower()]
    if not pairs:
        return
    checked = whacked = 0
    hub_records = []
    for side, name in pairs:
        try:
            _nav(_u(f"/userprofile.asp?username={name}"), state)
            if not _check_session(state):
                return
            soup = BeautifulSoup(browser.page().content(), "html.parser")
            ws = _parse_whacks_survived(soup)
            if ws is None:
                continue
            if not server_mode and war_mode.record_ws(name, side, ws):
                whacked += 1
            checked += 1
            record = {"name": name, "ws": ws}
            est = state._estimated_server_time()
            if est:
                record["whack_time"] = est.strftime("%Y-%m-%d %H:%M:%S")
            status = _parse_profile_status(soup)
            if status:
                record["status"] = status
            cause = _profile_death_cause(soup)
            if cause:
                # The hub marks them dead, archives them off the whack pro
                # list and posts to the war log.
                record["death_cause"] = cause
                state.add_log(f"WS monitor: {name} is dead ({cause}).")
            last_activity = _parse_last_activity(soup)
            if last_activity:
                record["last_activity"] = last_activity
            hub_records.append(record)
        except Exception as e:
            state.add_log(f"WS monitor: error checking {name}: {e}")
    if result_queue is not None:
        result_queue.put({"type": "ws", "names": [n for _, n in pairs], "records": hub_records})
    elif hub_records:
        war_hub_client.report_ws(hub_records)
    if checked and state.current_city and result_queue is None:
        try:
            online = list(state.local_players)
            war_hub_client.report_online(state.current_city, online)
        except Exception:
            pass
    if whacked:
        state.add_log(f"WS monitor: checked {checked} name(s). {whacked} newly whacked.")
    else:
        _dbg(state, f"WS monitor: checked {checked} name(s).")


def handle_scrape_businesses(action: Action, state: GameState):
    import war_hub_client
    _nav(_u("/business/business.asp"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(state.page_html, "html.parser")
    businesses = []
    rows = soup.find_all("tr", class_="nohover")
    for row in rows:
        cells = row.find_all("td", class_="display_border")
        if len(cells) < 2:
            continue
        biz_name = cells[0].get_text(strip=True)
        if not biz_name:
            continue
        owner_cell = cells[1]
        owner_link = owner_cell.find("a")
        if owner_link:
            owner = owner_link.get_text(strip=True)
        else:
            owner = owner_cell.get_text(strip=True)
        status_span = row.find("span", class_=["sell_no", "sell_yes"])
        status = status_span.get_text(strip=True) if status_span else ""
        available = status != "Not For Sale" and status != ""
        businesses.append({
            "city": state.current_city or "",
            "business_name": biz_name,
            "owner": owner,
            "available": available,
            "status": status,
        })
    result_queue = action.params.get("result_queue")
    if result_queue is not None and state.current_city:
        result_queue.put({"type": "businesses", "city": state.current_city, "businesses": businesses})
        state.add_log(f"Business scrape: {len(businesses)} businesses in {state.current_city}.")
    elif businesses and state.current_city:
        war_hub_client.report_businesses(businesses)
        state.add_log(f"Business scrape: {len(businesses)} businesses in {state.current_city}.")
    _nav(_u("/main.asp"), state)


def _bm_traffick_free(state: GameState) -> bool:
    # A missing timer entry is treated as free; a busy timer shows as a fail div anyway.
    return "traffick" not in state.timers or state.timer_ready("traffick")


def _bm_load_market(state: GameState, upload: bool = True) -> "dict | None":
    """Open the black market and parse it. Uploads the prices to the hub and
    trims the holdings file to what the game says is held. None when the
    page redirected (cooldown set) or couldn't be read."""
    import black_market
    import black_market_trade as bmt
    import war_hub_client
    _nav(_u(black_market.PATH), state)
    if not _check_session(state):
        return None
    if not black_market.is_market_url(browser.current_url()):
        black_market.mark_unavailable()
        state.add_log("Black market: not available to this character — checking again in 1 hour.")
        return None
    market = black_market.parse_market(state.page_html)
    city = state.current_city or ""
    if not market or not city:
        state.add_log("Black market: couldn't read the prices.")
        return None
    black_market.remember(city, market)
    if upload:
        ok = war_hub_client.report_black_market(city, black_market.utc_now_str(), market["prices"])
        state.add_log(f"Black market: {len(market['prices'])} prices in {city}"
                      f"{' uploaded' if ok else ' (upload failed)'}.")
    data = bmt.load()
    if data["lots"]:
        bmt.save(bmt.reconcile(data, market["held"]))
    return market


def _bm_submit(state: GameState, option: str, qty: dict) -> "tuple[bool, str]":
    """Fill the Amount boxes and press Buy or Sell. Returns (success, message)."""
    page = browser.page()
    for item, units in qty.items():
        name = "qty" + item.replace('"', '\\"')
        page.fill(f'input[name="{name}"]', str(int(units)))
    with _game_action_lock:
        page.click(f'input[type="submit"][name="option"][value="{option}"]')
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    soup = BeautifulSoup(state.page_html, "html.parser")
    ok = soup.find("div", id="success")
    if ok:
        return True, ok.get_text(" ", strip=True)
    fail = soup.find("div", id="fail")
    return False, fail.get_text(" ", strip=True) if fail else "no result shown"


def _bm_sell(state: GameState, market: dict, data: dict, target_prices: "dict | None") -> bool:
    """Sell what clears the minimum profit here. True if a sale went through
    (which uses the trafficking timer)."""
    import black_market_trade as bmt
    s = bmt.settings()
    sells = bmt.plan_sells(market, data["lots"], s["min_profit_pct"], target_prices)
    if not sells:
        return False
    ok, msg = _bm_submit(state, "Sell", sells)
    city = state.current_city or ""
    for item, units in sells.items():
        price = market["prices"][item]
        cost = data["lots"][item]["cost"]
        pct = round(bmt.profit_pct(cost, price), 1)
        if ok:
            bmt.record_sell(data, item, units)
        action_log.record(state, "bm_sell", item, "success" if ok else "fail", target=city,
                          amount=units * price if ok else None, message=msg,
                          units=units, price=price, cost=cost, profit_pct=pct)
    bmt.save(data)
    what = ", ".join(f"{u} {i}" for i, u in sells.items())
    state.add_log(f"Black market: {'sold' if ok else 'could not sell'} {what} in {city}"
                  f"{'' if ok else ' — ' + msg}.")
    return ok


def _bm_probe_carry_limit(state: GameState, market: dict, data: dict) -> "int | None":
    """Try to buy PROBE_UNITS of the cheapest item; the fail message names the
    most the character can hold."""
    import black_market_trade as bmt
    item = min(market["prices"], key=market["prices"].get)
    ok, msg = _bm_submit(state, "Buy", {item: bmt.PROBE_UNITS})
    if ok:  # shouldn't happen, but keep the books straight if it does
        bmt.record_buy(data, item, bmt.PROBE_UNITS, market["prices"][item], state.current_city or "")
        bmt.save(data)
        state.add_log(f"Black market: carry-limit probe bought {bmt.PROBE_UNITS} {item}.")
        return None
    limit = bmt.parse_carry_limit(msg)
    if limit:
        data["carry_limit"] = limit
        data["carry_limit_checked"] = time.time()
        bmt.save(data)
        state.add_log(f"Black market: this character can carry {limit} units.")
    else:
        state.add_log(f"Black market: couldn't read the carry limit ({msg}).")
    return limit


def black_market_pre_travel(state: GameState, target: str):
    """Before travelling: sell here what's worth more here than at the target,
    otherwise buy what sells for at least the minimum profit at the target.
    Never blocks the trip: every failure just logs."""
    import black_market
    import black_market_trade as bmt
    import war_hub_client
    s = bmt.settings()
    if not s["trading_enabled"] or not war_hub_client.is_configured():
        return
    if black_market.unavailable_remaining():
        return
    if not _bm_traffick_free(state):
        state.add_log("Black market: trafficking timer busy — no trades before this trip.")
        return
    try:
        market = _bm_load_market(state)
        if not market:
            return
        data = bmt.load()
        snaps = war_hub_client.fetch_black_market(city=target, max_age_seconds=int(s["max_data_age_min"] * 60))
        target_prices = snaps[0]["prices"] if snaps else None
        # One trade per trafficking timer: a sale here goes first.
        if _bm_sell(state, market, data, target_prices):
            return
        if not target_prices:
            state.add_log(f"Black market: no prices for {target} from the last "
                          f"{s['max_data_age_min']} minutes — not buying.")
            return
        budget = bmt.spend_budget(state.clean_money, s, floor=_TRAVEL_MIN_CLEAN)
        if not bmt.plan_buys(market, target_prices, s["min_profit_pct"], budget, None):
            return
        if bmt.carry_limit_stale(data, ""):
            _bm_probe_carry_limit(state, market, data)
            market = black_market.parse_market(state.page_html) or market
        limit = data.get("carry_limit")
        room = max(0, limit - sum(market["held"].values())) if limit else 0
        buys = bmt.plan_buys(market, target_prices, s["min_profit_pct"], budget, room)
        if not buys:
            if limit and not room:
                state.add_log(f"Black market: carrying the most this character can ({limit} units).")
            return
        ok, msg = _bm_submit(state, "Buy", {item: units for item, units, _, _ in buys})
        city = state.current_city or ""
        for item, units, price, pct in buys:
            if ok:
                bmt.record_buy(data, item, units, price, city)
            action_log.record(state, "bm_buy", item, "success" if ok else "fail", target=target,
                              amount=units * price if ok else None, message=msg,
                              units=units, price=price, target_price=target_prices.get(item),
                              profit_pct=pct)
        if not ok and "space" in msg.lower():
            data["carry_limit"] = None  # probe again next time
        bmt.save(data)
        what = ", ".join(f"{u} {i} (+{p}%)" for i, u, _, p in buys)
        state.add_log(f"Black market: {'bought' if ok else 'could not buy'} {what} in {city} to sell in {target}"
                      f"{'' if ok else ' — ' + msg}.")
    except Exception as e:
        state.add_log(f"Black market: trade step failed ({e}) — travelling anyway.")


def handle_check_black_market(action: Action, state: GameState):
    """Read the local black market and upload its prices to the Player Hub."""
    _bm_load_market(state)
    _nav(_u("/main.asp"), state)


def handle_black_market_sell(action: Action, state: GameState):
    """After arriving: sell held goods that clear the minimum profit here."""
    import black_market_trade as bmt
    try:
        market = _bm_load_market(state)
        if market:
            _bm_sell(state, market, bmt.load(), None)
    except Exception as e:
        state.add_log(f"Black market: selling failed ({e}).")
    _nav(_u("/main.asp"), state)


def handle_check_jail(action: Action, state: GameState):
    import war_hub_client
    _nav(_u("/localcity/jail.asp"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(state.page_html, "html.parser")
    inmates = []
    for a in soup.find_all("a", style=lambda v: v and "color: #FFFFFF" in v):
        name = a.get_text(strip=True)
        if name:
            inmates.append(name)
    city = state.current_city or ""
    result_queue = action.params.get("result_queue")
    if city and result_queue is not None:
        result_queue.put({"type": "jail", "city": city, "inmates": inmates})
        state.add_log(f"Jail check: {len(inmates)} inmate(s) in {city}.")
    elif city:
        war_hub_client.report_jail(city, inmates)
        state.add_log(f"Jail check: {len(inmates)} inmate(s) in {city}.")
    _nav(_u("/main.asp"), state)


def handle_refresh_event_inventory(action: Action, state: GameState):
    """Visit bossevent.asp once to capture the current event-consumable stock
    (used on login so the inventory is known before any attack cycle)."""
    _nav(_u("/conflict/bossevent.asp"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    _parse_event_consumables(soup, state)
    n = len(state.event_consumables or {})
    state.add_log(f"Event inventory refreshed: {n} item type(s) collected.")


def handle_event_boss(action: Action, state: GameState):
    """Attack the event boss on /conflict/bossevent.asp.

    Follows the ATTACK! link (id changes over time — matched on action=attack,
    not the exact URL) and logs the success/fail result. When no attack link is
    present the boss is assumed to be respawning; sets state._event_boss_hold so
    the task backs off for 5 minutes."""
    page = browser.page()
    _nav(_u("/conflict/bossevent.asp"), state)
    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    _parse_event_consumables(soup, state)

    attack_href = None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "bossevent.asp" in href and "action=attack" in href:
            attack_href = href
            break

    if not attack_href:
        state._event_boss_hold = True
        state.add_log("Event Boss: no attack link — boss respawning, holding 5 min.")
        return

    if attack_href.startswith("http"):
        url = attack_href
    elif attack_href.startswith("/"):
        url = _u(attack_href)
    else:
        url = _u("/conflict/" + attack_href)

    _nav(url, state)
    if not _check_session(state):
        return

    result_soup = BeautifulSoup(page.content(), "html.parser")
    success = result_soup.find("div", id="success")
    fail    = result_soup.find("div", id="fail")
    if success:
        state.add_log(f"Event Boss attack: {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"Event Boss attack: {fail.get_text(strip=True)}")
    else:
        state.add_log("Event Boss attack: no success/fail result parsed.")


def handle_launder_money(action: Action, state: GameState):
    global _launder_cooldown_until, _launder_cooldown_city
    page = browser.page()
    _nav(_u("/income/laundering.asp"), state)

    if not _check_session(state):
        return

    soup = BeautifulSoup(page.content(), "html.parser")
    contacts = []
    for td in soup.find_all("td", class_="display_border"):
        link = td.find("a", href=lambda h: h and "laundering.asp?action=launder" in h)
        if link:
            href = link["href"]
            m = re.search(r"id=(\d+)", href)
            if m:
                contacts.append({"name": link.get_text(strip=True), "id": m.group(1)})

    if not contacts:
        _launder_cooldown_until = time.monotonic() + 1800
        _launder_cooldown_city = state.current_city
        state.add_log("Laundering: no contacts available — cooling down for 30 minutes.")
        return

    preferred = [n.lower() for n in action.params.get("preferred_contacts", [])]
    matches = [c for c in contacts if c["name"].lower() in preferred] if preferred else []
    chosen = random.choice(matches) if matches else random.choice(contacts)

    state.add_log(f"Laundering: selected contact {chosen['name']}.")
    _nav(_u(f"/income/laundering.asp?action=launder&id={chosen['id']}"), state)

    if not _check_session(state):
        return

    soup2 = BeautifulSoup(page.content(), "html.parser")

    max_amount = 0
    font_tag = soup2.find("font", size="1", string=re.compile(r"\$[\d,]+\s*max", re.IGNORECASE))
    if font_tag:
        m = re.search(r"\$([\d,]+)", font_tag.get_text())
        if m:
            max_amount = int(m.group(1).replace(",", ""))

    if max_amount <= 0:
        state.add_log("Laundering: could not parse max launder amount from page.")
        return

    configured = action.params.get("launder_amount", 0)
    if configured == 0:
        amount = min(max_amount, state.dirty_money)
    else:
        amount = min(max_amount, configured, state.dirty_money)

    amount_input = page.query_selector("input.input[name='amount']")
    if not amount_input:
        state.add_log("Laundering: amount input not found on page.")
        return

    amount_input.fill(str(amount))
    with _game_action_lock:
        page.click("input[type='submit'][name='B1']")
        page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)

    # Sending dirty money to a banker contact to be laundered (kind = contact).
    ok, msg = _game_result_message(state.page_html or page.content())
    if ok is False:
        state.add_log(f"Laundering: sending ${amount:,} through {chosen['name']} failed — {msg}")
    else:
        state.add_log(f"Laundering: submitted ${amount:,} through {chosen['name']}."
                      + (f" — {msg}" if ok and msg else ""))
    action_log.record(state, "launder", chosen["name"], "fail" if ok is False else "success",
                      target=chosen["name"], amount=amount, message=msg if ok is not None else "")


def handle_scrape_player(action: Action, state: GameState):
    username = action.params.get("username", "")
    if not username:
        return
    url = f"{urls.BASE_URL}/userprofile.asp?username={username}"
    page = browser.page()
    resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
    if not resp or resp.status != 200:
        state.add_log(f"Scrape: failed to load profile for {username}")
        return
    soup = BeautifulSoup(page.content(), "html.parser")
    data = {}
    for row in soup.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) >= 2:
            key = cells[0].get_text(strip=True).rstrip(":").lower()
            val = cells[1].get_text(strip=True)
            if key == "sex":
                data["sex"] = val
            elif key == "wealth":
                data["wealth"] = val
            elif key == "scripting":
                data["scripting"] = val
    gf_holder = soup.find(id="profile_gf_holder")
    if gf_holder:
        gf_text = gf_holder.get_text(strip=True)
        if gf_text:
            data["godfather"] = gf_text
    crew_holder = soup.find(id="profile_crew_holder")
    if crew_holder:
        crew_text = crew_holder.get_text(strip=True)
        if crew_text:
            data["crew_name"] = crew_text
    regime_holder = soup.find(id="regime_holder")
    if regime_holder:
        capo_names = [a.get_text(strip=True) for a in regime_holder.find_all("a") if a.get_text(strip=True)]
        if capo_names:
            data["capos"] = ", ".join(capo_names)
    import player_db
    player_db.update_scraped_data(username, data)
    state.add_log(f"Scrape: updated profile for {username}")


# ---------------------------------------------------------------------------
# Skills handlers
# ---------------------------------------------------------------------------

def handle_discover_skills(action: Action, state: GameState):
    _nav(_u("/income/charskills.asp"), state)
    if not _check_session(state):
        return
    soup = BeautifulSoup(state.page_html, "html.parser")
    found = set()
    for form in soup.find_all("form", action=True):
        if "charskills.asp" not in form.get("action", ""):
            continue
        skill_input = form.find("input", attrs={"name": "skill", "type": "hidden"})
        if skill_input and skill_input.get("value"):
            found.add(skill_input["value"])
    state.available_skills = found
    if found:
        state.add_log(f"Skills: discovered {len(found)} — {', '.join(sorted(found))}")
    else:
        state.add_log("Skills: none unlocked.")
    _nav(_u("/main.asp"), state)


# A skill aimed at a player who isn't in the bot's city fails with a message
# mentioning the city or location; All Seeing Eye then moves to the next target.
_SKILL_OUT_OF_CITY_RE = re.compile(r"\bcity\b|same location|not (?:in|at) (?:your|the same)", re.I)
# "Your target must be alive and not in jail!" — All Seeing Eye puts that
# target on a cooldown and moves to the next one.
_SKILL_TARGET_JAILED_RE = re.compile(r"alive and not in jail|target is in jail", re.I)


def handle_use_skill(action: Action, state: GameState):
    skill_id = action.params.get("skill_id", "")
    target = action.params.get("target", "")
    skill_name = action.params.get("skill_name", skill_id)
    update_respect = action.params.get("update_respect", False)
    state.last_skill_result = {"ok": False, "message": "", "out_of_city": False}

    _nav(_u("/income/charskills.asp"), state)
    if not _check_session(state):
        return
    page = browser.page()
    soup = BeautifulSoup(state.page_html, "html.parser")
    form = None
    for f in soup.find_all("form", action=True):
        si = f.find("input", attrs={"name": "skill", "type": "hidden"})
        if si and si.get("value") == skill_id:
            form = f
            break
    if not form:
        state.add_log(f"{skill_name}: skill form not found on page.")
        return
    target_input = form.find("input", attrs={"name": "target"})
    if not target_input:
        state.add_log(f"{skill_name}: no target input found.")
        return
    selector = f"form:has(input[name='skill'][value='{skill_id}'])"
    page.fill(f"{selector} input[name='target']", target)
    page.click(f"{selector} input[name='doskill']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    result_soup = BeautifulSoup(state.page_html, "html.parser")
    success = result_soup.find("div", id="success")
    fail = result_soup.find("div", id="fail")
    claim_id = action.params.get("respect_claim_id")
    if success:
        msg = success.get_text(strip=True)
        state.last_skill_result = {"ok": True, "message": msg, "out_of_city": False}
        state.add_log(f"{skill_name} ({target}): {msg}")
        if claim_id is not None:
            _report_respect_to_hub(target, claim_id, msg, state)
        elif update_respect:
            import player_db
            player_db.update_respect(target, msg)
        return
    if fail:
        text = fail.get_text(strip=True)
        jailed = bool(_SKILL_TARGET_JAILED_RE.search(text))
        state.last_skill_result = {"ok": False, "message": text, "target_jailed": jailed,
                                   "out_of_city": not jailed and bool(_SKILL_OUT_OF_CITY_RE.search(text))}
    else:
        text = result_soup.get_text(" ", strip=True)[:200]
        state.last_skill_result = {"ok": False, "message": text, "out_of_city": False}
    state.add_log(f"{skill_name} ({target}): {text}")
    if claim_id is not None:
        _release_respect_claim(claim_id, state)


_ASE_RE = re.compile(r"determine that (?P<username>\S+) has (?P<respect>\d+) respect", re.I)
_JOURNAL_TS_FMT = "%m/%d/%Y %I:%M:%S %p"


def _release_respect_claim(claim_id, state: GameState):
    import sync_client
    try:
        sync_client.respect_report({"claim_id": claim_id, "ok": False})
    except Exception as e:
        state.add_log(f"All Seeing Eye: could not release hub claim: {e}")


def _find_ase_journal_entry(target: str, state: GameState) -> "dict | None":
    """Newest All Seeing Eye journal entry about `target`."""
    from tasks.journal import _parse_journal_rows
    _nav(_u("/journal/journal.asp"), state)
    soup = BeautifulSoup(browser.page().content(), "html.parser")
    for e in _parse_journal_rows(soup):
        if "all seeing eye" not in e.get("title", "").lower():
            continue
        m = _ASE_RE.search(e.get("text", ""))
        if m and m.group("username").lower() == target.lower():
            return e
    return None


def _report_respect_to_hub(target: str, claim_id, msg: str, state: GameState):
    """Read the All Seeing Eye result from the journal and report it to Player Hub."""
    import player_db
    import sync_client
    entry = None
    try:
        entry = _find_ase_journal_entry(target, state)
    except Exception as e:
        state.add_log(f"All Seeing Eye: journal read failed: {e}")
    finally:
        _nav(_u("/main.asp"), state)
    text = entry["text"] if entry else msg
    m = _ASE_RE.search(text)
    if not m:
        state.add_log(f"All Seeing Eye ({target}): respect not found in result; releasing hub claim.")
        _release_respect_claim(claim_id, state)
        return
    journal_ts = entry["time"] if entry and entry.get("time") else ""
    if not journal_ts:
        est = state._estimated_server_time()
        if est is None:
            state.add_log(f"All Seeing Eye ({target}): no journal time; releasing hub claim.")
            _release_respect_claim(claim_id, state)
            return
        journal_ts = est.strftime(_JOURNAL_TS_FMT)
    respect = int(m.group("respect"))
    player_db.update_respect(target, str(respect))
    try:
        result = sync_client.respect_report({
            "claim_id": claim_id, "username": target, "respect": respect,
            "journal_ts": journal_ts, "raw_text": text,
        })
        state.add_log(f"All Seeing Eye ({target}): respect {respect} reported to hub"
                      f"{' (already recorded)' if result.get('duplicate') else ''}.")
    except Exception as e:
        state.add_log(f"All Seeing Eye ({target}): hub report failed: {e}")


def handle_use_news_editor(action: Action, state: GameState):
    skill_id = action.params.get("skill_id", "")
    target = action.params.get("target", "")
    title = action.params.get("title", "")
    event = action.params.get("event", "")
    skill_name = action.params.get("skill_name", "News Editor")

    _nav(_u("/income/charskills.asp"), state)
    if not _check_session(state):
        return
    page = browser.page()
    selector = f"form:has(input[name='skill'][value='{skill_id}'])"
    soup = BeautifulSoup(state.page_html, "html.parser")
    form = None
    for f in soup.find_all("form", action=True):
        si = f.find("input", attrs={"name": "skill", "type": "hidden"})
        if si and si.get("value") == skill_id:
            form = f
            break
    if not form:
        state.add_log(f"{skill_name}: skill form not found on page.")
        return
    page.fill(f"{selector} input[name='title']", title[:30])
    page.fill(f"{selector} textarea[name='event']", event[:1000])
    page.fill(f"{selector} input[name='target']", target)
    page.click(f"{selector} input[name='doskill']")
    page.wait_for_load_state("domcontentloaded")
    _refresh_state(state)
    result_soup = BeautifulSoup(state.page_html, "html.parser")
    success = result_soup.find("div", id="success")
    fail = result_soup.find("div", id="fail")
    if success:
        state.add_log(f"{skill_name} ({target}): {success.get_text(strip=True)}")
    elif fail:
        state.add_log(f"{skill_name} ({target}): {fail.get_text(strip=True)}")
    else:
        text = result_soup.get_text(" ", strip=True)[:200]
        state.add_log(f"{skill_name} ({target}): {text}")


# ---------------------------------------------------------------------------
# Hospital (City → Hospital tab): bionic implant fitting, sex change
# ---------------------------------------------------------------------------

_HOSPITAL_BIONICS_URL   = "/localcity/hospital.asp?display=bionic"
_HOSPITAL_SEXCHANGE_URL = "/localcity/hospital.asp?display=sexchange"
_HOSPITAL_UNAVAILABLE   = "Hospital not available currently"


def _open_hospital_page(path: str, state: GameState) -> "dict | None":
    """Navigate to a hospital page. Returns a failure result dict when it
    can't be used (jailed, session expired, redirected to local.asp), else None."""
    if state.in_jail:
        return {"ok": False, "message": "You're in jail."}
    _nav(_u(path), state)
    if not _check_session(state):
        return {"ok": False, "message": "Session expired."}
    if "/localcity/local.asp" in browser.current_url():
        return {"ok": False, "message": _HOSPITAL_UNAVAILABLE}
    return None


def _hospital_cost(text: str, pattern: str) -> str:
    m = re.search(pattern, text, re.I)
    return m.group(1) if m else ""


def _hospital_submit(label: str, state: GameState) -> dict:
    """Click the B1 submit button and read the success/fail div on the next page."""
    page = browser.page()
    with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
        page.click("input[name='B1']")
    _refresh_state(state)
    soup = BeautifulSoup(page.content(), "html.parser")
    msg_div = soup.find("div", id="success") or soup.find("div", id="fail")
    if msg_div:
        ok = msg_div.get("id") == "success"
        msg = re.sub(r"\s+", " ", msg_div.get_text(" ", strip=True))
    else:
        ok, msg = False, "No result message found on the page."
    state.add_log(f"{label}: {msg}")
    return {"ok": ok, "message": msg}


def _parse_hospital_bionics(html: str) -> dict:
    """Bionics on offer: several in the bionic_choice dropdown, or one named in
    'You currently have bionic X that…', or none."""
    soup = BeautifulSoup(html, "html.parser")
    text = re.sub(r"\s+", " ", soup.get_text(" "))
    cost = _hospital_cost(text, r"cost for this is currently\s*(\$[\d,]+)")
    select = soup.find("select", attrs={"name": "bionic_choice"})
    if select:
        options = [{"value": o.get("value", ""), "label": o.get_text(strip=True).replace("\xa0", "").strip().title()}
                   for o in select.find_all("option") if o.get("value")]
        if options:
            return {"mode": "choice", "options": options, "cost": cost}
    m = re.search(r"You currently have bionic\s+(arms|legs|eyes|heart|brain)\s+that", text, re.I)
    if m:
        value = m.group(1).title()
        return {"mode": "single", "options": [{"value": value, "label": value}], "cost": cost}
    return {"mode": "none", "options": [], "cost": ""}


def handle_hospital_check(action: Action, state: GameState):
    """Read the bionics page: which bionics can be fitted and the fitting fee."""
    result_q = action.params.get("result_queue")
    result = _open_hospital_page(_HOSPITAL_BIONICS_URL, state)
    if result is None:
        result = {"ok": True, **_parse_hospital_bionics(browser.page().content())}
        if result["mode"] == "none":
            state.add_log("Hospital: no bionics available to fit.")
        else:
            names = ", ".join(o["label"] for o in result["options"])
            state.add_log(f"Hospital: bionics to fit — {names}"
                          + (f" (fee {result['cost']})" if result["cost"] else ""))
    else:
        state.add_log(f"Hospital check: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_hospital_bionics_install(action: Action, state: GameState):
    """Apply for bionic fitment (params: bionic — the chosen bionic_choice value)."""
    result_q = action.params.get("result_queue")
    choice = action.params.get("bionic", "")
    label = f"Bionic fitting ({choice})" if choice else "Bionic fitting"
    result = _open_hospital_page(_HOSPITAL_BIONICS_URL, state)
    if result is None:
        page = browser.page()
        picker = page.locator("select[name='bionic_choice']")
        if picker.count() > 0:
            values = picker.locator("option").evaluate_all("els => els.map(e => e.value)")
            if choice not in values:
                result = {"ok": False, "message": f"{choice or 'That bionic'} is no longer offered — check the hospital again."}
            else:
                picker.select_option(choice)
        if result is None and page.locator("input[name='B1']").count() == 0:
            result = {"ok": False, "message": "No bionics available to fit."}
        if result is None:
            if page.locator("select option[value='YesBionics']").count() > 0:
                page.select_option("select:has(option[value='YesBionics'])", "YesBionics")
            result = _hospital_submit(label, state)
        elif not result["ok"]:
            state.add_log(f"{label}: {result['message']}")
    else:
        state.add_log(f"{label}: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_hospital_sex_change(action: Action, state: GameState):
    """Apply for a sex change. A 'must wait 12 hours' fail message resets the
    bot's cooldown timer to the time the game gives."""
    from tasks.hospital import update_sex_change_cooldown_from_message
    result_q = action.params.get("result_queue")
    label = "Sex change"
    result = _open_hospital_page(_HOSPITAL_SEXCHANGE_URL, state)
    if result is None:
        page = browser.page()
        text = re.sub(r"\s+", " ", BeautifulSoup(page.content(), "html.parser").get_text(" "))
        cost = _hospital_cost(text, r"sex change services for\s*(\$[\d,]+)")
        if cost:
            label = f"Sex change ({cost})"
        if page.locator("select option[value='yessexchange']").count() > 0:
            page.select_option("select:has(option[value='yessexchange'])", "yessexchange")
            result = _hospital_submit(label, state)
        else:
            soup = BeautifulSoup(page.content(), "html.parser")
            msg_div = soup.find("div", id="fail") or soup.find("div", id="success")
            msg = re.sub(r"\s+", " ", msg_div.get_text(" ", strip=True)) if msg_div else ""
            result = {"ok": False, "message": msg or "Sex change not available."}
            state.add_log(f"{label}: {result['message']}")
        if not result["ok"]:
            update_sex_change_cooldown_from_message(result["message"], state)
    else:
        state.add_log(f"{label}: {result['message']}")
    if result_q is not None:
        result_q.put(result)


def handle_promo_forum_post(action: Action, state: GameState):
    """Pending top job forum post: get home (urgently — turning in warrants
    with no jail time), then post in the sniper's thread and confirm it."""
    import promo_post
    if not promo_post.pending_for(state):
        return
    if not state.in_home_city():
        home = state.home_city
        if not home:
            state.add_log("Top job post: home city unknown — can't travel to post.")
            return
        if urgent_travel_pending():
            return  # already queued for the moment the travel timer frees up
        state.add_log(f"Top job post: in {state.current_city or '?'} — travelling home to {home} urgently.")
        if not handle_travel(Action("travel", target_city=home, method="own_vehicle", urgent=True), state):
            if urgent_travel_pending():
                return  # travel timer busy: the trip runs as soon as it's free
            if not state.in_home_city():
                handle_travel(Action("travel", target_city=home, method="airport", urgent=True), state)
        _nav(_u("/main.asp"), state)
        if not state.in_home_city():
            return  # retried by PromoForumPostTask
    try:
        promo_post.post_and_verify(browser.page(), state)
    finally:
        _refresh_state(state)


HANDLERS = {
    "login": handle_login,
    "check_earns": handle_check_earns,
    "refresh_earn_catalog": handle_refresh_earn_catalog,
    "earn_planner_check": handle_earn_planner_check,
    "clear_earn_queue": handle_clear_earn_queue,
    "manual_earn": handle_manual_earn,
    "bulk_add_launder_contacts": handle_bulk_add_launder_contacts,
    "check_banking_cases": handle_check_banking_cases,
    "add_launder_contact": handle_add_launder_contact,
    "check_lawyer_cases": handle_check_lawyer_cases,
    "do_crime": handle_do_crime,
    "event_boss": handle_event_boss,
    "event_consume": handle_event_consume,
    "refresh_event_inventory": handle_refresh_event_inventory,
    "ws_monitor": handle_ws_monitor,
    "scrape_businesses": handle_scrape_businesses,
    "check_jail": handle_check_jail,
    "check_black_market": handle_check_black_market,
    "black_market_sell": handle_black_market_sell,
    "crossroad": handle_crossroad,
    "interact": handle_interact,
    "check_weapon": handle_check_weapon,
    "consume": handle_consume,
    "refresh_state": handle_refresh_state,
    "payback": handle_payback,
    "probe_agcrime":        handle_probe_agcrime,
    "check_bionics":        handle_check_bionics,
    "check_weapon_store":   handle_check_weapon_store,
    "do_community_service": handle_community_service,
    "automation_queue": handle_automation_queue,
    "do_dog_trains": handle_do_dog_trains,
    "do_fire_duties": handle_fire_duties,
    "collect_business_profit": handle_collect_business_profit,
    "poll_agg_list": handle_poll_agg_list,
    "do_career_training": handle_career_training,
    "do_university":      handle_university,
    "do_training_centre": handle_training_centre,
    "do_armed_robbery": handle_armed_robbery,
    "do_torch_business": handle_torch_business,
    "do_drug_manufacturing": handle_drug_manufacturing,
    "launder_money": handle_launder_money,
    "check_hospital_cases": handle_check_hospital_cases,
    "check_fire_cases": handle_check_fire_cases,
    "check_engineering_cases": handle_check_engineering_cases,
    "jail_duties": handle_jail_duties,
    "jail_action": handle_jail_action,
    "jail_consume": handle_jail_consume,
    "clear_jail_duty_queue": handle_clear_jail_duty_queue,
    "deposit": handle_deposit,
    "withdraw": handle_withdraw,
    "jailbreak_plan": handle_jailbreak_plan,
    "jailbreak_execute": handle_jailbreak_execute,
    "jailbreak_calloff": handle_jailbreak_calloff,
    "check_journals": handle_check_journals,
    "archive_journals": handle_archive_journals,
    "journal_action": handle_journal_action,
    "check_comms": handle_check_comms,
    "send_comms": handle_send_comms,
    "reply_comms": handle_reply_comms,
    "archive_comms": handle_archive_comms,
    "check_drug_trade": handle_check_drug_trade,
    "do_middling": handle_do_middling,
    "middle_notify": handle_middle_notify,
    "send_blind_eye": handle_send_blind_eye,
    "load_drug_contacts": handle_load_drug_contacts,
    "load_contact_stock": handle_load_contact_stock,
    "load_carrying_stock": handle_load_carrying_stock,
    "buy_contact_drugs": handle_buy_contact_drugs,
    "create_drug_offer": handle_create_drug_offer,
    "load_drug_house_stock": handle_load_drug_house_stock,
    "buy_drug_house": handle_buy_drug_house,
    "add_drug_contact": handle_add_drug_contact,
    "load_dealer_contacts": handle_load_dealer_contacts,
    "load_contact_prices": handle_load_contact_prices,
    "set_contact_prices": handle_set_contact_prices,
    "do_blind_eye": handle_blind_eye,
    "check_warrants": handle_check_warrants,
    "turn_in_warrant": handle_turn_in_warrant,
    "apply_illness_treatment": handle_apply_illness_treatment,
    "do_gym": handle_gym,
    "play_casino": handle_casino,
    "do_bank_invest": handle_bank_invest,
    "check_vehicle": handle_check_vehicle,
    "repair_vehicle": handle_repair_vehicle,
    "travel": handle_travel,
    "promo_forum_post": handle_promo_forum_post,
    "fetch_respect": handle_fetch_respect,
    "fetch_profile": handle_fetch_profile,
    "sell_weapon": handle_sell_weapon,
    "cancel_weapon_sale": handle_cancel_weapon_sale,
    "sell_vehicle": handle_sell_vehicle,
    "fetch_apartment": _in_apartment_tab(handle_fetch_apartment),
    "close_apartment_tab": handle_close_apartment_tab,
    "fetch_dispose_weapon": handle_fetch_dispose_weapon,
    "dispose_weapon": handle_dispose_weapon,
    "weapon_link": handle_weapon_link,
    "repair_vehicle_ui": handle_repair_vehicle_ui,
    "apartment_money": _in_apartment_tab(handle_apartment_money),
    "hospital_check": handle_hospital_check,
    "hospital_bionics_install": handle_hospital_bionics_install,
    "hospital_sex_change": handle_hospital_sex_change,
    "stash_drugs": _in_apartment_tab(handle_stash_drugs),
    "fetch_game_options": handle_fetch_game_options,
    "save_game_options": handle_save_game_options,
    "quit_game": handle_quit_game,
    "navigate": handle_navigate,
    "scrape_player": handle_scrape_player,
    "discover_skills": handle_discover_skills,
    "use_skill": handle_use_skill,
    "use_news_editor": handle_use_news_editor,
}


def _crash_report(kind: str, err, state: GameState, action: str):
    try:
        import crash_report
        crash_report.capture(kind, err, state, action)
    except Exception:
        pass


def _restart_main_browser(state: GameState):
    """Restart the main browser through the bot's restart path, so crash-loop
    backoff and drug-store tab cleanup apply here too."""
    import bot as _bot
    _bot._restart_browser(state)


_SITE_DOWN_BACKOFFS = (30, 60, 120, 300)  # seconds; stays at the last one


def mark_site_down(state: GameState):
    """Game site not responding: pause tasks and schedule a probe load."""
    now = time.time()
    if not state.site_down_since:
        state.site_down_since = now
    wait = _SITE_DOWN_BACKOFFS[min(state.site_down_backoff, len(_SITE_DOWN_BACKOFFS) - 1)]
    state.site_down_backoff += 1
    state.site_down_until = now + wait
    state.add_log(f"Game site not responding — pausing tasks, checking again in {wait}s.")


def probe_site(state: GameState) -> bool:
    """One load of the game page after a site-down pause. Returns True (and
    clears the pause) once the site answers; otherwise backs off further.
    Only a real redirect to the login page counts as logged out."""
    page = browser.page()
    try:
        page.goto(_u("/loggedin.asp?display=play"), wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        browser.record_nav_failure()
        if (browser.is_lost_error(str(e)) or "chrome-error://" in str(e)
                or browser.should_restart_for_nav_failures()):
            # A hung Chrome looks the same as a down site; a fresh one rules it out.
            state.add_log("Still can't load the game — restarting browser.")
            _restart_main_browser(state)
        mark_site_down(state)
        return False
    browser.record_nav_success()
    down_for = int(time.time() - state.site_down_since) if state.site_down_since else 0
    state.site_down_until = state.site_down_since = 0.0
    state.site_down_backoff = 0
    try:
        _refresh_state(state)
    except Exception:
        pass
    if "default.asp" in (browser.current_url() or ""):
        state.logged_in = False
        state.add_log(f"Game site is back (down ~{down_for // 60}m {down_for % 60}s) — session ended, logging in again.")
    else:
        state.logged_in = True
        state.add_log(f"Game site is back (down ~{down_for // 60}m {down_for % 60}s) — resuming.")
    return True


class ActionExecutor:
    def execute(self, action: Action, state: GameState):
        handler = HANDLERS.get(action.kind)
        if handler:
            try:
                handler(action, state)
            except Exception as e:
                err = str(e)
                # A UI request waits on this queue; answer it now instead of
                # leaving the bot thread to wait out the request's timeout.
                rq = action.params.get("result_queue")
                if rq is not None:
                    try:
                        rq.put_nowait(e)
                    except Exception:
                        pass
                import re as _re

                # Build a human-readable log message
                if "Timeout" in err and "ms exceeded" in err:
                    ms_match = _re.search(r"(\d+)ms exceeded", err)
                    url_match = _re.search(r'navigating to "([^"]+)"', err)
                    ms = ms_match.group(1) if ms_match else "?"
                    url = url_match.group(1) if url_match else "?"
                    state.add_log(
                        f"Error executing {action.kind}: navigation timed out after {ms}ms — {url} "
                        f"(city={state.current_city}, logged_in={state.logged_in})"
                    )
                elif "interrupted by another navigation" in err:
                    url_match = _re.search(r'navigating to "([^"]+)"', err)
                    url = url_match.group(1) if url_match else "?"
                    state.add_log(
                        f"Error executing {action.kind}: navigation interrupted — {url} "
                        f"(another task likely navigated concurrently)"
                    )
                else:
                    state.add_log(f"Error executing {action.kind}: {e}")

                # Recovery — get the browser back to a known safe page
                if browser.is_lost_error(err):
                    state.add_log("Browser/page lost — restarting browser.")
                    _crash_report("crash", e, state, action.kind)
                    _restart_main_browser(state)
                elif ("interrupted by another navigation" not in err
                      and (("Timeout" in err and ("navigating to" in err or "Page.goto" in err
                                                  or "Page.reload" in err))
                           or "net::ERR_" in err)
                      and not browser.is_secondary_page_active()):
                    # The game site isn't answering. Hammering it (and marking
                    # the session logged out) only makes things worse: pause
                    # tasks and probe again with a growing back-off instead.
                    if "Timeout" in err:
                        _crash_report("timeout", e, state, action.kind)
                    browser.record_nav_failure()
                    mark_site_down(state)
                elif any(kw in err for kw in ("Timeout", "interrupted by another navigation", "net::", "ERR_")):
                    if "Timeout" in err:
                        _crash_report("timeout", e, state, action.kind)
                    browser.record_nav_failure()
                    if browser.should_restart_for_nav_failures():
                        state.add_log(
                            "Too many consecutive navigation failures — restarting browser."
                        )
                        _restart_main_browser(state)
                    else:
                        state.add_log(f"Recovering from {action.kind} error — navigating to safe page.")
                        try:
                            page = browser.page()
                            page.goto(
                                _u("/loggedin.asp?display=play"),
                                wait_until="domcontentloaded",
                                timeout=15000,
                            )
                            _refresh_state(state)
                            state.add_log("Recovery successful.")
                        except Exception as rec_err:
                            browser.record_nav_failure()
                            rec_err_str = str(rec_err)
                            state.add_log(f"Recovery navigation failed: {rec_err} — marking as logged out.")
                            state.logged_in = False
                            needs_restart = (
                                browser.is_lost_error(rec_err_str)
                                or browser.should_restart_for_nav_failures()
                                or "chrome-error://" in rec_err_str
                            )
                            if needs_restart:
                                state.add_log("Browser in broken state during recovery — restarting browser.")
                                _restart_main_browser(state)
        else:
            state.add_log(f"No handler for action: {action.kind}")

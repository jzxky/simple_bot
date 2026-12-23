"""
restock_hub.py — Share bionics / weapon store restocks with Player Hub, and use
the restock a hub user picked.

Two settings per store (config `bionics` / `weapon_store`):
  * share_restocks_hub — after a store check where any item's stock went up,
    send the hub the full stock table (before and after), the game time of
    this check and of the check before it, and the bot version. No character
    name or money. On by default.
  * use_hub_restocks   — set the buy window from the restock a hub user picked
    on the hub's Restocks page (or with the Discord button). While it is on,
    the bot's own Auto-restock detection no longer moves the window: only an
    approved restock does. Off by default.

The hub lists every report on its own; a person picks the real one. This
module polls the picked restocks in a background thread (no browser) and the
store tasks apply them on the game thread through `apply_pending()`.

All times sent and received are game server times ("YYYY-MM-DD HH:MM:SS").
"""

import logging
import threading
import time
import urllib.error
from datetime import datetime

import config as cfg
import war_hub_client

log = logging.getLogger(__name__)

STORES = ("bionics", "weapon_store")
STORE_LABELS = {"bionics": "Bionics", "weapon_store": "Weapon Store"}
TS_FMT = "%Y-%m-%d %H:%M:%S"
POLL_EVERY = 60
NOT_SUPPORTED_WAIT = 600

_lock = threading.Lock()
_latest = {}          # store -> pick dict | None, from the last good poll
_known = False        # True once a poll has answered
_rev = None
_started = False
_handled = {}         # store -> (pick id, settings rev) last looked at by apply_pending


def _store_cfg(store: str) -> dict:
    return cfg.load().get(store, {})


def sharing(store: str) -> bool:
    return bool(_store_cfg(store).get("share_restocks_hub", True)) and war_hub_client.is_configured()


def using(store: str) -> bool:
    return bool(_store_cfg(store).get("use_hub_restocks", False)) and war_hub_client.is_configured()


def fmt_server(dt) -> str:
    return dt.strftime(TS_FMT) if dt else ""


def parse_server(s) -> "datetime | None":
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19].replace("T", " "), TS_FMT)
    except ValueError:
        return None


# ---- Reporting ----

def build_report(store: str, before: dict, after: dict, observed, prev,
                 views=None, snapshot_age_s: int = 0, after_restart: bool = False) -> "dict | None":
    """The report for one store check, or None when nothing went up.

    before/after are {item: {"stock": n, "price": p}} (after) and {item: n} (before)."""
    if observed is None or not before or not after:
        return None
    items = []
    went_up = False
    for name, d in after.items():
        b = int(before.get(name, 0) or 0)
        a = int(d.get("stock", 0) or 0)
        went_up = went_up or a > b
        items.append({"name": name, "before": b, "after": a, "price": int(d.get("price", 0) or 0)})
    if not went_up:
        return None
    try:
        import remote_control
        version = remote_control._version()
    except Exception:
        version = ""
    obs = fmt_server(observed)
    return {
        "store": store,
        "observed_at": obs,
        "prev_check_at": fmt_server(prev),
        "items": items,
        "views": views,
        "snapshot_age_s": max(0, int(snapshot_age_s or 0)),
        "after_restart": bool(after_restart),
        "version": version,
        "uid": f"{store}|{obs}",
    }


def _send(payload: dict):
    for attempt in range(3):
        try:
            war_hub_client._post("/api/sync/restock/report", payload)
            return
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return            # bad report, or a hub without restocks
            log.warning("restock_hub: report failed: %s", e)
        except Exception as e:
            log.warning("restock_hub: report failed: %s", e)
        time.sleep(10 * (attempt + 1))


def report_check(store: str, state, before: dict, after: dict, prev, views=None,
                 snapshot_age_s: int = 0, after_restart: bool = False) -> bool:
    """Called after a store check. Sends a report in the background if stock went up."""
    if not after:
        return False
    payload = build_report(store, before, after, state._estimated_server_time(), prev,
                           views=views, snapshot_age_s=snapshot_age_s, after_restart=after_restart)
    if not payload:
        return False
    label = STORE_LABELS[store]
    waiting = " The buy window changes only once a restock is approved on the hub." if using(store) else ""
    if not sharing(store):
        if waiting:
            state.add_log(f"{label}: stock went up (not shared with the hub).{waiting}")
        return False
    threading.Thread(target=_send, args=(payload,), name="restock-report", daemon=True).start()
    state.add_log(f"{label}: stock went up — sent to the hub's Restocks page.{waiting}")
    return True


# ---- Using picked restocks ----

def _poll_once():
    global _rev, _known
    path = "/api/sync/restock/current"
    if _rev is not None:
        path += f"?since_rev={_rev}"
    d = war_hub_client._get(path)
    with _lock:
        if not d.get("unchanged"):
            stores = d.get("stores") or {}
            for s in STORES:
                _latest[s] = stores.get(s)
        _rev = d.get("rev")
        _known = True


def _worker():
    while True:
        time.sleep(POLL_EVERY)
        try:
            if not any(using(s) for s in STORES):
                continue
            _poll_once()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                time.sleep(NOT_SUPPORTED_WAIT)    # hub without restocks yet
            else:
                log.debug("restock_hub: poll failed: %s", e)
        except Exception as e:
            log.debug("restock_hub: poll failed: %s", e)


def start():
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_worker, name="restock-hub", daemon=True).start()


def latest(store: str):
    """(known, pick) — known is False until the hub has answered once."""
    with _lock:
        return _known, _latest.get(store)


def _hhmm(dt) -> str:
    return f"{dt.hour:02d}:{dt.minute:02d}"


def apply_pending(store: str, state, load_state, save_state) -> bool:
    """Apply a newly picked (or cleared) hub restock to the store's window settings.

    load_state/save_state are the store task's state helpers (bionics_state /
    weapon_store_state). Returns True when settings changed."""
    known, pick = latest(store)
    if not known:
        return False
    # Called on every scheduler tick: skip the config reads unless the pick
    # or the settings changed since the last look.
    import settings_rev
    key = ((pick or {}).get("pick_id"), settings_rev.get())
    if _handled.get(store) == key:
        return False
    _handled[store] = key
    if not using(store):
        return False
    st = load_state()
    applied_id = st.get("hub_pick_id")
    label = STORE_LABELS[store]

    if pick is None:
        if not applied_id:
            return False
        # The restock was cleared on the hub: drop the window it gave, if still in use.
        c = cfg.load()
        sc = c.get(store, {})
        changed = False
        if sc.get("use_time_window") and st.get("hub_window_sig") == f"{sc.get('window_start', '')}-{sc.get('window_end', '')}":
            sc["use_time_window"] = False
            cfg.save(c)
            import settings_rev
            settings_rev.bump()
            changed = True
            state.add_log(f"{label}: hub restock was cleared — 'check during window only' turned off.")
        save_state({"hub_pick_id": None, "hub_window_sig": None})
        return changed

    pid = pick.get("pick_id")
    if not pid or pid == applied_id:
        return False
    w_start = parse_server(pick.get("window_start"))
    w_end = parse_server(pick.get("window_end"))
    now = state._estimated_server_time()
    if w_start is None or w_end is None or now is None:
        _handled.pop(store, None)
        return False          # look again once the game clock is known
    if w_end <= now:
        save_state({"hub_pick_id": pid, "hub_window_sig": None})
        return False          # already over
    start_s, end_s = _hhmm(w_start), _hhmm(w_end)
    c = cfg.load()
    sc = c.setdefault(store, {})
    sc["use_time_window"] = True
    sc["window_start"] = start_s
    sc["window_end"] = end_s
    cfg.save(c)
    import settings_rev
    settings_rev.bump()
    save_state({"hub_pick_id": pid, "hub_window_sig": f"{start_s}-{end_s}"})
    who = pick.get("picked_by") or "a hub user"
    msg = f"{label} restock (hub, picked by {who}) — buy window set to {start_s}–{end_s} in-game."
    state.add_log(msg)
    if cfg.load().get("notifications", {}).get(f"{store}_restock", False):
        state.push_notification(f"{store}_restock", msg)
    return True

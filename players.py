"""
Player list management. Storage is handled by player_db (SQLite).
Public API is unchanged so bot.py / executor.py need no updates.
"""

import time

import browser
import config as cfg
import hub_errors
import yellow_pages
from tasks.base import Task
import player_db as _db

_db.init_db()

DEAD_CITIES = {"heaven", "hell", "locked"}
EXCLUDED_CITIES = {"manila"}


def _refresh_interval() -> int:
    """The setting, but never under the yellow pages' 3-hour minimum."""
    minutes = cfg.load().get("players", {}).get("refresh_interval_minutes", 180)
    return max(yellow_pages.MIN_FULL_INTERVAL, max(1, int(minutes)) * 60)


def load() -> dict:
    """Return legacy dict format for backward-compat (bot.py _should_payback etc.)."""
    players_list = _db.get_all_players()
    players_dict, agg, cw = {}, {}, {}
    for p in players_list:
        name = p["username"]
        players_dict[name] = {
            "username": name,
            "homecity": p["homecity"],
            "occupation": p["occupation"],
            "rank": p["rank"],
            "active": bool(p["active"]),
            "group": p["group_name"],
            "tags": p["tags"],
        }
        if p["agg_crimes"]:
            agg[name] = p["agg_crimes"]
        if p["case_work"]:
            cw[name] = p["case_work"]
    return {
        "players": players_dict,
        "lists": {"agg_crimes": agg, "case_work": cw},
        "groups": _db.get_groups(),
        "last_updated": _db.get_last_updated(),
    }


def refresh() -> int:
    """Refresh the local player list. Returns active player count.
    With Player Hub configured this mirrors the hub (which decides births and
    deaths); otherwise it reads the yellow pages (at most every 3 hours) and updates SQLite."""
    import sync_client
    if sync_client.hub_managed():
        sync_client.mirror_from_hub()
        return _db.get_active_count()
    count, _marked = _refresh_impl()
    return count


def fetch_skins_raw(force: bool = False) -> "list | None":
    """The player list in the old skins JSON's shape, built from the yellow
    pages career pages (the skins JSON broke in 2026-12). Read from the game at
    most every 3 hours; None when there's no new read since the last one."""
    entries, fresh = yellow_pages.fetch_all(force=force)
    return entries if fresh else None


def _refresh_impl() -> "tuple[int, int]":
    """Read the yellow pages, update SQLite. Returns (active count, dead-marked count).
    Inside the 3-hour window (nothing new read) this changes nothing."""
    raw = fetch_skins_raw()
    if raw is None:
        return _db.get_active_count(), 0

    seen = set()
    player_list = []
    for p in raw:
        name = p.get("userName", "")
        if not name:
            continue
        homecity   = p.get("userHomeCity", "")
        if homecity.lower() in EXCLUDED_CITIES:
            continue
        occupation = p.get("userOccupation", p.get("userJob", ""))
        rank       = p.get("userRank", "")
        is_dead    = homecity.lower() in DEAD_CITIES
        entry = {
            "username": name, "homecity": homecity,
            "occupation": occupation, "rank": rank, "active": not is_dead,
        }
        if p.get("userPicLink"):
            entry["pic_url"] = p["userPicLink"]
        player_list.append(entry)
        if not is_dead:
            seen.add(name)

    _db.upsert_players(player_list)

    marked = 0
    prev_active = _db.get_active_count()
    if prev_active > 0 and len(seen) < prev_active * 0.5:
        print(f"Player refresh: fetched list has only {len(seen)} active players "
              f"vs {prev_active} previously known — skipping dead-marking pass (suspect bad fetch).")
    else:
        marked = _db.mark_absent_dead(seen)

    return len(seen), marked


def download_player_images(raw: list):
    """Cache avatars for every entry that has one (the yellow pages list has none)."""
    _download_player_images([p.get("userPicLink", "") for p in raw if p.get("userPicLink")])


def _download_player_images(pic_urls: list):
    """Download unique player avatars not already cached, reusing the browser's
    authenticated request context. Failures are best-effort/non-fatal."""
    if not pic_urls:
        return
    try:
        import player_images as _pi
    except Exception:
        return

    def _fetch(url):
        try:
            resp = browser.page().request.get(url, timeout=15000)
            if resp.ok:
                return resp.body()
        except Exception:
            return None
        return None

    try:
        n = _pi.download_missing(pic_urls, _fetch)
        if n:
            print(f"[players] Downloaded {n} new player image(s).")
    except Exception as e:
        print(f"[players] Image download error: {e}")


# Thin wrappers — delegate to player_db

def set_player_group(username: str, group_name: str):
    _db.set_player_group(username, group_name)


def create_group(name: str, color: str, group_type: str = "neutral") -> bool:
    return _db.create_group(name, color, group_type)


def delete_group(name: str):
    _db.delete_group(name)


def update_group_color(name: str, color: str):
    _db.update_group_color(name, color)


def get_list(context: str) -> dict:
    store = load()
    return store["lists"].get(context, {})


# ---------------------------------------------------------------------------
# Background refresh task
# ---------------------------------------------------------------------------

class PlayerRefreshTask(Task):
    priority = 5
    label = "Player Refresh"

    def __init__(self):
        self._last_run: float = 0.0

    def can_run(self, state) -> bool:
        import sync_client
        if not cfg.load().get("players", {}).get("enabled", True):
            return False
        if sync_client.hub_managed():
            return False  # the hub decides births/deaths; SyncTask mirrors it
        return state.logged_in and time.monotonic() - self._last_run >= _refresh_interval()

    def run(self, state, executor):
        self._last_run = time.monotonic()
        count, marked = _refresh_impl()
        msg = f"Player list refreshed: {count} active players."
        if marked:
            msg += f" Marked {marked} absent player(s) as dead."
        state.add_log(msg)


class SyncTask(Task):
    priority = 6
    label = "Player Sync"

    def __init__(self):
        self._last_run: float = 0.0

    def _sync_cfg(self) -> dict:
        return cfg.load().get("sync", {})

    def can_run(self, state) -> bool:
        sc = self._sync_cfg()
        if not sc.get("enabled") or not sc.get("server_url", "").strip():
            return False
        interval = max(1, int(sc.get("interval_minutes", 2))) * 60
        return time.monotonic() - self._last_run >= interval

    def run(self, state, executor):
        import sync_client
        self._last_run = time.monotonic()
        if sync_client.hub_managed():
            try:
                r = sync_client.mirror_from_hub()
                if r["players"] or r["removed"] or r["career"] or r["groups_removed"] or r["career_removed"]:
                    state.add_log(f"Hub sync: {r['players']} player(s) updated, {r['removed']} removed, "
                                  f"{r['career']} career row(s) added, {r['career_removed']} removed.")
            except Exception as e:
                state.add_log(f"Hub sync failed: {hub_errors.describe(e, self._sync_cfg().get('server_url', ''))}")
            return
        sc = self._sync_cfg()
        url = sc.get("server_url", "").strip()
        try:
            sync_client.push_changes(url)
        except Exception as e:
            state.add_log(f"Sync push failed: {hub_errors.describe(e, url)}")
        try:
            sync_client.pull_changes(url)
        except Exception as e:
            state.add_log(f"Sync pull failed: {hub_errors.describe(e, url)}")

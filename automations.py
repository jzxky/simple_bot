"""
The game's Automations page (/automations/automations.asp): a server-side
action queue that spends the action timer for you, up to 100 queued actions.

The game gives no notice when the queue runs dry, so the bot polls
/automations/action-status.asp (a small JSON feed the page itself polls) and
loads the page to top the queue up, cancel entries that no longer match the
chosen action, or resume a paused session.

This module only parses; executor.py does the page work.
"""

import json
import os
import re

from bs4 import BeautifulSoup

PAGE_PATH = "/automations/automations.asp"
STATUS_PATH = "/automations/action-status.asp"

# Bot action type -> the add form's identifier. Community service and dog
# training use the "Smart picks" (highest available); drug manufacturing is a
# specific action, only offered to characters who can manufacture.
IDENTIFIERS = {
    "community_service": "cs_home",
    "dog_trains": "cs_dogs",
    "drug_manufacturing": "manufacture",
}

QUEUE_CAP = 100
DEFAULT_BATCH = 20      # actions to keep queued
REFILL_AT = 5           # top up once this many or fewer are left
ACTION_SECONDS = 180    # rough action timer length, for spacing polls


def identifier_for(action_type: str) -> str:
    return IDENTIFIERS.get(action_type or "", "")


def parse_status(text: str) -> dict:
    """The action-status.asp JSON -> {"ok", "status", "seconds", "done", "queued"}.
    ok is False when the feed couldn't be read (logged out, HTML error page)."""
    try:
        data = json.loads(text or "")
    except (ValueError, TypeError):
        return {"ok": False, "status": "", "seconds": 0, "done": 0, "queued": 0}
    s = data.get("session") or {}
    return {
        "ok": data.get("ok") is True,
        "status": str(s.get("status") or "none"),
        "seconds": _int(s.get("seconds_until_next_action")),
        "done": _int(s.get("actions_done")),
        "queued": _int(s.get("queued_remaining")),
    }


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _form_action(form) -> str:
    hid = form.find("input", attrs={"name": "schedule_action"})
    return (hid.get("value") or "").strip() if hid else ""


def parse_page(html: str) -> dict:
    """Everything the bot needs from the automations page.

    status:   hero countdown data-status ("active", ...), else the badge text
    seconds:  hero countdown data-seconds-remaining (to the next queued action)
    blocker:  the hero's reason line ("Cooldown active", ...)
    queued:   data-queued-remaining when shown, else the sum of row remainders
    options:  {identifier: option text} from the add form
    modes:    {identifier: data-selection-mode} ("dynamic" / "specific")
    flash:    (ok, text) of the .mm-flash-* box after a submit, or (None, "")
    rows:     [{"id", "name", "done", "total"}] queue entries
    max_add:  the add form's count max (room left in the queue)
    hero_actions: schedule_action values of the hero card's buttons (pause/resume/...)
    """
    soup = BeautifulSoup(html or "", "html.parser")
    out = {"status": "", "blocker": "", "queued": None, "seconds": 0, "options": {}, "rows": [],
           "max_add": 0, "hero_actions": [], "has_add_form": False, "modes": {},
           "flash": (None, "")}

    fl = soup.select_one("[class*='mm-flash']")
    if fl is not None:
        cls = " ".join(fl.get("class") or [])
        out["flash"] = ("success" in cls, fl.get_text(" ", strip=True))

    cd = soup.select_one(".mm-earn-hero-countdown")
    if cd is not None:
        out["status"] = (cd.get("data-status") or "").strip()
        out["seconds"] = _int(cd.get("data-seconds-remaining"))
        if cd.get("data-queued-remaining") is not None:
            out["queued"] = _int(cd.get("data-queued-remaining"))
    badge = soup.select_one(".mm-earn-hero-badge")
    if not out["status"] and badge is not None:
        out["status"] = badge.get_text(" ", strip=True).lower()
    blk = soup.select_one(".mm-earn-hero-blocker")
    if blk is not None:
        out["blocker"] = blk.get_text(" ", strip=True)
    hero = soup.select_one(".mm-earn-hero")
    if hero is not None:
        out["hero_actions"] = [a for a in (_form_action(f) for f in hero.find_all("form")) if a]

    for row in soup.select(".mm-earn-queue-row"):
        rm = row.find("input", attrs={"name": "schedule_entry_id"})
        if rm is None:
            continue  # gym rows share the class but have no remove form
        name_el = row.select_one(".mm-earn-queue-row-name")
        cnt_el = row.select_one(".mm-earn-queue-row-count")
        done = total = 0
        m = re.search(r"(\d+)\s*/\s*(\d+)", cnt_el.get_text(" ", strip=True) if cnt_el else "")
        if m:
            done, total = int(m.group(1)), int(m.group(2))
        out["rows"].append({
            "id": (rm.get("value") or "").strip(),
            "name": name_el.get_text(" ", strip=True) if name_el else "",
            "done": done, "total": total,
        })

    for form in soup.find_all("form"):
        if _form_action(form) != "add":
            continue
        sel = form.find("select", attrs={"name": "schedule_action_identifier"})
        if sel is None:
            continue
        out["has_add_form"] = True
        for opt in sel.find_all("option"):
            val = (opt.get("value") or "").strip()
            if val:
                out["options"][val] = opt.get_text(" ", strip=True)
                out["modes"][val] = (opt.get("data-selection-mode") or "specific").strip()
        cnt = form.find("input", attrs={"name": "schedule_count"})
        if cnt is not None:
            out["max_add"] = _int(cnt.get("max")) or QUEUE_CAP
        break

    if out["queued"] is None:
        out["queued"] = sum(max(0, r["total"] - r["done"]) for r in out["rows"])
    return out


def stale_rows(page: dict, keep_name: str, only_names=None) -> list:
    """Queue entries to cancel: every row whose name isn't keep_name. With
    only_names, just the rows whose name is in that set (the ones the bot
    queued), so entries the player added by hand are left alone."""
    rows = []
    for r in page["rows"]:
        if keep_name and r["name"] == keep_name:
            continue
        if only_names is not None and r["name"] not in only_names:
            continue
        rows.append(r)
    return rows


def next_poll_seconds(queued: int, seconds_to_next: int, refill_at: int = REFILL_AT) -> int:
    """How long to wait before checking again: until about refill_at actions
    are left, between 1 and 30 minutes."""
    left = max(0, queued - refill_at)
    wait = seconds_to_next + left * ACTION_SECONDS
    return max(60, min(30 * 60, wait))


# --- names the bot has queued, kept across restarts ----------------------------

def _owned_path() -> str:
    import paths
    return os.path.join(paths.data_dir(), "automation_queue.json")


def load_owned() -> set:
    try:
        with open(_owned_path(), encoding="utf-8") as f:
            return set(json.load(f).get("names", []))
    except (OSError, ValueError):
        return set()


def save_owned(names) -> None:
    try:
        with open(_owned_path(), "w", encoding="utf-8") as f:
            json.dump({"names": sorted(set(names))}, f)
    except OSError:
        pass

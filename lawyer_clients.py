"""Lawyer client list (/court/lawyer.asp?display=clients) and per-client rules.

The game lists the players who added this character as their lawyer in a
two-column table (Name | Fee). The bot reads it every so often while doing
lawyer case work and keeps the last copy in lawyer_clients.json so the UI can
show it while the bot is stopped.

Per-client rules live in config case_work.law (names, case-insensitive):
  client_skip       never defend this client's cases
  client_skip_jail  skip this client's cases that carry jail time
Priority is the existing priority_targets list.

Jail time comes from the case's "More info" page
(/court/lawyer.asp?display=moreinfo&id=N), row "Sentence: N hours".
"""

import json
import os
import re
import threading
import time

from bs4 import BeautifulSoup

import paths

REFRESH_SECONDS = 30 * 60

_lock = threading.Lock()
_refresh_requested = threading.Event()
# case id -> sentence hours (None = page could not be read). A case's
# sentence does not change, so this lives for the whole run.
_sentence_cache: dict = {}


def _path() -> str:
    return os.path.join(paths.data_dir(), "lawyer_clients.json")


def load() -> dict:
    """{"clients": [{"name", "fee"}], "updated_at": float}"""
    with _lock:
        try:
            with open(_path(), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("clients"), list):
                return data
        except (OSError, ValueError):
            pass
    return {"clients": [], "updated_at": 0}


def save(clients: list):
    data = {"clients": clients, "updated_at": time.time()}
    tmp = _path() + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, _path())
    return data


def request_refresh():
    _refresh_requested.set()


def refresh_due() -> bool:
    if _refresh_requested.is_set():
        return True
    return time.time() - float(load().get("updated_at") or 0) >= REFRESH_SECONDS


def mark_refreshed():
    _refresh_requested.clear()


def parse_clients(html: str) -> "list | None":
    """Client rows from the clients page, or None when the page has no
    Name/Fee table (not a lawyer, redirected, etc.)."""
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        if table.find("table"):
            continue
        heads = [c.get_text(strip=True).lower() for c in table.find_all("td", class_="column_title")]
        if not heads:
            heads = [c.get_text(strip=True).lower() for c in table.find_all("th")]
        if heads[:2] != ["name", "fee"]:
            continue
        clients = []
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 2 or "column_title" in (cells[0].get("class") or []):
                continue
            name = cells[0].get_text(strip=True)
            if name:
                clients.append({"name": name, "fee": cells[1].get_text(strip=True)})
        return clients
    return None


def parse_sentence_hours(html: str) -> "float | None":
    """Sentence on a case's More info page in hours, or None if not found."""
    soup = BeautifulSoup(html, "html.parser")
    for td in soup.find_all("td"):
        if td.get_text(strip=True).lower().rstrip(":") != "sentence":
            continue
        val = td.find_next_sibling("td")
        if val is None:
            return None
        text = val.get_text(" ", strip=True).lower()
        if not re.search(r"\d", text):
            return None
        hours = 0.0
        found = False
        for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]*)", text):
            found = True
            n = float(num)
            if unit.startswith("min"):
                hours += n / 60
            elif unit.startswith("day"):
                hours += n * 24
            else:
                hours += n
        return hours if found else None
    return None


def cached_sentence(case_id: str):
    """(known, hours)"""
    if case_id in _sentence_cache:
        return True, _sentence_cache[case_id]
    return False, None


def cache_sentence(case_id: str, hours):
    if len(_sentence_cache) > 5000:
        _sentence_cache.clear()
    _sentence_cache[case_id] = hours


def _names(law_cfg: dict, key: str) -> set:
    return {str(n).strip().lower() for n in (law_cfg.get(key) or []) if str(n).strip()}


def skip_names(law_cfg: dict) -> set:
    return _names(law_cfg, "client_skip")


def skip_jail_names(law_cfg: dict) -> set:
    return _names(law_cfg, "client_skip_jail")


def excluded(case: dict, law_cfg: dict) -> bool:
    """True when the case is known to be one the bot must not defend
    (used for travel / case counts; no page loads)."""
    suspect = (case.get("suspect") or "").strip().lower()
    if not suspect:
        return False
    if suspect in skip_names(law_cfg):
        return True
    if suspect in skip_jail_names(law_cfg):
        known, hours = cached_sentence(str(case.get("id") or ""))
        return known and (hours is None or hours > 0)
    return False


def clean_name_list(values) -> list:
    seen, out = set(), []
    for n in values or []:
        n = str(n or "").strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out

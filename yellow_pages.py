"""
Player list from the game's Yellow Pages (/localcity/yellowpages.asp).

Replaces the old skins JSON (/skin/updateusers.php), which broke in 2026-12.
The yellow pages show a career count table for the current city; each count is
a tiny POST form that searches every city for that career. The results table
is NAME | OCCUPATION | RANK | CITY (home city) | ONLINE and lists offline and
dead (Hell/Locked) characters too, but no avatar.

Entries keep the old JSON's field names (userName, userOccupation, userRank,
userHomeCity) so the rest of the bot and the hub read them unchanged, plus
"online" (bool) and "career" (the yellow pages category).

The whole list costs one page load plus 12 searches, so it's read at most once
every MIN_FULL_INTERVAL; callers inside that window get the last list back.
"""

import threading
import time

from bs4 import BeautifulSoup

import browser
import urls

PATH = "/localcity/yellowpages.asp"
MIN_FULL_INTERVAL = 3 * 60 * 60  # seconds between full list reads (user, 2026-12-30)

# Yellow pages career categories, as the column headings spell them.
CAREERS = ["Unemployed", "Mayor", "Bank", "Hospital", "Engineering", "Funeral",
           "Fire", "Law", "Customs", "Army", "Police", "Gangster"]

# Top job title -> yellow pages career that lists it.
TOP_JOB_CAREER = {
    "Fire Chief":           "Fire",
    "Funeral Director":     "Funeral",
    "Bank Manager":         "Bank",
    "Hospital Director":    "Hospital",
    "Chief Engineer":       "Engineering",
    "Commissioner-General": "Customs",
}

# Loads every career's search result in the page itself (the game wants the
# page loaded before its forms are posted). Returns {heading: html}.
# `form.action` is shadowed by the hidden input named "action", hence getAttribute.
_SEARCH_JS = """
async (wanted) => {
  const out = {};
  const forms = [...document.forms].filter(f =>
    (f.getAttribute('action') || '').toLowerCase().endsWith('yellowpages.asp') &&
    f.elements.length === 2 && f.elements['name'] && f.elements['action']);
  for (const f of forms) {
    const cell = f.closest('td');
    const row = cell && cell.parentElement;
    const prev = row && row.previousElementSibling;
    const idx = cell ? [...row.children].indexOf(cell) : -1;
    const head = prev && prev.children[idx] ? prev.children[idx].textContent.trim() : '';
    const key = head.toLowerCase();
    if (!key || (wanted.length && !wanted.includes(key))) continue;
    const r = await fetch(new URL(f.getAttribute('action'), location.href).href, {
      method: 'POST', credentials: 'same-origin',
      body: new URLSearchParams(new FormData(f)),
    });
    out[key] = await r.text();
    await new Promise(s => setTimeout(s, 300));
  }
  return out;
}
"""

_lock = threading.Lock()
_last_full: "list | None" = None
_last_full_at: float = 0.0


def parse_results(html: str, career: str = "") -> list:
    """Rows of a yellow pages search result as old-JSON-shaped dicts."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for row in soup.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 5 or "display_border" not in (cells[0].get("class") or []):
            continue
        name, occ, rank, city, online = (c.get_text(strip=True) for c in cells)
        if not name:
            continue
        out.append({
            "userName": name,
            "userOccupation": occ,
            "userRank": rank,
            "userHomeCity": city,
            "online": online.lower() == "yes",
            "career": career,
        })
    return out


def _search(careers: list) -> "dict | None":
    """{career: [entries]} for the given careers ([] = all). None on failure."""
    wanted = [c.lower() for c in careers]
    try:
        page = browser.page()
        page.goto(urls.BASE_URL + PATH, wait_until="domcontentloaded", timeout=15000)
        pages = page.evaluate(_SEARCH_JS, wanted)
        browser.record_nav_success()
    except Exception as e:
        err = str(e)
        if any(kw in err for kw in ("Timeout", "net::", "ERR_")):
            browser.record_nav_failure()
        print(f"[yellow pages] search failed: {e}")
        return None
    if not isinstance(pages, dict):
        return None
    names = {c.lower(): c for c in CAREERS}
    result = {}
    for key, html in pages.items():
        career = names.get(key, key.title())
        result[career] = parse_results(html or "", career)
    if wanted and not all(w in pages for w in wanted):
        print(f"[yellow pages] career page(s) missing: {[w for w in wanted if w not in pages]}")
        return None
    return result


def fetch_all(force: bool = False) -> "tuple[list | None, bool]":
    """(entries, fresh). Reads every career at most once per MIN_FULL_INTERVAL;
    inside that window the last list comes back with fresh=False."""
    global _last_full, _last_full_at
    with _lock:
        if (not force and _last_full is not None
                and time.monotonic() - _last_full_at < MIN_FULL_INTERVAL):
            return _last_full, False
        res = _search([])
        if not res:
            return _last_full, False
        entries = [e for career in CAREERS for e in res.get(career, [])]
        # Any heading not in CAREERS (a career the game adds later) still counts.
        entries += [e for k, v in res.items() if k not in CAREERS for e in v]
        if not entries:
            return _last_full, False
        _last_full, _last_full_at = entries, time.monotonic()
        return entries, True


def last_full_age() -> "float | None":
    """Seconds since the last full read, or None if never read."""
    return None if _last_full is None else time.monotonic() - _last_full_at


def fetch_career(career: str) -> "list | None":
    """Entries for one career page (fresh every call). None on failure."""
    res = _search([career])
    return None if res is None else res.get(career, [])


def holder(entries: list, title: str, city: str) -> "str | None":
    """Name of whoever holds `title` with home city `city`. The title shows in
    the occupation for most careers, but only in the rank for Customs
    (occupation is just "Customs"), so match either."""
    return next(
        (e["userName"] for e in entries
         if (e.get("userHomeCity") or "").strip() == city
         and ((e.get("userOccupation") or "").strip() == title
              or (e.get("userRank") or "").strip() == title)),
        None,
    )

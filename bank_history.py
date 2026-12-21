"""
bank_history.py — keeps the character's bank statement on the bot computer.

The game's bank.asp statement only goes back about four days, so every time
the bot loads it (deposit/invest/withdraw already do, plus a sync task), the
rows are parsed and the new ones saved to data_dir/bank.db. Bank staff also
get snapshots of bankwork.asp: the bank's totals, every account's balance and,
on request, a client's last 10 transactions.

Tables (data_dir/bank.db, gitignored via *.db):
  bank_tx         — own statement rows, one per transaction, per character
  bank_snapshots  — bankwork.asp totals (bank holdings, loans) over time
  bank_accounts   — Review Accounts rows, one set per snapshot
  bank_client_tx  — clients' transaction rows from the DETAILS page
  bank_meta       — last sync times and the like

Statement rows have no id and identical rows can share a second, so a row is
keyed by (time, text, amount, balance) and only the difference between how
often a key appears on the page and how often it is already stored gets
inserted. The game only drops rows off the old end, so this never
double-counts and never loses a row.

Everything here is read-only on the game side and never raises into the bot:
a storage problem must not stop a task.
"""

import os
import re
import sqlite3
import threading
import time as _time
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

import paths

DB_PATH = os.path.join(paths.data_dir(), "bank.db")
GAME_TIME_FMT = "%m/%d/%Y %I:%M:%S %p"
# How far back bank.asp's statement reaches (observed 2026-12-18).
STATEMENT_WINDOW_DAYS = 4

BANK_STAFF = {"bank teller", "loan officer", "bank manager"}

_lock = threading.Lock()
_initialized = False
_rev = 0

# UI requests, served by the bank history tasks on the bot thread.
_sync_requested = threading.Event()
_work_requested = threading.Event()
_details_lock = threading.Lock()
_details_requested: list = []

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bank_tx (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    character    TEXT NOT NULL,
    account      TEXT DEFAULT '',
    bank         TEXT DEFAULT '',
    server_time  TEXT NOT NULL,
    text         TEXT NOT NULL,
    kind         TEXT NOT NULL,
    counterparty TEXT DEFAULT '',
    amount       INTEGER NOT NULL,
    balance      INTEGER,
    first_seen   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_tx_char_time ON bank_tx(character, server_time);
CREATE INDEX IF NOT EXISTS idx_bank_tx_kind ON bank_tx(character, kind);

CREATE TABLE IF NOT EXISTS bank_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    character    TEXT NOT NULL,
    bank         TEXT DEFAULT '',
    server_time  TEXT NOT NULL,
    bank_total   INTEGER,
    loans_total  INTEGER,
    pending      TEXT DEFAULT '',
    accounts     INTEGER,
    accounts_total INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bank_snap ON bank_snapshots(character, server_time);

CREATE TABLE IF NOT EXISTS bank_accounts (
    snapshot_id  INTEGER NOT NULL,
    holder       TEXT NOT NULL,
    balance      INTEGER,
    loan         TEXT DEFAULT '',
    due          TEXT DEFAULT '',
    details_id   TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bank_acc ON bank_accounts(snapshot_id);

CREATE TABLE IF NOT EXISTS bank_client_tx (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    character    TEXT NOT NULL,
    holder       TEXT NOT NULL,
    server_time  TEXT NOT NULL,
    text         TEXT NOT NULL,
    kind         TEXT NOT NULL,
    counterparty TEXT DEFAULT '',
    amount       INTEGER NOT NULL,
    balance      INTEGER,
    first_seen   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_ctx ON bank_client_tx(character, holder, server_time);

CREATE TABLE IF NOT EXISTS bank_meta (
    character    TEXT NOT NULL,
    key          TEXT NOT NULL,
    value        TEXT,
    PRIMARY KEY (character, key)
);
"""

# (kind, label, regex on the transaction text, default direction).
# The direction is only a fallback: the Change cell's class says it for real.
KINDS = [
    ("deposit",        "Deposit",            re.compile(r"^Deposit$", re.I), 1),
    ("withdrawal",     "Withdrawal",         re.compile(r"^Withdrawal$", re.I), -1),
    ("transfer_fee",   "Transfer fee",       re.compile(r"^\d+(?:\.\d+)?% Transfer Fee", re.I), -1),
    ("transfer_out",   "Transfer sent",      re.compile(r"^Transferred \$[\d,]+ to (?P<cp>.+?)\.?$", re.I), -1),
    ("transfer_in",    "Transfer received",  re.compile(r"^Transfer - (?P<cp>.+?) transferred \$[\d,]+ to your account", re.I), 1),
    ("invest_start",   "Investment made",    re.compile(r"^Start of Investment", re.I), -1),
    ("invest_matured", "Investment matured", re.compile(r"^Investment Matured", re.I), 1),
    ("bank_error",     "Bank error (in)",    re.compile(r"^Bank Error in your favour", re.I), 1),
    ("auto_transfer",  "Auto transfer to client", re.compile(r"^Auto transfer to client", re.I), -1),
    ("laundering",     "Money laundering",   re.compile(r"^Money Laundering", re.I), 1),
    ("hacked",         "Account hacked",     re.compile(r"^Account Hacked", re.I), -1),
    ("loan",           "Loan",               re.compile(r"\bloan\b", re.I), 0),
    ("interest",       "Interest",           re.compile(r"\binterest\b", re.I), 0),
]
KIND_LABELS = {k: label for k, label, _, _ in KINDS}
KIND_LABELS["other"] = "Other"


def classify(text: str) -> "tuple[str, str, int]":
    """(kind, counterparty, default direction) for a statement line."""
    t = (text or "").strip()
    for kind, _, rx, sign in KINDS:
        m = rx.search(t)
        if m:
            cp = (m.groupdict().get("cp") or "").strip()
            return kind, cp, sign
    return "other", "", 0


# ── storage plumbing ─────────────────────────────────────────────────────────

def revision() -> int:
    return _rev


def _bump():
    global _rev
    _rev += 1


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def _ensure():
    global _initialized
    if _initialized:
        return
    with _conn() as c:
        c.executescript(_SCHEMA)
    _initialized = True


def _write(fn):
    """Run fn(conn) in one transaction; never raises (returns None on error)."""
    try:
        with _lock:
            _ensure()
            c = _conn()
            try:
                with c:
                    return fn(c)
            finally:
                c.close()
    except Exception:
        return None


def _read(fn, default=None):
    try:
        _ensure()
        c = _conn()
        try:
            return fn(c)
        finally:
            c.close()
    except Exception:
        return default


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _money(text) -> "int | None":
    m = re.search(r"-?\$?\s*([\d,]+)", str(text or ""))
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _game_time(text: str) -> "str | None":
    try:
        return datetime.strptime((text or "").strip(), GAME_TIME_FMT).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def get_meta(character: str, key: str, default=None):
    def run(c):
        r = c.execute("SELECT value FROM bank_meta WHERE character=? AND key=?", (character, key)).fetchone()
        return r["value"] if r else default
    return _read(run, default)


def _set_meta(c, character: str, key: str, value):
    c.execute("INSERT INTO bank_meta(character, key, value) VALUES(?,?,?) "
              "ON CONFLICT(character, key) DO UPDATE SET value=excluded.value",
              (character, key, str(value)))


# ── parsing ──────────────────────────────────────────────────────────────────

def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def parse_statement(html: str) -> "dict | None":
    """bank.asp's Balance page: account details and every statement row.

    Returns None when the page has no statement (another bank.asp option, an
    error or a redirect). Rows come newest first, as on the page."""
    soup = BeautifulSoup(html or "", "html.parser")
    page_text = _text(soup.body or soup)
    if "Online Statement" not in page_text:
        return None
    tables = soup.find_all("table", id="bank_table")
    rows = []
    for table in tables:
        for tr in table.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) != 4:
                continue
            when = _game_time(_text(tds[0]))
            if not when:
                continue  # header row
            text = _text(tds[1])
            change = _money(_text(tds[2]))
            balance = _money(_text(tds[3]))
            if change is None:
                continue
            cls = " ".join(tds[2].get("class") or [])
            kind, cp, sign = classify(text)
            if "success" in cls:
                sign = 1
            elif "fail" in cls:
                sign = -1
            elif change == 0:
                sign = 0
            rows.append({"server_time": when, "text": text, "kind": kind, "counterparty": cp,
                         "amount": change * (sign or 1),
                         "balance": balance})
    if not rows and "Closing Balance" not in page_text:
        return None
    m = re.search(r"Account #:\s*(\d+)", page_text)
    account = m.group(1) if m else ""
    m = re.search(r"Name:\s*(\S+)", page_text)
    name = m.group(1) if m else ""
    bank = ""
    node = soup.find(string=re.compile(r"\S\s+Online Bank\s*$"))
    if node:
        bank = re.sub(r"\s+Online Bank\s*$", "", str(node)).strip()
    m = re.search(r"Closing Balance:\s*\$([\d,]+)", page_text)
    closing = int(m.group(1).replace(",", "")) if m else None
    return {"account": account, "name": name, "bank": bank, "closing": closing, "rows": rows}


def parse_client_details(html: str) -> "dict | None":
    """bankwork.asp?display=details: a client's last 10 transactions
    (Date, Transaction, Debit, Credit, Balance)."""
    soup = BeautifulSoup(html or "", "html.parser")
    page_text = _text(soup.body or soup)
    m = re.search(r"Transaction History for (\S+)", page_text)
    if not m:
        return None
    holder = m.group(1)
    rows = []
    for table in soup.find_all("table", id="bank_table"):
        for tr in table.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) != 5:
                continue
            when = _game_time(_text(tds[0]))
            if not when:
                continue
            text = _text(tds[1])
            debit = _money(_text(tds[2])) or 0
            credit = _money(_text(tds[3])) or 0
            kind, cp, _ = classify(text)
            rows.append({"server_time": when, "text": text, "kind": kind, "counterparty": cp,
                         "amount": credit - debit, "balance": _money(_text(tds[4]))})
    return {"holder": holder, "rows": rows}


def parse_accounts(html: str) -> "list | None":
    """bankwork.asp?display=accounts: every account in the bank.

    The game leaves out the <tr> opening tags, so rows are rebuilt from the
    cells: each row starts at the cell holding the holder's profile link."""
    soup = BeautifulSoup(html or "", "html.parser")
    head = soup.find("td", string=re.compile(r"Account Holder"))
    if not head:
        return None
    table = head.find_parent("table")
    out, cur = [], None
    for td in table.find_all("td", class_="display_border"):
        a = td.find("a", href=re.compile(r"userprofile\.asp", re.I))
        if a:
            cur = {"holder": a.get_text(strip=True), "cells": []}
            out.append(cur)
            continue
        if cur is not None:
            cur["cells"].append(td)
    accounts = []
    for r in out:
        cells = r["cells"]
        bal = _money(_text(cells[0])) if len(cells) > 0 else None
        loan = _text(cells[1]) if len(cells) > 1 else ""
        due = _text(cells[2]) if len(cells) > 2 else ""
        did = ""
        for td in cells:
            link = td.find("a", href=re.compile(r"display=details", re.I))
            if link:
                m = re.search(r"id=(\d+)", link.get("href", ""))
                did = m.group(1) if m else ""
                break
        accounts.append({"holder": r["holder"], "balance": bal, "loan": loan, "due": due, "details_id": did})
    return accounts


def parse_loans(html: str) -> "dict | None":
    """bankwork.asp?display=loans: what the bank holds, the loans total and any
    loans waiting for approval (kept as text — none seen yet to map)."""
    soup = BeautifulSoup(html or "", "html.parser")
    box = soup.find(id="account_profile") or soup
    text = _text(box)
    m_hold = re.search(r"currently holds \$([\d,]+)", text)
    if not m_hold:
        return None
    m_loans = re.search(r"Current loans total \$([\d,]+)", text)
    pending = ""
    if not re.search(r"no loans needing your approval", text, re.I):
        after = text.split("Current loans total", 1)[-1]
        after = re.sub(r"^\s*\$[\d,]+", "", after).strip()
        pending = after[:2000]
    m_bank = re.search(r"The (.+?) Bank currently holds", text)
    return {"bank": m_bank.group(1).strip() if m_bank else "",
            "bank_total": int(m_hold.group(1).replace(",", "")),
            "loans_total": int(m_loans.group(1).replace(",", "")) if m_loans else None,
            "pending": pending}


# ── capture ──────────────────────────────────────────────────────────────────

def _insert_missing(c, table: str, scope: dict, rows: list, extra_cols=()) -> list:
    """Insert rows not yet stored (multiset difference on the row key).
    `scope` holds the columns that tie rows to one statement (character and
    account / holder). Returns the inserted rows."""
    if not rows:
        return []
    lo = min(r["server_time"] for r in rows)
    hi = max(r["server_time"] for r in rows)
    where = " AND ".join(f"{k}=?" for k in scope)
    have = {}
    for r in c.execute(f"SELECT server_time, text, amount, balance, COUNT(*) n FROM {table} "
                       f"WHERE {where} AND server_time BETWEEN ? AND ? "
                       f"GROUP BY server_time, text, amount, balance",
                       (*scope.values(), lo, hi)):
        have[(r["server_time"], r["text"], r["amount"], r["balance"])] = r["n"]
    seen = {}
    new = []
    # Oldest first so ids run in time order (same-second rows keep page order).
    for r in reversed(rows):
        key = (r["server_time"], r["text"], r["amount"], r["balance"])
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > have.get(key, 0):
            new.append(r)
    now = _now()
    cols = list(scope) + ["server_time", "text", "kind", "counterparty", "amount", "balance", "first_seen"]
    sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    c.executemany(sql, [(*scope.values(), r["server_time"], r["text"], r["kind"], r["counterparty"],
                         r["amount"], r["balance"], now) for r in new])
    return new


def store_statement(character: str, parsed: dict) -> "tuple[list, bool] | None":
    """Save a parsed statement. Returns (new rows, had rows before) or None."""
    if not character or not parsed:
        return None

    def run(c):
        had = c.execute("SELECT 1 FROM bank_tx WHERE character=? LIMIT 1", (character,)).fetchone() is not None
        new = _insert_missing(c, "bank_tx", {"character": character, "account": parsed.get("account", ""),
                                             "bank": parsed.get("bank", "")}, parsed["rows"])
        _set_meta(c, character, "last_sync", _now())
        if parsed.get("closing") is not None:
            _set_meta(c, character, "closing_balance", parsed["closing"])
        if parsed.get("account"):
            _set_meta(c, character, "account", parsed["account"])
        if parsed.get("bank"):
            _set_meta(c, character, "bank", parsed["bank"])
        return new, had
    out = _write(run)
    if out and out[0]:
        _bump()
    return out


def capture_statement(state, html: str, url: str = "") -> int:
    """Hook for every bank.asp page the bot loads. Saves new statement rows and
    raises the Account hacked notification. Returns how many rows were new."""
    try:
        if url and "bank.asp" not in url.lower():
            return 0
        if url and re.search(r"[?&]option=", url, re.I):
            return 0
        parsed = parse_statement(html)
        if not parsed:
            return 0
        character = (getattr(state, "own_name", "") or parsed.get("name") or "").strip()
        out = store_statement(character, parsed)
        if not out:
            return 0
        new, had = out
        if new and had:
            _notify_hacks(state, new)
        return len(new)
    except Exception:
        return 0


def _notify_hacks(state, new_rows: list):
    """One notification per new Account Hacked row (only after the first sync,
    so a fresh install doesn't replay four days of hacks)."""
    try:
        import config as cfg
        if not cfg.load().get("notifications", {}).get("bank_hacked", False):
            return
        for r in new_rows:
            if r["kind"] != "hacked":
                continue
            msg = f"Bank account hacked: lost ${abs(r['amount']):,} at {r['server_time'][11:]} (balance ${r['balance'] or 0:,})"
            state.push_notification("bank_hacked", msg)
            state.add_log(msg)
    except Exception:
        pass


def capture_bankwork(state, html: str, url: str = "") -> bool:
    """Hook for bankwork.asp pages: loans page and accounts page make one
    snapshot (loans first, accounts complete it); details pages store a
    client's rows. Returns True when something was stored."""
    try:
        character = (getattr(state, "own_name", "") or "").strip()
        if not character:
            return False
        low = (url or "").lower()
        if "display=details" in low:
            parsed = parse_client_details(html)
            if not parsed:
                return False

            def run(c):
                return _insert_missing(c, "bank_client_tx", {"character": character, "holder": parsed["holder"]},
                                       parsed["rows"])
            new = _write(run)
            if new is not None:
                _bump()
            return new is not None
        if "display=accounts" in low:
            accounts = parse_accounts(html)
            if accounts is None:
                return False
            return _store_accounts(character, accounts)
        if "display=loans" in low or low.rstrip("/").endswith("bankwork.asp"):
            loans = parse_loans(html)
            if not loans:
                return False
            return _store_loans(character, loans)
    except Exception:
        return False
    return False


def _store_loans(character: str, loans: dict) -> bool:
    def run(c):
        c.execute("INSERT INTO bank_snapshots(character, bank, server_time, bank_total, loans_total, pending) "
                  "VALUES(?,?,?,?,?,?)",
                  (character, loans["bank"], _now(), loans["bank_total"], loans["loans_total"], loans["pending"]))
        return True
    ok = _write(run)
    if ok:
        _bump()
    return bool(ok)


def _store_accounts(character: str, accounts: list) -> bool:
    """Attach the accounts to the latest snapshot if it was taken in the last
    10 minutes and has none yet; otherwise start a new snapshot."""
    def run(c):
        snap = c.execute("SELECT id, server_time, accounts FROM bank_snapshots WHERE character=? "
                         "ORDER BY id DESC LIMIT 1", (character,)).fetchone()
        recent = False
        if snap and snap["accounts"] is None:
            try:
                age = datetime.utcnow() - datetime.strptime(snap["server_time"], "%Y-%m-%d %H:%M:%S")
                recent = age < timedelta(minutes=10)
            except ValueError:
                pass
        if recent:
            sid = snap["id"]
        else:
            sid = c.execute("INSERT INTO bank_snapshots(character, server_time) VALUES(?,?)",
                            (character, _now())).lastrowid
        total = sum(a["balance"] or 0 for a in accounts)
        c.execute("UPDATE bank_snapshots SET accounts=?, accounts_total=? WHERE id=?", (len(accounts), total, sid))
        c.executemany("INSERT INTO bank_accounts(snapshot_id, holder, balance, loan, due, details_id) "
                      "VALUES(?,?,?,?,?,?)",
                      [(sid, a["holder"], a["balance"], a["loan"], a["due"], a["details_id"]) for a in accounts])
        _set_meta(c, character, "last_bankwork", _now())
        return True
    ok = _write(run)
    if ok:
        _bump()
    return bool(ok)


def mark_bankwork_unavailable(character: str):
    """The character can't open bankwork.asp (not bank staff, or not in the
    bank's city): remember when, so the task backs off."""
    _write(lambda c: _set_meta(c, character, "bankwork_unavailable", _now()))


# ── requests from the UI ─────────────────────────────────────────────────────

def request_sync():
    _sync_requested.set()


def sync_requested() -> bool:
    return _sync_requested.is_set()


def clear_sync_request():
    _sync_requested.clear()


def request_bankwork():
    _work_requested.set()


def bankwork_requested() -> bool:
    return _work_requested.is_set()


def clear_bankwork_request():
    _work_requested.clear()


def request_details(details_id: str):
    did = re.sub(r"\D", "", str(details_id or ""))
    if not did:
        return
    with _details_lock:
        if did not in _details_requested:
            _details_requested.append(did)


def next_details_request() -> "str | None":
    with _details_lock:
        return _details_requested.pop(0) if _details_requested else None


def pending_details() -> list:
    with _details_lock:
        return list(_details_requested)


def hours_since(ts: "str | None") -> "float | None":
    if not ts:
        return None
    try:
        return (datetime.utcnow() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    except ValueError:
        return None


def is_bank_staff(state) -> bool:
    occ = (getattr(state, "occupation", "") or "").strip().lower()
    try:
        from state import norm_rank
        rank = norm_rank(getattr(state, "rank", "") or "")
    except Exception:
        rank = (getattr(state, "rank", "") or "").strip().lower()
    return occ in BANK_STAFF or rank in BANK_STAFF


# ── queries for the UI ───────────────────────────────────────────────────────

def characters() -> list:
    def run(c):
        rows = c.execute("SELECT character, COUNT(*) n, MIN(server_time) oldest, MAX(server_time) newest "
                         "FROM bank_tx GROUP BY character ORDER BY MAX(server_time) DESC").fetchall()
        names = [dict(r) for r in rows]
        have = {r["character"] for r in names}
        for r in c.execute("SELECT DISTINCT character FROM bank_snapshots"):
            if r["character"] not in have:
                names.append({"character": r["character"], "n": 0, "oldest": None, "newest": None})
        return names
    return _read(run, [])


_RANGES = {"24h": 1, "7d": 7, "30d": 30}


def _range_where(f: dict) -> "tuple[str, list]":
    """WHERE for character + range ('24h' | '7d' | '30d' | 'all' | custom since/until,
    in game time, measured back from the newest stored row)."""
    parts, params = ["character = ?"], [f.get("character", "")]
    rng = f.get("range") or "7d"
    if rng in _RANGES:
        parts.append("server_time >= (SELECT datetime(MAX(server_time), ?) FROM bank_tx WHERE character = ?)")
        params += [f"-{_RANGES[rng]} days", f.get("character", "")]
    if f.get("since"):
        parts.append("server_time >= ?")
        params.append(f["since"].replace("T", " "))
    if f.get("until"):
        parts.append("server_time <= ?")
        params.append(f["until"].replace("T", " ") + (":59" if len(f["until"]) == 16 else ""))
    return " AND ".join(parts), params


def summary(f: dict) -> dict:
    """Tiles, per-kind breakdown, people and the balance series for a range."""
    character = f.get("character", "")
    where, params = _range_where(f)

    def run(c):
        out = {"character": character}
        t = c.execute(f"SELECT COUNT(*) n, "
                      f"COALESCE(SUM(CASE WHEN amount>0 THEN amount END),0) money_in, "
                      f"COALESCE(SUM(CASE WHEN amount<0 THEN -amount END),0) money_out, "
                      f"MIN(server_time) first, MAX(server_time) last "
                      f"FROM bank_tx WHERE {where}", params).fetchone()
        out.update(dict(t))
        out["net"] = out["money_in"] - out["money_out"]
        kinds = []
        for r in c.execute(f"SELECT kind, COUNT(*) n, COALESCE(SUM(amount),0) total, "
                           f"COALESCE(SUM(CASE WHEN amount>0 THEN amount END),0) inn, "
                           f"COALESCE(SUM(CASE WHEN amount<0 THEN -amount END),0) outt "
                           f"FROM bank_tx WHERE {where} GROUP BY kind ORDER BY n DESC", params):
            d = dict(r)
            d["label"] = KIND_LABELS.get(d["kind"], d["kind"])
            kinds.append(d)
        out["kinds"] = kinds
        by = {k["kind"]: k for k in kinds}
        out["fees"] = by.get("transfer_fee", {}).get("outt", 0)
        out["hacked"] = by.get("hacked", {}).get("outt", 0)
        out["hacked_n"] = by.get("hacked", {}).get("n", 0)
        out["invest_profit"] = by.get("invest_matured", {}).get("inn", 0) - by.get("invest_start", {}).get("outt", 0)
        people = {}
        for r in c.execute(f"SELECT counterparty, kind, COUNT(*) n, COALESCE(SUM(amount),0) total "
                           f"FROM bank_tx WHERE {where} AND counterparty != '' "
                           f"AND kind IN ('transfer_in','transfer_out') GROUP BY counterparty, kind", params):
            p = people.setdefault(r["counterparty"], {"name": r["counterparty"], "received": 0, "sent": 0,
                                                      "n_in": 0, "n_out": 0})
            if r["kind"] == "transfer_in":
                p["received"] += r["total"]
                p["n_in"] += r["n"]
            else:
                p["sent"] += -r["total"]
                p["n_out"] += r["n"]
        out["people"] = sorted(people.values(), key=lambda p: -(p["received"] + p["sent"]))
        # Balance after the last transaction of each bucket (hour, or day for long ranges).
        span_days = 0
        if out["first"] and out["last"]:
            span_days = (datetime.strptime(out["last"], "%Y-%m-%d %H:%M:%S")
                         - datetime.strptime(out["first"], "%Y-%m-%d %H:%M:%S")).days
        bucket = 13 if span_days <= 10 else 10  # 'YYYY-MM-DD HH' or 'YYYY-MM-DD'
        series = []
        for r in c.execute(f"SELECT substr(server_time,1,{bucket}) b, server_time, balance FROM bank_tx "
                           f"WHERE {where} AND balance IS NOT NULL AND id IN ("
                           f"  SELECT MAX(id) FROM bank_tx WHERE {where} GROUP BY substr(server_time,1,{bucket})"
                           f") ORDER BY server_time", params + params):
            series.append([r["server_time"], r["balance"]])
        out["series"] = series
        latest = c.execute("SELECT balance, server_time FROM bank_tx WHERE character=? "
                           "ORDER BY server_time DESC, id DESC LIMIT 1", (character,)).fetchone()
        out["balance"] = latest["balance"] if latest else None
        oldest = c.execute("SELECT MIN(server_time) o, COUNT(*) n FROM bank_tx WHERE character=?",
                           (character,)).fetchone()
        out["oldest_saved"] = oldest["o"]
        out["rows_saved"] = oldest["n"]
        return out
    data = _read(run, {}) or {}
    data["last_sync"] = get_meta(character, "last_sync")
    data["bank"] = get_meta(character, "bank", "")
    data["account"] = get_meta(character, "account", "")
    data["window_days"] = STATEMENT_WINDOW_DAYS
    data["sync_pending"] = sync_requested()
    return data


TABLE_COLUMNS = ["id", "server_time", "kind", "text", "counterparty", "amount", "balance", "bank", "account"]
TABLE_FILTERABLE = ["kind", "counterparty", "bank"]


def table(f: dict, args) -> dict:
    import table_query
    where, params = _range_where(f)

    def run(c):
        out, err = table_query.paged_query(
            c, "bank_tx", args, TABLE_COLUMNS, filterable=TABLE_FILTERABLE,
            search_cols=("text", "counterparty"), default_sort=[("server_time", "DESC"), ("id", "DESC")],
            tiebreak="id", numeric_cols=("amount", "balance"), per_page_max=1000, base_where=where, base_params=params)
        if err:
            return err
        if "rows" in out:
            out["rows"] = [dict(r) for r in out["rows"]]
        return out
    return _read(run, {"rows": [], "total": 0})


def export_rows(f: dict) -> list:
    where, params = _range_where(f)

    def run(c):
        return [dict(r) for r in c.execute(
            f"SELECT server_time, kind, text, counterparty, amount, balance, bank, account FROM bank_tx "
            f"WHERE {where} ORDER BY server_time DESC, id DESC", params)]
    return _read(run, [])


def bankwork(character: str) -> dict:
    """Latest snapshot with each account's change since the one before, plus
    the bank total series."""
    def run(c):
        snaps = [dict(r) for r in c.execute(
            "SELECT * FROM bank_snapshots WHERE character=? ORDER BY id", (character,))]
        if not snaps:
            return {"snapshots": 0}
        latest = snaps[-1]
        with_acc = [s for s in snaps if s["accounts"] is not None]
        cur = with_acc[-1] if with_acc else None
        prev = with_acc[-2] if len(with_acc) > 1 else None
        accounts = []
        if cur:
            prev_bal = {}
            if prev:
                prev_bal = {r["holder"]: r["balance"] for r in c.execute(
                    "SELECT holder, balance FROM bank_accounts WHERE snapshot_id=?", (prev["id"],))}
            for r in c.execute("SELECT * FROM bank_accounts WHERE snapshot_id=? ORDER BY balance DESC", (cur["id"],)):
                d = dict(r)
                pb = prev_bal.get(d["holder"])
                d["change"] = (d["balance"] - pb) if (pb is not None and d["balance"] is not None) else None
                d["new"] = bool(prev) and d["holder"] not in prev_bal
                n = c.execute("SELECT COUNT(*) n, MAX(server_time) last FROM bank_client_tx "
                              "WHERE character=? AND holder=?", (character, d["holder"])).fetchone()
                d["tx_saved"] = n["n"]
                d["tx_last"] = n["last"]
                accounts.append(d)
            if prev:
                cur_names = {a["holder"] for a in accounts}
                for h, b in prev_bal.items():
                    if h not in cur_names:
                        accounts.append({"holder": h, "balance": None, "change": -(b or 0), "closed": True,
                                         "loan": "", "due": "", "details_id": "", "tx_saved": 0})
        totals = [s for s in snaps if s["bank_total"] is not None]
        return {
            "snapshots": len(snaps),
            "latest": latest,
            "accounts_at": cur["server_time"] if cur else None,
            "previous_at": prev["server_time"] if prev else None,
            "accounts": accounts,
            "series": [[s["server_time"], s["bank_total"], s["loans_total"]] for s in totals],
            "last_total": totals[-1] if totals else None,
        }
    data = _read(run, {"snapshots": 0}) or {"snapshots": 0}
    data["unavailable_at"] = get_meta(character, "bankwork_unavailable")
    data["pending"] = bankwork_requested()
    data["details_pending"] = pending_details()
    return data


def client_tx(character: str, holder: str) -> list:
    def run(c):
        return [dict(r) for r in c.execute(
            "SELECT server_time, kind, text, counterparty, amount, balance FROM bank_client_tx "
            "WHERE character=? AND holder=? ORDER BY server_time DESC, id DESC LIMIT 500", (character, holder))]
    return _read(run, [])

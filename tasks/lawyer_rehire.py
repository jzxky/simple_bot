"""
Auto-hire a new personal lawyer when the "Lawyer Quit" journal arrives:

    Lawyer Quit
    Your personal lawyer, 4StarBento, has quit their job. Might be time to
    find someone new!

Candidates are living players whose occupation is Lawyer (player database).
Friendly lawyers (War Mode Friendlies or a Friendly-type group) come first,
online-in-this-city before online-elsewhere before offline. After them come
other lawyers who are online in the bot's current city (never Opps). The bot
tries them in that order on options.asp until the game keeps one.
"""

import queue
import re

from tasks.base import Task, Action
from state import GameState

LAWYER_QUIT_TITLE = "Lawyer Quit"
_QUIT_RE = re.compile(r"personal lawyer,\s*(.+?),\s*has quit", re.IGNORECASE)
MAX_ATTEMPTS = 5

_queue: "queue.Queue | None" = None


def set_queue(q: "queue.Queue"):
    global _queue
    _queue = q


def quitter_name(text: str) -> str:
    m = _QUIT_RE.search(text or "")
    return m.group(1).strip() if m else ""


def handle_quit_journal(entry: dict, state: GameState):
    """Called from the journal dispatcher for a "Lawyer Quit" entry."""
    import config as cfg
    name = quitter_name(entry.get("text", ""))
    if not cfg.load().get("misc", {}).get("auto_hire_lawyer", True):
        state.add_log(f"Lawyer Quit: {name or 'your lawyer'} quit. Auto-hire is off.")
        _notify(state, f"Your personal lawyer {name or ''} quit. Auto-hire is off, so pick a new one in Game Settings.".replace("  ", " "))
        return
    if _queue is not None:
        _queue.put(name)
    state.add_log(f"Lawyer Quit: {name or 'your lawyer'} quit. Looking for a new lawyer.")


def _notify(state: GameState, message: str):
    import config as cfg
    if cfg.load().get("notifications", {}).get("lawyer_quit", True):
        state.push_notification("lawyer_quit", message)


def pick_candidates(lawyers: list, relation, local: set, online: set,
                    jailed: set, exclude: set) -> list:
    """Order lawyer names to try. `relation(name)` -> 'friendly' / 'opps' / None.
    Name sets are matched case-insensitively."""
    local_l = {n.lower() for n in local}
    online_l = {n.lower() for n in online}
    jailed_l = {n.lower() for n in jailed}
    exclude_l = {n.lower() for n in exclude if n}

    def presence(name):
        low = name.lower()
        if low in jailed_l:
            return 2
        if low in local_l:
            return 0
        if low in online_l:
            return 1
        return 2

    friendly, others = [], []
    seen = set()
    for name in lawyers:
        low = (name or "").lower()
        if not low or low in exclude_l or low in seen:
            continue
        seen.add(low)
        rel = relation(name)
        if rel == "friendly":
            friendly.append(name)
        elif rel != "opps" and low in local_l and low not in jailed_l:
            others.append(name)
    friendly.sort(key=lambda n: (presence(n), n.lower()))
    others.sort(key=str.lower)
    return friendly + others


def _candidates(state: GameState, quitter: str) -> list:
    import player_db
    import case_targets
    lawyers = player_db.get_active_players_by_occupation("Lawyer")
    return pick_candidates(
        lawyers, case_targets.relation,
        local=set(state.local_players or ()),
        online=set(state.online_players or ()),
        jailed=set(state.jail_players or ()),
        exclude={quitter, state.own_name or ""},
    )


def _try_hire(executor, state: GameState, name: str) -> "tuple[bool, str]":
    result_q = queue.Queue()
    executor.execute(Action("save_game_options", values={"lawyer": name},
                            result_queue=result_q), state)
    try:
        result = result_q.get_nowait()
    except queue.Empty:
        return False, "no reply"
    if isinstance(result, Exception):
        return False, str(result)
    stored = ((result.get("options") or {}).get("lawyer") or "").strip()
    if result.get("success") is False:
        return False, result.get("message") or "the game refused"
    if stored and stored.lower() != name.lower():
        return False, f"the game kept {stored!r}"
    return True, result.get("message") or ""


class LawyerRehireTask(Task):
    priority = 30
    label = "Hire Lawyer"

    def __init__(self, rehire_queue: queue.Queue):
        self._queue = rehire_queue

    def can_run(self, state: GameState) -> bool:
        return state.logged_in and not self._queue.empty()

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if self._queue.empty():
            reasons.append("Queue empty")
        return reasons

    def run(self, state: GameState, executor):
        quitter = ""
        try:
            while not self._queue.empty():   # several journals -> one hire
                quitter = self._queue.get_nowait() or quitter
        except queue.Empty:
            pass
        candidates = _candidates(state, quitter)
        if not candidates:
            state.add_log("Lawyer Quit: no Friendly lawyer and no lawyer online in this city to hire.")
            _notify(state, f"Your personal lawyer {quitter} quit and no Friendly lawyer or lawyer online "
                           "in this city was found. Pick one in Game Settings.".replace("  ", " "))
            return
        tried = []
        for name in candidates[:MAX_ATTEMPTS]:
            ok, why = _try_hire(executor, state, name)
            if ok:
                state.add_log(f"Lawyer Quit: hired {name} as personal lawyer.")
                _notify(state, f"Your personal lawyer {quitter} quit. Hired {name} instead.".replace("  ", " "))
                return
            tried.append(f"{name} ({why})")
            state.add_log(f"Lawyer Quit: couldn't hire {name}: {why}")
        _notify(state, f"Your personal lawyer {quitter} quit and no new lawyer could be hired "
                       f"(tried {', '.join(tried)}). Pick one in Game Settings.".replace("  ", " "))

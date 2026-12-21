"""
Bank history tasks — keep the bank statement (and, for bank staff, the bank's
accounts) saved in bank.db. See bank_history.py.

BankHistoryTask   loads bank.asp when nothing else has for `history_sync_hours`
                  (deposit/invest/withdraw already save the statement when they
                  load bank.asp), or when Sync now is pressed.
BankWorkTask      bank staff only: snapshots bankwork.asp's Review Loans and
                  Review Accounts every `bankwork_hours` in the home city, and
                  serves DETAILS requests from the UI.
"""

import config as cfg
import bank_history
from tasks.base import Task, Action
from state import GameState


def _bank_cfg() -> dict:
    return cfg.load().get("banking", {})


def _hours(key: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(_bank_cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


class BankHistoryTask(Task):
    priority = 35
    label = "Bank History"

    def _due(self, state: GameState) -> "float | None":
        """Hours until the next sync (<= 0 = due); None if unknown character."""
        if not state.own_name:
            return None
        since = bank_history.hours_since(bank_history.get_meta(state.own_name, "last_sync"))
        if since is None:
            return 0.0
        return _hours("history_sync_hours", 12, 1) - since

    def can_run(self, state: GameState) -> bool:
        if not state.logged_in or state.in_jail or state.in_hospital:
            return False
        if bank_history.sync_requested():
            return True
        if not _bank_cfg().get("history_enabled", True):
            return False
        due = self._due(state)
        return due is not None and due <= 0

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        if state.in_hospital:
            reasons.append("In hospital")
        if not _bank_cfg().get("history_enabled", True) and not bank_history.sync_requested():
            reasons.append("Not enabled")
        else:
            due = self._due(state)
            if due is None:
                reasons.append("Character unknown")
            elif due > 0 and not bank_history.sync_requested():
                reasons.append(f"Interval ({int(due * 60)}m)")
        return reasons

    def run(self, state: GameState, executor):
        executor.execute(Action("bank_history_sync"), state)


class BankWorkTask(Task):
    priority = 34
    label = "Bank Work Snapshot"

    def _due(self, state: GameState) -> float:
        name = state.own_name
        unavailable = bank_history.hours_since(bank_history.get_meta(name, "bankwork_unavailable"))
        last = bank_history.hours_since(bank_history.get_meta(name, "last_bankwork"))
        due = 0.0 if last is None else _hours("bankwork_hours", 6, 1) - last
        if unavailable is not None and (last is None or unavailable < last):
            due = max(due, 24 - unavailable)
        return due

    def _eligible(self, state: GameState) -> bool:
        return (state.logged_in and not state.in_jail and not state.in_hospital
                and bool(state.own_name) and bank_history.is_bank_staff(state) and state.in_home_city())

    def can_run(self, state: GameState) -> bool:
        if not self._eligible(state):
            return False
        if bank_history.pending_details() or bank_history.bankwork_requested():
            return True
        return _bank_cfg().get("bankwork_enabled", True) and self._due(state) <= 0

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        if state.in_hospital:
            reasons.append("In hospital")
        if not bank_history.is_bank_staff(state):
            reasons.append("Not bank staff")
        if not state.in_home_city():
            reasons.append("Not in home city")
        if not _bank_cfg().get("bankwork_enabled", True):
            reasons.append("Not enabled")
        elif state.own_name:
            due = self._due(state)
            if due > 0:
                reasons.append(f"Interval ({int(due * 60)}m)")
        return reasons

    def run(self, state: GameState, executor):
        did = bank_history.next_details_request()
        if did:
            executor.execute(Action("bank_client_details", details_id=did), state)
            return
        executor.execute(Action("bankwork_snapshot"), state)

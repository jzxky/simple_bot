"""
Collects profit from the businesses the character runs.

Only the top job of a career runs businesses: Fire Chief, Bank Manager,
Funeral Director, Hospital Director, Chief Engineer or Commissioner-General.
Runs every 30 minutes while in the home city and out of jail/hospital.
"""

import time

from tasks.base import Task, Action
from state import GameState, norm_rank

INTERVAL_SECONDS = 30 * 60

BUSINESS_JOBS = {
    "fire chief", "bank manager", "funeral director", "hospital director",
    "chief engineer", "commissioner-general",
}


def runs_businesses(state: GameState) -> bool:
    """Occupation (or rank, which the occupation field sometimes shows instead)
    is one of the jobs that run businesses."""
    return ((state.occupation or "").strip().lower() in BUSINESS_JOBS
            or norm_rank(state.rank) in BUSINESS_JOBS)


class BusinessCollectTask(Task):
    priority = 40
    label = "Business Collection"

    def __init__(self):
        self._last: float = 0.0

    def _remaining(self) -> float:
        if not self._last:
            return 0.0
        return INTERVAL_SECONDS - (time.monotonic() - self._last)

    def can_run(self, state: GameState) -> bool:
        return (state.logged_in and not state.in_jail and not state.in_hospital
                and runs_businesses(state) and state.in_home_city()
                and self._remaining() <= 0)

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        if state.in_hospital:
            reasons.append("In hospital")
        if not runs_businesses(state):
            reasons.append("Job doesn't run businesses")
        if not state.in_home_city():
            reasons.append("Not in home city")
        remaining = self._remaining()
        if remaining > 0:
            reasons.append(f"Interval ({int(remaining // 60)}m)")
        return reasons

    def run(self, state: GameState, executor):
        self._last = time.monotonic()
        executor.execute(Action("collect_business_profit"), state)

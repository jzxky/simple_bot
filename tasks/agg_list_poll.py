"""
Reads which aggravated crimes the character can do from agcrime.asp's crime
list, so the UI's agg crime pickers only offer those and the Agg Crimes task
falls back to pickpocket for one that isn't offered.

The list is read on every agcrime.asp load (state._record_agg_list); this task
just makes sure it's fresh: once on login and every 30 minutes, separately for
the home city and away (the list can differ). Runs whether or not aggs are on.
"""

import time

from tasks.base import Task, Action
from state import GameState

INTERVAL_SECONDS = 30 * 60


class AggListPollTask(Task):
    priority = 30
    label = "Agg Crime List"

    def _last_read(self, state: GameState) -> float:
        return state.aggs_home_at if state.in_home_city() else state.aggs_away_at

    def _remaining(self, state: GameState) -> float:
        last = self._last_read(state)
        if not last:
            return 0.0
        return INTERVAL_SECONDS - (time.time() - last)

    def can_run(self, state: GameState) -> bool:
        return (state.logged_in and not state.in_jail and not state.in_hospital
                and bool(state.current_city) and self._remaining(state) <= 0
                and time.monotonic() >= getattr(state, "_agg_poll_retry_at", 0.0))

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        if state.in_hospital:
            reasons.append("In hospital")
        if not state.current_city:
            reasons.append("City not known yet")
        remaining = self._remaining(state)
        if remaining > 0:
            reasons.append(f"Interval ({int(remaining // 60)}m)")
        return reasons

    def run(self, state: GameState, executor):
        # If the page doesn't show the list (redirect, error), don't hammer it.
        state._agg_poll_retry_at = time.monotonic() + 5 * 60
        executor.execute(Action("poll_agg_list"), state)

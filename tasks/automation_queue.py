"""
Runs the home city action (community service / dog training / drug
manufacturing at the drug house) through the
game's Automations page queue instead of doing each action by hand.

The game never says when the queue has run dry, so this task polls: a cheap
JSON status check spaced to when the queue should be getting low, and a page
load to top it up, cancel entries for another action, or pause/resume it.

With no action type it is the clean-up task: it removes the entries the bot
queued earlier (after the action was changed in the bot UI), then stops.
"""

import time

import automations as am
from tasks.base import Task, Action
from state import GameState
from action_cooldowns import ACTION_COOLDOWNS, should_skip_action_for_armed_robbery

_LABELS = {"community_service": "Community Service (queue)", "dog_trains": "Dog Trains (queue)",
           "drug_manufacturing": "Drug Manufacturing (queue)"}


class AutomationQueueTask(Task):
    priority = 60

    def __init__(self, action_type: str = "", batch: int = am.DEFAULT_BATCH):
        self.action_type = action_type or ""
        self.identifier = am.identifier_for(self.action_type)
        self.batch = batch
        self.label = _LABELS.get(self.action_type, "Automations Queue Clean-up")
        self._next = 0.0
        # Shared with the executor handler: next_poll, verified, last_blocker, ...
        self._result: dict = {}

    def _hold(self, state: GameState) -> bool:
        """Keep the action timer free (held for a crime, or an armed robbery is due)."""
        if state.hold_action_timer:
            return True
        return should_skip_action_for_armed_robbery(state, ACTION_COOLDOWNS["community_service"])

    def _wait(self) -> float:
        return self._next - time.monotonic()

    def _hold_changed(self, state: GameState) -> bool:
        """The action timer hold (Auto Jail Time, a manual hold, an armed robbery
        coming up) started or ended since the last run: act now rather than at
        the next scheduled check, so the queue is paused before it takes the
        timer again and resumed as soon as the hold is released."""
        return bool(self.identifier) and self._hold(state) != self._result.get("held", False)

    def can_run(self, state: GameState) -> bool:
        if self._result.get("done"):
            return False
        if not state.logged_in or state.in_jail:
            return False
        return self._wait() <= 0 or self._hold_changed(state)

    def blocked_reasons(self, state):
        reasons = []
        if self._result.get("done"):
            reasons.append("Done")
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        wait = self._wait()
        if wait > 0:
            reasons.append(f"Next check in {int(wait // 60)}m {int(wait % 60)}s")
        if self.identifier and self._hold(state):
            reasons.append("Action timer held — queue paused")
        if self._result.get("unavailable"):
            reasons.append("Not offered on the Automations page")
        return reasons

    def run(self, state: GameState, executor):
        self._result["next_poll"] = 120  # used if the handler fails part way
        hold = bool(self.identifier) and self._hold(state)
        executor.execute(Action("automation_queue", identifier=self.identifier,
                                label=self.label, batch=self.batch, hold=hold,
                                force_page=hold != self._result.get("held", False),
                                result=self._result), state)
        self._next = time.monotonic() + float(self._result.get("next_poll") or 120)

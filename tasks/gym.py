"""
Gym task — visits the gym every 12 hours to perform the configured activity.
Optionally auto-travels to Chicago first if not already there.
"""

import json
import time
from pathlib import Path
from tasks.base import Task, Action
from state import GameState

_GYM_COOLDOWN_HOURS = 12
_GYM_DATA_FILE = "gym_data.json"


def _data_path() -> Path:
    from paths import data_dir
    return Path(data_dir()) / _GYM_DATA_FILE


def load_last_gym_use() -> float:
    """Return the Unix timestamp of the last gym use, or 0 if never."""
    p = _data_path()
    if p.exists():
        try:
            return float(json.loads(p.read_text(encoding="utf-8")).get("last_gym_use", 0))
        except Exception:
            pass
    return 0.0


def save_last_gym_use(ts: float):
    p = _data_path()
    p.write_text(json.dumps({"last_gym_use": ts}), encoding="utf-8")


class GymTask(Task):
    priority = 55
    label = "Gym"
    changes_city = True  # auto-travel path (config-gated); paused with the rest of the task while a crime tab is active

    def can_run(self, state: GameState) -> bool:
        if not state.logged_in or state.in_jail:
            return False
        import config as cfg
        gym_cfg = cfg.load().get("gym", {})
        if not gym_cfg.get("enabled", False):
            return False
        if state.current_city.lower() != "chicago":
            # When smart travel is on, the director handles positioning — the gym
            # task only runs the activity once already in Chicago.
            if cfg.load().get("smart_travel", {}).get("enabled", False):
                return False
            if not gym_cfg.get("auto_travel", False):
                return False
            import executor
            # Travel halted: the run would return without doing anything, and
            # since the scheduler runs only the first ready task each tick, it
            # would starve every lower-priority task (laundering, etc.).
            if executor.travel_halted():
                return False
            if executor.travel_warrant_cooldown_active() or executor.drug_stock_travel_block_active():
                return False
            if executor.gym_travel_cooldown_active():
                return False
        elapsed_hours = (time.time() - load_last_gym_use()) / 3600
        return elapsed_hours >= _GYM_COOLDOWN_HOURS

    def blocked_reasons(self, state):
        reasons = []
        if not state.logged_in:
            reasons.append("Not logged in")
        if state.in_jail:
            reasons.append("In jail")
        import config as cfg
        gym_cfg = cfg.load().get("gym", {})
        if not gym_cfg.get("enabled", False):
            reasons.append("Not enabled")
        elif state.current_city.lower() != "chicago":
            if cfg.load().get("smart_travel", {}).get("enabled", False):
                reasons.append("Not in Chicago (smart travel)")
            elif not gym_cfg.get("auto_travel", False):
                reasons.append("Not in Chicago")
            elif __import__("executor").travel_halted():
                reasons.append("Not in Chicago (travel halted)")
            else:
                import executor
                if executor.travel_warrant_cooldown_active():
                    reasons.append("Warrant travel cooldown")
                if executor.gym_travel_cooldown_active():
                    reasons.append("Gym travel cooldown")
                if executor.drug_stock_travel_block_active():
                    reasons.append("Carrying drug house stock")
        elapsed_hours = (time.time() - load_last_gym_use()) / 3600
        if elapsed_hours < _GYM_COOLDOWN_HOURS:
            remaining = (_GYM_COOLDOWN_HOURS - elapsed_hours) * 60
            reasons.append(f"Cooldown ({int(remaining)}m)")
        return reasons

    def run(self, state: GameState, executor):
        executor.execute(Action("do_gym"), state)

"""
Bot entry point. Builds the scheduler from config and runs the loop.
"""

import threading
import time
import queue
import os
import re
from datetime import datetime
import config as cfg
import paths
import urls
import browser
import side_browser
import drug_window
import crash_report
from state import GameState
from scheduler import Scheduler
from executor import ActionExecutor
from tasks.base import Action
from tasks.login import LoginTask
from tasks.earns import EarnsTask
from tasks.earn_planner_task import EarnPlannerTask
from tasks.manual_earns import ManualEarnsTask
from tasks.agg_crimes import AggCrimeTask
from tasks.community_service import CommunityServiceTask
from tasks.dog_trains import DogTrainsTask
from tasks.automation_queue import AutomationQueueTask
import automations
from tasks.training_centre import TrainingCentreTask
from tasks.career_training import CareerTrainingTask
from tasks.university import UniversityTask
from tasks.fire_duties import FireDutiesTask
from tasks.business_collect import BusinessCollectTask
from tasks.agg_list_poll import AggListPollTask
from tasks.drug_manufacturing import DrugManufacturingTask
from tasks.case_work import HospitalCaseWorkTask, EngineeringCaseWorkTask, FireCaseWorkTask, BankingCaseWorkTask, LawyerCaseWorkTask
from tasks.away_action import AwayActionTask
from tasks.laundering import LaunderMoneyTask
from tasks.refresh import RefreshTask
from tasks.consume import ConsumeTask
from tasks.check_top_job import CheckTopJobTask
from tasks.snipe_top_job import SnipeTopJobTask
from tasks.auto_promo import AutoPromoTask
from tasks.promo_page import PromoPageTask
from tasks.promo_forum_post import PromoForumPostTask
from tasks.jail_duties import JailDutiesTask
from tasks.jail_action import JailActionTask
from tasks.jail_consume import JailConsumeTask
from tasks.deposit import DepositTask
from tasks.withdraw import WithdrawTask
from tasks.maintain_cash import MaintainCashTask
from tasks.character_history import CharacterHistoryTask
from tasks.obituary_history import ObituaryHistoryTask
from tasks.jailbreak import PlanJailBreakTask, ExecuteJailBreakTask, CallOffJailBreakTask
from tasks.auto_jail_time import AutoJailTimeTask, AutoJailTimeExecuteTask, AutoJailConsumablesRestoreTask
from tasks import lawyer_rehire
from tasks.lawyer_rehire import LawyerRehireTask
from tasks.journal import JournalCheckTask, ArchiveJournalsTask, JournalActionTask, set_drug_trade_queue, set_illness_queue, set_repair_complete_queue, set_journal_action_queue
from tasks.communications import CommsCheckTask, CommsSendTask, CommsArchiveTask, set_comms_send_queue, set_comms_archive_queue
from tasks.middling import MiddlingTask, set_middling_queue
from tasks.drug_trade import DrugTradeTask
from tasks.blind_eye import BlindEyeTask
from tasks.illness import IllnessTask
from tasks.gym import GymTask
from tasks.casino import CasinoTask
from tasks.banking import BankingInvestTask
from tasks.smart_travel_task import SmartTravelTask


def _ex_travel_halted() -> bool:
    from executor import travel_halted
    return travel_halted()
from tasks.respect import RespectTask
from tasks.cs_punishment import CSPunishmentTask
from tasks.online_age import OnlineAgeTask
from tasks.bionics import BionicsTask
from tasks.weapon_store import WeaponStoreTask
from tasks.event_boss import EventBossTask
from tasks.event_consume import EventConsumeTask, ManualEventConsumeTask
from tasks.scrape_players import ScrapePlayersTask
from tasks.crossroad import CrossroadTask
from tasks.ws_monitor import WSMonitorTask
from tasks.business_scrape import BusinessScrapeTask
from tasks.online_check import OnlineCheckTask
from tasks.home_city_check import HomeCityCheckTask
from tasks.jail_check import JailCheckTask
from tasks.war_hub_checks import WarHubChecksTask
from tasks.black_market_check import BlackMarketCheckTask
from tasks.black_market_sell import BlackMarketSellTask
from tasks.skills_task import DiscoverSkillsTask, CombatMedicTask, BiometricVirusTask, AllSeeingEyeTask, NewsEditorTask
from tasks.drug_store import DrugStoreTask
from tasks.startup_task import StartupTask
from players import PlayerRefreshTask, SyncTask
from tasks.hub_update import HubUpdateTask

_thread: threading.Thread = None
_bionics_task = None
_weapon_store_task = None
_drug_store_task = None
_auto_jail_task = None
_snipe_task = None
_agg_task = None
_auto_jail_check_queue: queue.Queue = queue.Queue()
_scheduler_snapshot: list = []
_sched: "Scheduler | None" = None
_state: "GameState | None" = None
_stop_event = threading.Event()

# A single browser call this long means Chrome stopped answering (calls like
# page.content() have no timeout of their own). See browser.beat().
STUCK_BROWSER_SECONDS = 300


def _stuck_watchdog(state, stop: threading.Event):
    """Runs beside the bot thread. When the bot thread has been inside one
    browser call for STUCK_BROWSER_SECONDS, kill the main Chrome: the call then
    fails as "browser closed" and the bot's normal browser restart takes over."""
    seen = 0
    while not stop.wait(15) and state.bot_running:
        try:
            if browser.since_heartbeat() < STUCK_BROWSER_SECONDS or not browser.bot_thread_in_browser_call():
                seen = 0
                continue
            seen += 1
            if seen < 2:          # two looks in a row, 15 s apart
                continue
            task = getattr(state, "current_task", "") or "no task"
            mins = int(browser.since_heartbeat() // 60)
            state.add_log(f"Bot stuck for {mins} min waiting on Chrome ({task}) — closing Chrome so it restarts.")
            crash_report.capture("timeout", RuntimeError(f"Stuck in a browser call for {mins} min during {task}"),
                                 state, task, with_page=False)
            n, note = browser.kill_main_chrome()
            if not n:
                state.add_log(f"Couldn't find the bot's Chrome to close ({note}) — restart the bot if it stays stuck.")
            browser.beat_from_watchdog()
            seen = 0
        except Exception as e:
            print(f"[bot] watchdog error: {e}")
_pause_event = threading.Event()
_reload_event = threading.Event()
_cancel_snipe_event = threading.Event()
_cancel_agg_event = threading.Event()
_reload_requested_at: float = 0.0
_RELOAD_DEBOUNCE = 2.0  # seconds
# Consecutive failed loop iterations before the run is stopped (with backoff
# between them, ~15 min in all).
_MAX_LOOP_ERRORS = 20
# Chrome slowly leaks memory over long runs — relaunch it after this much
# uptime (misc.browser_restart_hours, default 24).
_DEFAULT_RESTART_HOURS = 24
_consume_queue: queue.Queue = queue.Queue()
_deposit_queue: queue.Queue = queue.Queue()
_withdraw_queue: queue.Queue = queue.Queue()
_char_history_queue: queue.Queue = queue.Queue()
_jailbreak_plan_queue: queue.Queue = queue.Queue()
_journal_action_queue: queue.Queue = queue.Queue()
_event_consume_queue: queue.Queue = queue.Queue()
_scrape_queue: queue.Queue = queue.Queue()
_jailbreak_execute_queue: queue.Queue = queue.Queue()
_jailbreak_calloff_queue: queue.Queue = queue.Queue()
_archive_journals_queue: queue.Queue = queue.Queue()
_comms_send_queue: queue.Queue = queue.Queue()
_comms_archive_queue: queue.Queue = queue.Queue()
set_comms_send_queue(_comms_send_queue)
set_comms_archive_queue(_comms_archive_queue)
_middling_queue: queue.Queue = queue.Queue()
set_middling_queue(_middling_queue)
_drug_trade_queue: queue.Queue = queue.Queue()
set_drug_trade_queue(_drug_trade_queue)
_illness_queue: queue.Queue = queue.Queue()
set_illness_queue(_illness_queue)
_repair_complete_queue: queue.Queue = queue.Queue()
set_repair_complete_queue(_repair_complete_queue)
_lawyer_rehire_queue: queue.Queue = queue.Queue()
lawyer_rehire.set_queue(_lawyer_rehire_queue)
set_journal_action_queue(_journal_action_queue)
_jail_inmates_request: queue.Queue = queue.Queue(maxsize=1)
_jail_inmates_result: queue.Queue = queue.Queue(maxsize=1)
_warrants_request: queue.Queue = queue.Queue(maxsize=1)
_warrants_result: queue.Queue = queue.Queue(maxsize=1)
_turn_in_warrant_queue: queue.Queue = queue.Queue()
_travel_queue: queue.Queue = queue.Queue()

# City > Airport tab: the last trip it started and, when "retry" is on and the
# airport was unavailable, when the next attempt runs.
AIRPORT_RETRY_SECS = 600
_airport_task_lock = threading.Lock()
_airport_task: dict = {}
_travel_dests_request: queue.Queue = queue.Queue(maxsize=1)
_travel_dests_result: queue.Queue = queue.Queue(maxsize=1)
_clear_earn_event = threading.Event()
_clear_jail_duty_queue_event = threading.Event()
_run_jail_duties_event = threading.Event()
_respect_refresh_queue: queue.Queue = queue.Queue()
_ws_monitor_queue: queue.Queue = queue.Queue()
_profile_request: queue.Queue = queue.Queue(maxsize=1)
_profile_result: queue.Queue = queue.Queue(maxsize=1)
_game_settings_request: queue.Queue = queue.Queue(maxsize=1)
_game_settings_result: queue.Queue = queue.Queue(maxsize=1)
_navigate_queue: queue.Queue = queue.Queue()
_skill_queue: queue.Queue = queue.Queue()
_bar_threads_request: queue.Queue = queue.Queue(maxsize=1)
_bar_threads_result: queue.Queue = queue.Queue(maxsize=1)
_bulk_launder_queue: queue.Queue = queue.Queue()
_interact_request: queue.Queue = queue.Queue(maxsize=1)
_interact_result: queue.Queue = queue.Queue(maxsize=1)
_profile_task_request: queue.Queue = queue.Queue(maxsize=1)
_profile_task_result: queue.Queue = queue.Queue(maxsize=1)
# Drugs-tab requests from the Flask thread: (kind, params, reply_q). Unbounded —
# each carries its own reply queue and runs in the drug window, not here.
_drug_task_request: queue.Queue = queue.Queue()
state = GameState()


# Private task attributes that hold run-time state (timers, backoffs, one-shot
# flags) rather than settings. They survive a config save; anything else is
# rebuilt from the new config. Name new run-time state to match.
_RUNTIME_ATTR_RE = re.compile(r"^_(last|next)|_(until|at|exhausted|fired|cooldown)$")
_RUNTIME_ATTRS = {"_done", "_discovered", "_warned_unknown", "_pending_profiles",
                  "_profile_requests", "_covered_sig"}


def _is_runtime_attr(name: str) -> bool:
    return name in _RUNTIME_ATTRS or bool(_RUNTIME_ATTR_RE.search(name))


def _transfer_state(old_sched: Scheduler, new_sched: Scheduler):
    """Copy run-time state (see _is_runtime_attr) from old tasks to the new
    tasks of the same type, and carry over error cooldowns, so saving settings
    doesn't make backed-off tasks fire again at once."""
    if old_sched is None:
        return
    old_by_type = {type(t): t for t in old_sched._tasks}
    for new_task in new_sched._tasks:
        old = old_by_type.get(type(new_task))
        if old is None or old is new_task:
            continue
        for attr, value in vars(old).items():
            if _is_runtime_attr(attr):
                setattr(new_task, attr, value)
    new_sched.inherit_errors(old_sched)


def _agg_settings(task) -> dict:
    """The settings an AggCrimeTask was built with (its public attributes)."""
    return {k: v for k, v in vars(task).items() if not k.startswith("_") and k != "scheduler"}


def _restart_browser(state: GameState, c: dict = None) -> bool:
    """Tear down and relaunch the browser after the driver or browser died.
    Returns True if the new browser came up. Repeated crashes back off (see
    browser.restart) instead of relaunching every tick."""
    if c is None:
        c = cfg.load()
    state.logged_in = False
    # The side browser (snipe / separate-tab crimes / drug window) is a separate
    # Chrome and keeps running; it fetches fresh cookies if the session changes.
    if _drug_store_task is not None:
        try:
            _drug_store_task.stop_tab(state)
        except Exception:
            pass
    state.drug_store_tab_active = False
    try:
        ok = browser.restart(
            headless=c.get("misc", {}).get("headless", False),
            log=state.add_log,
            wait=_stop_event.wait,
        )
    except Exception as e:
        state.add_log(f"Browser restart failed: {e}")
        ok = False
    if not ok:
        state.last_error = "Browser restart failed"
    if browser.restart_streak() >= 2:
        # browser.restart closed the side windows to free memory.
        drug_window.reset(state)
        state.snipe_active = False
        state.agg_tab_active = False
        state.agg_tab_crime = ""
    return ok


def _restart_hours(c: dict) -> float:
    try:
        return max(1.0, float(c.get("misc", {}).get("browser_restart_hours", _DEFAULT_RESTART_HOURS)))
    except (TypeError, ValueError):
        return float(_DEFAULT_RESTART_HOURS)


def _scheduled_restart_due(state: GameState, c: dict) -> bool:
    """True once the browser has been up for the configured number of hours
    and nothing is mid-run in the side browsers (a snipe or crime run would be
    cut off by the re-login)."""
    if not c.get("misc", {}).get("scheduled_browser_restart", True):
        return False
    if browser.uptime_seconds() < _restart_hours(c) * 3600:
        return False
    return not (state.snipe_active or state.agg_tab_active or state.drug_tab_active)


def _automation_batch(action_cfg: dict) -> int:
    try:
        n = int(action_cfg.get("automation_batch", automations.DEFAULT_BATCH))
    except (TypeError, ValueError):
        n = automations.DEFAULT_BATCH
    return max(1, min(automations.QUEUE_CAP, n))


def _build_scheduler(c: dict, old_sched: Scheduler = None, state: GameState = None) -> Scheduler:
    sched = Scheduler()
    old_agg = next((t for t in old_sched._tasks if isinstance(t, AggCrimeTask)), None) if old_sched else None

    creds = c.get("credentials", {})
    sched.add(LoginTask(creds.get("email", ""), creds.get("password", "")))

    _earns_task_ref = None
    if c.get("earns", {}).get("enabled", False):
        earn_cfg = c["earns"]
        if earn_cfg.get("earn_mode", "auto") == "manual":
            sched.add(ManualEarnsTask(
                earn_type=earn_cfg.get("earn_type", "surgeon"),
            ))
        else:
            _earns_task_ref = EarnsTask(
                earn_type=earn_cfg.get("earn_type", "surgeon"),
                interval_minutes=earn_cfg.get("check_interval_minutes", 30),
            )
            sched.add(_earns_task_ref)

    global _agg_task
    _agg_task = None
    if c.get("aggravated_crimes", {}).get("enabled", False):
        ac = c["aggravated_crimes"]
        pri = ac.get("primary", {})
        away = ac.get("away_crime", {})
        armed = ac.get("armed", {})
        torch = ac.get("torch", {})
        agg_task = AggCrimeTask(
            primary_crime=pri.get("crime", "pickpocket"),
            primary_threshold=pri.get("energy_threshold", 50),
            away_crime=away.get("crime", "pickpocket"),
            away_threshold=away.get("energy_threshold", 50),
            armed_agg_private=armed.get("agg_private", False),
            armed_agg_drug_house=armed.get("agg_drug_house", False),
            fallback_to_away=ac.get("fallback_to_away", False),
            torch_private=torch.get("torch_private", False),
            torch_payback_public=torch.get("torch_payback_public", "everyone"),
            torch_payback_private=torch.get("torch_payback_private", "everyone"),
            separate_tab=ac.get("separate_tab", False),
        )
        if old_agg is not None and _agg_settings(old_agg) == _agg_settings(agg_task):
            # Crime settings unchanged: keep the same task so a crime-tab run
            # in progress carries on through the save.
            agg_task = old_agg
        agg_task.scheduler = sched
        sched.add(agg_task)
        sched.add(CSPunishmentTask())
        _agg_task = agg_task

    action_cfg = c.get("action", {})
    queue_type = ""
    if action_cfg.get("enabled", False) and action_cfg.get("use_automations", False):
        queue_type = action_cfg.get("type", "") if automations.identifier_for(action_cfg.get("type", "")) else ""
    old_queue = next((t for t in old_sched._tasks if isinstance(t, AutomationQueueTask)), None) if old_sched else None
    if queue_type:
        # The automations page runs this action; keep the same task through
        # unrelated settings saves so its polling schedule carries on.
        batch = _automation_batch(action_cfg)
        if old_queue is not None and old_queue.action_type == queue_type and old_queue.batch == batch:
            sched.add(old_queue)
        else:
            sched.add(AutomationQueueTask(queue_type, batch))
    elif automations.load_owned():
        # Action changed away from a queue mode: take the bot's entries back off the queue.
        if old_queue is not None and not old_queue.action_type:
            sched.add(old_queue)
        else:
            sched.add(AutomationQueueTask(""))
    if action_cfg.get("enabled", False) and not queue_type:
        action_type = action_cfg.get("type", "")
        sub = action_cfg.get("sub_option", "")
        if action_type == "community_service":
            sched.add(CommunityServiceTask())
        elif action_type == "career_training":
            sched.add(CareerTrainingTask(career=sub))
        elif action_type == "fire_duties":
            sched.add(FireDutiesTask())
        elif action_type == "drug_manufacturing":
            sched.add(DrugManufacturingTask())
        elif action_type == "university":
            sched.add(UniversityTask(degree=sub))
        elif action_type == "dog_trains":
            sched.add(DogTrainsTask())
        elif action_type == "training_centre":
            sched.add(TrainingCentreTask(discipline=sub))

    cw_cfg = c.get("case_work", {})
    if cw_cfg.get("enabled", False):
        hosp = cw_cfg.get("hospital", {})
        sched.add(HospitalCaseWorkTask(
            poll_interval=hosp.get("poll_interval", 31),
            tasks=hosp.get("tasks", []),
        ))
        eng = cw_cfg.get("engineering", {})
        sched.add(EngineeringCaseWorkTask(poll_interval=eng.get("poll_interval", 31), tasks=eng.get("tasks", [])))
        fire = cw_cfg.get("fire", {})
        sched.add(FireCaseWorkTask(poll_interval=fire.get("poll_interval", 31), tasks=fire.get("tasks", [])))
        banking = cw_cfg.get("banking", {})
        sched.add(BankingCaseWorkTask(poll_interval=banking.get("poll_interval", 60)))
        law = cw_cfg.get("law", {})
        sched.add(LawyerCaseWorkTask(poll_interval=law.get("poll_interval", 31)))

    away_cfg = c.get("away_action", {})
    if away_cfg.get("enabled", False):
        sched.add(AwayActionTask(action_type=away_cfg.get("type", "drug_manufacturing")))

    launder_cfg = c.get("laundering", {})
    if launder_cfg.get("enabled", False):
        sched.add(LaunderMoneyTask(
            launder_amount=launder_cfg.get("launder_amount", 0),
            preferred_contacts=launder_cfg.get("preferred_contacts", []),
        ))

    sched.add(EarnPlannerTask())
    sched.add(RefreshTask(interval_seconds=60))
    sched.add(ConsumeTask(_consume_queue))
    sched.add(DepositTask(_deposit_queue))
    sched.add(WithdrawTask(_withdraw_queue))
    sched.add(MaintainCashTask())
    _char_history_task_ref = CharacterHistoryTask(_char_history_queue)
    sched.add(_char_history_task_ref)
    sched.add(ObituaryHistoryTask())
    sched.add(PlanJailBreakTask(_jailbreak_plan_queue))
    sched.add(ExecuteJailBreakTask(_jailbreak_execute_queue))
    sched.add(CallOffJailBreakTask(_jailbreak_calloff_queue))
    global _auto_jail_task
    _auto_jail_task = AutoJailTimeTask()
    sched.add(_auto_jail_task)
    sched.add(AutoJailTimeExecuteTask())
    sched.add(AutoJailConsumablesRestoreTask())
    sched.add(JournalCheckTask())
    sched.add(ArchiveJournalsTask(_archive_journals_queue))
    sched.add(JournalActionTask(_journal_action_queue))
    sched.add(CommsCheckTask())
    sched.add(CommsSendTask(_comms_send_queue))
    sched.add(CommsArchiveTask(_comms_archive_queue))
    sched.add(MiddlingTask(_middling_queue))
    sched.add(DrugTradeTask(_drug_trade_queue))
    sched.add(BlindEyeTask())
    sched.add(IllnessTask(_illness_queue))
    sched.add(LawyerRehireTask(_lawyer_rehire_queue))
    sched.add(GymTask())
    sched.add(CasinoTask())
    sched.add(BankingInvestTask())
    sched.add(BusinessCollectTask())
    sched.add(AggListPollTask())
    sched.add(SmartTravelTask())
    sched.add(OnlineAgeTask())
    global _bionics_task, _weapon_store_task, _drug_store_task
    _bionics_task = BionicsTask()
    sched.add(_bionics_task)
    _weapon_store_task = WeaponStoreTask()
    sched.add(_weapon_store_task)
    # Reuse the existing instance so a config save doesn't orphan or reopen the
    # drug store tab — tick_drug_store() reads config live.
    existing_ds = next((t for t in old_sched._tasks if isinstance(t, DrugStoreTask)), None) if old_sched else None
    _drug_store_task = existing_ds or DrugStoreTask()
    sched.add(_drug_store_task)
    sched.add(RespectTask())
    sched.add(EventBossTask())
    sched.add(EventConsumeTask())
    sched.add(ManualEventConsumeTask(_event_consume_queue))
    sched.add(ScrapePlayersTask(_scrape_queue))
    sched.add(CrossroadTask())
    if old_sched:
        existing = next((t for t in old_sched._tasks if isinstance(t, DiscoverSkillsTask)), None)
        sched.add(existing or DiscoverSkillsTask())
    else:
        sched.add(DiscoverSkillsTask())
    sched.add(CombatMedicTask())
    sched.add(BiometricVirusTask())
    sched.add(AllSeeingEyeTask())
    sched.add(NewsEditorTask())
    sched.add(WSMonitorTask())
    sched.add(BusinessScrapeTask())
    sched.add(OnlineCheckTask())
    sched.add(HomeCityCheckTask())
    sched.add(JailCheckTask())
    sched.add(WarHubChecksTask())
    sched.add(BlackMarketCheckTask())
    sched.add(BlackMarketSellTask())
    _player_refresh_task_ref = PlayerRefreshTask()
    sched.add(_player_refresh_task_ref)
    if old_sched:
        existing_startup = next((t for t in old_sched._tasks if isinstance(t, StartupTask)), None)
        if existing_startup:
            existing_startup._earns_task = _earns_task_ref
            existing_startup._char_history_task = _char_history_task_ref
            existing_startup._player_refresh_task = _player_refresh_task_ref
            sched.add(existing_startup)
        else:
            sched.add(StartupTask(_earns_task_ref, _char_history_task_ref, _player_refresh_task_ref))
    else:
        sched.add(StartupTask(_earns_task_ref, _char_history_task_ref, _player_refresh_task_ref))
    sched.add(SyncTask())
    sched.add(HubUpdateTask())
    sched.add(CheckTopJobTask())
    global _snipe_task
    _snipe_task = SnipeTopJobTask()
    sched.add(_snipe_task)
    sched.add(AutoPromoTask())
    sched.add(PromoPageTask())
    sched.add(PromoForumPostTask())
    sched.add(JailDutiesTask())
    sched.add(JailActionTask())
    sched.add(JailConsumeTask())

    if old_agg is not None and old_agg is not _agg_task and state is not None and state.agg_tab_active:
        # Crime settings changed (or crimes turned off): finish the old run so
        # its tab isn't left running against settings that no longer apply.
        old_agg.stop_tab(state)

    _transfer_state(old_sched, sched)
    return sched


def _open_log_file() -> object:
    logs_dir = os.path.join(paths.data_dir(), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    filename = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".log"
    return open(os.path.join(logs_dir, filename), "w", encoding="utf-8", buffering=1)


def _fetch_bar_threads() -> dict:
    import re as _re
    from bs4 import BeautifulSoup as _BS
    BAR_URL = urls.BASE_URL + "/localcity/bar.asp"
    MAIN_URL = urls.BASE_URL + "/main.asp"
    html = browser.navigate(BAR_URL)
    url = browser.current_url()
    if "local.asp" in url:
        browser.navigate(MAIN_URL)
        return {"error": "Bar is currently torched — try again later."}
    soup = _BS(html, "html.parser")
    threads = []
    for a in soup.select("tr.thread td.topic a[href]"):
        href = a.get("href", "")
        title = a.get_text(strip=True)
        m = _re.search(r't=(\d+)', href)
        if m and title:
            threads.append({"id": m.group(1), "title": title})
    browser.navigate(MAIN_URL)
    return {"threads": threads}


def _fetch_jail_inmates() -> dict:
    from bs4 import BeautifulSoup as _BS
    JAIL_URL = urls.BASE_URL + "/localcity/jail.asp"
    MAIN_URL = urls.BASE_URL + "/main.asp"
    html = browser.navigate(JAIL_URL)
    soup = _BS(html, "html.parser")
    inmates = []
    for a in soup.find_all("a", style=lambda v: v and "color: #FFFFFF" in v):
        name = a.get_text(strip=True)
        if name:
            inmates.append(name)
    browser.navigate(MAIN_URL)
    return {"inmates": inmates}


def _should_payback(target: str, c: dict, mode: str = None) -> bool:
    if mode is None:
        mode = c.get("payback_mode", "nobody")
    mode = {"whitelist_only": "friendly", "not_blacklist": "not_opps"}.get(mode, mode)
    if mode == "nobody":
        return False
    if mode == "everyone":
        return True
    import case_targets
    rel = case_targets.relation(target)
    if mode == "friendly":
        return rel == "friendly"
    if mode == "not_opps":
        return rel != "opps"
    return False


def _execute_for_reply(executor, state: GameState, kind: str, **params):
    """Run a UI-requested action on the bot thread and return its reply.
    Actions run synchronously, so the reply (or the error, see
    ActionExecutor.execute) is already queued when execute() returns —
    nothing is gained by waiting, and waiting would stall every task."""
    result_q = queue.Queue()
    executor.execute(Action(kind, result_queue=result_q, **params), state)
    try:
        return result_q.get_nowait()
    except queue.Empty:
        return RuntimeError("The request failed — see the log.")


def _run(c: dict):
    global state
    headless = c.get("misc", {}).get("headless", False)
    domain = urls.domain_from_config(c)
    urls.set_domain(domain)

    state = GameState()
    state.bot_running = True
    drug_window.reset()
    executor = ActionExecutor()
    log_file = _open_log_file()
    _orig_add_log = state.add_log

    def _add_log_with_file(message: str):
        _orig_add_log(message)
        try:
            log_file.write(state.log[-1] + "\n")
        except Exception:
            pass

    state.add_log = _add_log_with_file

    state.add_log(f"Game site: {urls.BASE_URL}")
    if headless and domain.endswith(".com"):
        state.add_log("Warning: headless mode on mafiamatrix.com is likely to get Cloudflare checks. "
                      "Turn Headless Mode off in Settings > Bot if the bot keeps pausing.")
    try:
        state.add_log("Starting browser...")
        browser.start(headless=headless)
        state.add_log("Browser started.")
    except Exception as e:
        state.add_log(f"Browser failed to start: {e}")
        state.last_error = str(e)
        state.bot_running = False
        return

    try:
        global _sched, _state
        sched = _build_scheduler(c)
        _sched = sched
        _state = state

        _was_in_jail = False
        _loop_errors = 0

        threading.Thread(target=_stuck_watchdog, args=(state, _stop_event),
                         name="stuck-watchdog", daemon=True).start()

        while not _stop_event.is_set():
            browser.beat()
            try:
                # Side browser (snipe / separate-tab crimes / live view) asking for
                # fresh cookies. Served even while paused.
                if side_browser.cookies_requested() and state.logged_in:
                    try:
                        side_browser.provide_cookies(browser.export_cookies())
                    except Exception as e:
                        state.add_log(f"Side browser cookie refresh error: {e}")

                # Someone is watching the bot's browser (view-only).
                browser.capture_if_watched()

                if _pause_event.is_set():
                    # A challenge seen while paused is handled by the user
                    # before Resume; don't pause again for it afterwards.
                    browser.take_cloudflare_seen()
                    time.sleep(1)
                    continue

                # A tab was redirected to dead.asp: the character is dead.
                # Notify and stay paused until the user makes a new one.
                if browser.dead_page_seen():
                    _pause_for_dead_character(c, state)
                    continue

                # Detect Cloudflare challenge — pause and wait for manual resolution
                cf_url = browser.take_cloudflare_seen()
                if browser.is_cloudflare_challenge() or cf_url:
                    where = "" if browser.is_cloudflare_challenge() else f" (on {cf_url})"
                    msg = (
                        f"Cloudflare check detected{where} — manual takeover required. "
                        "Complete the challenge in the browser then press Resume."
                    )
                    state.add_log(msg)
                    if c.get("notifications", {}).get("cloudflare_detected", False):
                        state.push_notification("cloudflare_detected", msg)
                    _pause_event.set()
                    continue

                # Detect session expiry on every tick
                if state.logged_in and browser.current_url().rstrip("/") == urls.BASE_URL + "/default.asp" and not browser.is_cloudflare_challenge():
                    state.logged_in = False
                    if c.get("misc", {}).get("relog_on_session_expire", True):
                        msg = "Session expired — will re-login."
                        state.add_log(msg)
                        if c.get("notifications", {}).get("session_expired", False):
                            state.push_notification("session_expired", msg)
                    else:
                        msg = "Session expired — re-login disabled, pausing."
                        state.add_log(msg)
                        if c.get("notifications", {}).get("session_expired", False):
                            state.push_notification("session_expired", msg)
                        state.relog_suppressed = True
                        _pause_event.set()


                # Bar threads requests from the Flask thread
                if not _bar_threads_request.empty():
                    try:
                        _bar_threads_request.get_nowait()
                        _bar_threads_result.put(_fetch_bar_threads())
                    except Exception as e:
                        _bar_threads_result.put(e)

                # Manual player-interaction requests from the Flask thread
                if not _interact_request.empty():
                    try:
                        params = _interact_request.get_nowait()
                        _interact_result.put(_execute_for_reply(executor, state, "interact", **params))
                    except Exception as e:
                        _interact_result.put(e)

                # Profile-tab tasks (sales, apartment stash) from the Flask thread
                if not _profile_task_request.empty():
                    try:
                        kind, params = _profile_task_request.get_nowait()
                        _profile_task_result.put(_execute_for_reply(executor, state, kind, **params))
                    except Exception as e:
                        _profile_task_result.put(e)

                # Drugs-tab tasks from the Flask thread — handed to the drug window,
                # which replies straight to the waiting request.
                while not _drug_task_request.empty():
                    try:
                        kind, params, reply_q = _drug_task_request.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        drug_window.submit(state, Action(kind, **params), reply_q=reply_q)
                    except Exception as e:
                        reply_q.put({"ok": False, "message": f"Couldn't start the drug window: {e}"})

                # Jail inmates requests from the Flask thread
                if not _jail_inmates_request.empty():
                    try:
                        _jail_inmates_request.get_nowait()
                        _jail_inmates_result.put(_fetch_jail_inmates())
                    except Exception as e:
                        _jail_inmates_result.put(e)

                # Warrants check requests from the Flask thread
                if not _warrants_request.empty():
                    try:
                        _warrants_request.get_nowait()
                        _warrants_result.put(_execute_for_reply(executor, state, "check_warrants"))
                    except Exception as e:
                        _warrants_result.put(e)

                # Turn-in warrant requests
                if not _turn_in_warrant_queue.empty():
                    try:
                        params = _turn_in_warrant_queue.get_nowait()
                        executor.execute(Action("turn_in_warrant", **params), state)
                    except Exception as e:
                        state.add_log(f"Turn in warrant error: {e}")

                # Travel requests — a manual travel request always wins; finish the
                # crime tab first so it isn't left running against a stale city.
                if not _travel_queue.empty():
                    from_tab = False
                    try:
                        params = _travel_queue.get_nowait()
                        from_tab = params.pop("_airport_tab", False)
                        if state.agg_tab_active and _agg_task is not None:
                            _agg_task.stop_tab(state)
                        executor.execute(Action("travel", **params), state)
                        if from_tab:
                            _airport_task_finished(state)
                    except Exception as e:
                        state.add_log(f"Travel error: {e}")
                        if from_tab:
                            _airport_task_finished(state, error=str(e))

                # City > Airport tab: retry while the airport was unavailable.
                if _airport_retry_due():
                    _queue_airport_task(state)

                # Resume deferred travel once the travel timer is free
                try:
                    from executor import get_deferred_travel, clear_deferred_travel
                    _dt = get_deferred_travel()
                    # Held (not dropped) while all travel is halted.
                    if _dt and state.timer_ready("travel") and not _ex_travel_halted():
                        clear_deferred_travel()
                        state.add_log(f"Travel timer free — resuming deferred travel to {_dt['target_city']}.")
                        _travel_queue.put(_dt)
                except Exception as e:
                    state.add_log(f"Deferred travel handler error: {e}")

                # Repair complete → resume deferred vehicle travel
                if not _repair_complete_queue.empty():
                    try:
                        _repair_complete_queue.get_nowait()
                        from executor import (get_pending_vehicle_travel_target, clear_pending_vehicle_travel_target,
                                              clear_vehicle_repair_pending)
                        clear_vehicle_repair_pending()
                        pending = get_pending_vehicle_travel_target()
                        clear_pending_vehicle_travel_target()
                        if pending:
                            state.add_log(f"Repair complete — resuming deferred travel to {pending}.")
                            _travel_queue.put({"target_city": pending, "method": "own_vehicle"})
                    except Exception as e:
                        state.add_log(f"Repair complete handler error: {e}")

                # Navigate requests from the Flask thread
                if not _navigate_queue.empty():
                    try:
                        params = _navigate_queue.get_nowait()
                        executor.execute(Action("navigate", **params), state)
                    except Exception as e:
                        state.add_log(f"Navigate error: {e}")

                # Manual skill use requests from the Flask thread
                if not _skill_queue.empty():
                    try:
                        params = _skill_queue.get_nowait()
                        action_kind = params.pop("_action_kind", "use_skill")
                        executor.execute(Action(action_kind, **params), state)
                    except Exception as e:
                        state.add_log(f"Skill use error: {e}")

                # Travel destination fetch (for UI dropdowns)
                if not _travel_dests_request.empty():
                    try:
                        method = _travel_dests_request.get_nowait()
                        _travel_dests_result.put(_fetch_travel_dests(method, state.home_city))
                    except Exception as e:
                        _travel_dests_result.put(e)

                if _stop_event.is_set():
                    break

                # Reload config and rebuild scheduler if Save was pressed (debounced).
                # A crime-tab run keeps going unless its own settings changed
                # (_build_scheduler stops it then).
                if _reload_event.is_set() and time.monotonic() - _reload_requested_at >= _RELOAD_DEBOUNCE:
                    _reload_event.clear()
                    c = cfg.load()
                    sched = _build_scheduler(c, old_sched=sched, state=state)
                    _sched = sched
                    state.add_log("Config reloaded.")

                # A failed relaunch leaves no browser; every task would then fail
                # on it and end the run. Try again (with backoff) instead.
                if not browser.is_running():
                    state.add_log("Browser is not running — relaunching.")
                    if not _restart_browser(state, c):
                        _stop_event.wait(30)
                    continue

                # Game site not answering: tasks stay paused until the back-off
                # ends, then a single probe load decides whether to resume.
                if state.site_down_until:
                    if time.time() < state.site_down_until:
                        time.sleep(1)
                        continue
                    import executor as _ex
                    if not _ex.probe_site(state):
                        continue

                try:
                    _check_manual_hold(state)
                    sched.tick(state, executor)

                    if state.drug_store_tab_active and _drug_store_task is not None:
                        _drug_store_task.tick_drug_store(state)
                except Exception as tick_err:
                    # Task code that talks to the browser outside executor.execute()
                    # has no recovery of its own — a dead driver here would otherwise
                    # end the whole run.
                    if not browser.is_lost_error(tick_err):
                        raise
                    state.add_log(f"Browser lost during tick: {tick_err} — restarting browser.")
                    crash_report.capture("crash", tick_err, state, state.current_task or "tick")
                    if not _restart_browser(state, c):
                        # Don't spin on a machine that can't launch Chrome right now.
                        time.sleep(30)

                # Refresh the earns list after a promotion (set by Promo Page / the
                # top-job sniper). earn.asp isn't usable from jail or hospital, so
                # it waits until the character is out.
                if (state.earn_catalog_refresh_pending and state.logged_in
                        and not state.in_jail and not state.in_hospital):
                    state.earn_catalog_refresh_pending = False
                    state.add_log("Refreshing the earns list.")
                    executor.execute(Action("refresh_earn_catalog"), state)

                if browser.should_restart_for_nav_failures():
                    state.add_log("Too many consecutive navigation failures — restarting browser.")
                    _restart_browser(state, c)
                elif _scheduled_restart_due(state, c):
                    state.add_log(f"Browser has been running for {_restart_hours(c):g} hours — restarting "
                                  f"to free memory. ({crash_report.resource_summary()})")
                    # The side browsers are idle (checked above); close them too so
                    # their Chrome processes are recycled — they relaunch on next use.
                    side_browser.shutdown()
                    if not _restart_browser(state, c):
                        time.sleep(30)

                _scheduler_snapshot = sched.snapshot(state)

                # Respect refresh requests from the Flask thread
                if not _respect_refresh_queue.empty():
                    try:
                        _respect_refresh_queue.get_nowait()
                        executor.execute(Action("fetch_respect"), state)
                    except Exception as e:
                        state.add_log(f"Respect refresh error: {e}")

                # Manual WS-monitor check requests from the Flask thread
                if not _ws_monitor_queue.empty():
                    try:
                        item = _ws_monitor_queue.get_nowait()
                        target = item if isinstance(item, str) else None
                        executor.execute(Action("ws_monitor", target=target), state)
                    except Exception as e:
                        state.add_log(f"WS monitor error: {e}")

                # Profile fetch requests from the Flask thread
                if not _profile_request.empty():
                    try:
                        _profile_request.get_nowait()
                        _profile_result.put(_execute_for_reply(executor, state, "fetch_profile"))
                    except Exception as e:
                        _profile_result.put(e)

                # Game Settings sub-tab requests (fetch / save options, quit) from the Flask thread
                if not _game_settings_request.empty():
                    try:
                        kind, params = _game_settings_request.get_nowait()
                        _game_settings_result.put(_execute_for_reply(executor, state, kind, **params))
                    except Exception as e:
                        _game_settings_result.put(e)

                # Bulk-add laundering contacts if requested from UI
                if not _bulk_launder_queue.empty():
                    try:
                        item = _bulk_launder_queue.get_nowait()
                        if isinstance(item, str):
                            executor.execute(Action("add_launder_contact", username=item), state)
                        else:
                            executor.execute(Action("bulk_add_launder_contacts"), state)
                    except Exception as e:
                        state.add_log(f"Bulk launder error: {e}")

                # Manual auto-jail check if requested from UI
                if not _auto_jail_check_queue.empty():
                    try:
                        _auto_jail_check_queue.get_nowait()
                        if _auto_jail_task is not None:
                            if _auto_jail_task.can_run(state):
                                state.add_log("Auto Jail Time: manual check triggered.")
                                _auto_jail_task.run(state, executor)
                            else:
                                state.add_log("Auto Jail Time: manual check skipped — conditions not met "
                                              "(mode off, no partner, action timer busy, or no target).")
                    except Exception as e:
                        state.add_log(f"Auto Jail Time: manual check error: {e}")

                # Clear earn queue if requested from UI
                if _clear_earn_event.is_set():
                    _clear_earn_event.clear()
                    executor.execute(Action("clear_earn_queue"), state)

                # Clear jail duty queue if requested from UI
                if _clear_jail_duty_queue_event.is_set():
                    _clear_jail_duty_queue_event.clear()
                    executor.execute(Action("clear_jail_duty_queue"), state)

                # Run jail duties immediately (e.g. after switching from manual to auto)
                if _run_jail_duties_event.is_set():
                    _run_jail_duties_event.clear()
                    duty = c.get("jail", {}).get("duty", "laundry")
                    executor.execute(Action("jail_duties", duty=duty), state)

                # Jailed notification — fires once when in_jail flips True
                if state.in_jail and not _was_in_jail:
                    if c.get("notifications", {}).get("jailed", False):
                        state.push_notification("jailed", "Bot went to jail.")
                _was_in_jail = state.in_jail

                # Payback after a successful crime
                if getattr(state, "_last_crime_victim", None):
                    victim = state._last_crime_victim
                    amount = state._last_crime_amount
                    payback_mode_override = getattr(state, "_last_crime_payback_mode", None)
                    del state._last_crime_victim
                    del state._last_crime_amount
                    if hasattr(state, "_last_crime_payback_mode"):
                        del state._last_crime_payback_mode
                    if _should_payback(victim, c, mode=payback_mode_override):
                        executor.execute(Action("payback", amount=amount, target=victim), state)

                time.sleep(2)
                _loop_errors = 0
            except Exception as loop_err:
                # Anything not handled above (a task helper, a UI request, a
                # parse error) used to end the whole run. Log it, keep going,
                # and only stop if every iteration keeps failing.
                if browser.is_lost_error(loop_err):
                    state.add_log(f"Browser lost: {loop_err} — restarting browser.")
                    crash_report.capture("crash", loop_err, state, state.current_task or "loop")
                    if not _restart_browser(state, c):
                        _stop_event.wait(30)
                    continue
                _loop_errors += 1
                first_line = (str(loop_err).strip().splitlines() or [type(loop_err).__name__])[0][:300]
                state.add_log(f"Unexpected error ({_loop_errors} in a row): {first_line} — continuing.")
                crash_report.capture("loop_error", loop_err, state, state.current_task or "loop")
                if _loop_errors >= _MAX_LOOP_ERRORS:
                    stop(f"{_loop_errors} errors in a row — last: {first_line}")
                    break
                _stop_event.wait(min(5 * _loop_errors, 60))

        state.add_log(f"Bot stopping: {_stop_reason or 'stop requested'}.")
    except Exception as e:
        state.add_log(f"Bot crashed: {e}")
    except BaseException as e:
        # Not an Exception (e.g. SystemExit, GreenletExit): would otherwise end
        # the run silently, straight into the logout below.
        state.add_log(f"Bot stopped by {type(e).__name__}: {e!r}")
    finally:
        side_browser.shutdown()
        drug_window.reset(state)
        state.snipe_active = False
        state.agg_tab_active = False
        state.agg_tab_crime = ""
        if _drug_store_task is not None:
            _drug_store_task.stop_tab(state)
        try:
            if state.logged_in and c.get("misc", {}).get("logout_on_stop", True):
                state.add_log("Logging out...")
                browser.navigate(urls.BASE_URL + "/default.asp?action=logout")
        except Exception:
            pass
        browser.stop()
        state.bot_running = False
        try:
            log_file.close()
        except Exception:
            pass


def start():
    global _thread, _stop_event
    if _thread and _thread.is_alive():
        return
    global _stop_reason
    _stop_reason = ""
    _stop_event.clear()
    _pause_event.clear()
    _cancel_snipe_event.clear()
    _cancel_agg_event.clear()
    _drop_stale_requests()
    c = cfg.load()
    _thread = threading.Thread(target=_run, args=(c,), daemon=True)
    _thread.start()


_stop_reason = ""

# Game events found in journals (drug trades, illness, finished repairs) are
# still worth acting on after a restart; everything else in a queue is a UI
# click from the previous run.
_KEEP_ON_START = ("_drug_trade_queue", "_illness_queue", "_repair_complete_queue", "_lawyer_rehire_queue")


def _drop_stale_requests():
    """Forget UI requests left from the previous run, so a travel, withdraw
    or skill clicked just before Stop doesn't run hours later on Start."""
    for name, obj in list(globals().items()):
        if isinstance(obj, queue.Queue) and name.startswith("_") and name not in _KEEP_ON_START:
            while True:
                try:
                    obj.get_nowait()
                except queue.Empty:
                    break
    for ev in (_reload_event, _clear_earn_event, _clear_jail_duty_queue_event, _run_jail_duties_event):
        ev.clear()


def stop(reason: str = ""):
    """Stop the bot. `reason` is logged when the run ends (e.g. "Stop button
    in the control panel", "Restart via Player Hub (user)")."""
    global _stop_reason
    _stop_reason = reason
    _stop_event.set()
    _pause_event.clear()
    _cancel_snipe_event.set()
    _cancel_agg_event.set()
    from executor import reset_all_cooldowns
    reset_all_cooldowns()


def cancel_snipe():
    _cancel_snipe_event.set()


def cancel_agg_tab():
    _cancel_agg_event.set()


def start_snipe():
    from tasks.check_top_job import TOP_JOB_MAP
    if state is None or not state.logged_in:
        return
    if state.snipe_top_job_pending or state.snipe_active:
        return
    if state.next_rank not in TOP_JOB_MAP:
        return
    state.snipe_top_job_promo_url = TOP_JOB_MAP[state.next_rank]
    state.snipe_top_job_pending = True
    state.add_log(f"SnipeTopJob: manually triggered for {state.next_rank}.")


def _pause_for_dead_character(c: dict, state):
    msg = "Character is dead. Please create a new character."
    state.add_log(f"Redirected to dead.asp. {msg} Bot paused.")
    if c.get("notifications", {}).get("session_expired", False):
        state.push_notification("session_expired", msg)
    _pause_event.set()


def pause():
    _pause_event.set()
    state.add_log("Bot paused.")


def resume():
    state.relog_suppressed = False
    browser.clear_dead_page()   # made a new character (or it was a false alarm)
    _pause_event.clear()
    state.add_log("Bot resumed.")


def get_bionics_task():
    return _bionics_task


def get_weapon_store_task():
    return _weapon_store_task


def get_drug_store_task():
    return _drug_store_task


def get_state():
    return _state


def get_scheduler_snapshot() -> list:
    if _sched is not None and _state is not None:
        try:
            return _sched.snapshot(_state)
        except Exception:
            pass
    return _scheduler_snapshot


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()


def wait_stopped(timeout: float) -> bool:
    """Block until the bot thread exits (its finally closes the browsers).
    Returns False if it is still alive after timeout."""
    if _thread is not None:
        _thread.join(timeout)
    return not is_running()


def is_paused() -> bool:
    return _pause_event.is_set()


def request_reload():
    global _reload_requested_at
    _reload_requested_at = time.monotonic()
    _reload_event.set()


def request_bulk_launder():
    _bulk_launder_queue.put(True)


def request_add_launder(username: str):
    """Establish a laundering deal with one player on the next loop pass."""
    if username and username.strip():
        _bulk_launder_queue.put(username.strip())


def request_auto_jail_check():
    _auto_jail_check_queue.put(True)


def request_consume(consume_type: str):
    _consume_queue.put(consume_type)


def request_event_consume(name: str):
    _event_consume_queue.put(name)


def request_scrape_players():
    _scrape_queue.put(True)


def request_scrape_player(username: str):
    _scrape_queue.put(username)


def request_journal_action(entry_id: str, action_url: str, action_type: str = ""):
    _journal_action_queue.put({"entry_id": entry_id, "url": action_url, "action_type": action_type})


def request_deposit():
    _deposit_queue.put(True)


def request_withdraw(amount: int):
    _withdraw_queue.put(amount)


def request_char_history_refresh():
    _char_history_queue.put(True)


MANUAL_HOLD_MINUTES = 30


def hold_actions(minutes: int = MANUAL_HOLD_MINUTES) -> bool:
    """Hold the action timer for `minutes` (Income > Actions "Hold 30 min")."""
    if _state is None:
        return False
    _state.manual_hold_until = time.time() + minutes * 60
    _state.hold_action_timer = True
    _state.add_log(f"Actions held for {minutes} minutes.")
    return True


def resume_actions(state=None, reason: str = "resumed") -> bool:
    """End a manual hold. The action timer hold stays on if Auto Jail Time
    is holding it for a jail break."""
    state = state or _state
    if state is None:
        return False
    was_held = state.manual_hold_until > 0
    state.manual_hold_until = 0.0
    if not state.auto_jail_hold and not jailbreak_plan_pending():
        state.hold_action_timer = False
    if was_held:
        state.add_log(f"Actions hold {reason}.")
    return True


def _check_manual_hold(state):
    """Expire a manual hold, and keep hold_action_timer on while one runs
    (a jail break plan clears that flag when it finishes)."""
    if not state.manual_hold_until:
        return
    if time.time() >= state.manual_hold_until:
        resume_actions(state, "ended after 30 minutes")
    elif not state.hold_action_timer:
        state.hold_action_timer = True


def request_jailbreak_plan(target: str, partner: str, hold_action_timer: bool):
    if hold_action_timer and _state is not None:
        _state.hold_action_timer = True
    _jailbreak_plan_queue.put({
        "target": target,
        "partner": partner,
        "hold_action_timer": hold_action_timer,
    })


def jailbreak_plan_pending() -> bool:
    return not _jailbreak_plan_queue.empty()


def request_jailbreak_execute():
    _jailbreak_execute_queue.put(True)


def request_jailbreak_calloff():
    _jailbreak_calloff_queue.put(True)


def request_archive_journals(pages: int | None = None):
    _archive_journals_queue.put({"pages": pages})


def request_middle(item: dict):
    """Queue a !middle run from the UI (same as the in-game command, with no one to reply to)."""
    _middling_queue.put(item)


def request_send_comms(to: str, subject: str, body: str):
    _comms_send_queue.put({"_action": "send_comms", "to": to, "subject": subject, "body": body})


def request_reply_comms(conv_id: str, body: str):
    _comms_send_queue.put({"_action": "reply_comms", "conv_id": conv_id, "body": body})


def request_archive_comms(pages: int | None = None):
    _comms_archive_queue.put({"pages": pages})


def request_jail_inmates(timeout: float = 15.0) -> dict:
    while not _jail_inmates_result.empty():
        _jail_inmates_result.get_nowait()
    _jail_inmates_request.put(True)
    result = _jail_inmates_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def online_population() -> dict:
    """Parse whosonlinecell from current page HTML — no navigation needed."""
    import re as _re
    from bs4 import BeautifulSoup as _BS
    import players as _pl
    html = state.page_html
    own = state.own_name
    is_gangster = (state.occupation or "").lower() == "gangster"
    own_city = (state.home_city or "").lower()
    soup = _BS(html, "html.parser")
    cell = soup.find("div", id="whosonlinecell")
    jail_inmates = []
    partners = []
    _GANGSTER_CLASSES = {"crime", "crewleader", "godfather"}
    _EXCLUDE_CLASSES = {"crime", "crewleader", "godfather", "cdtc", "jail"}
    player_store = _pl.load().get("players", {})
    if cell:
        for a in cell.find_all("a", id=_re.compile(r"^profileLink:")):
            parts = a.get("id", "").split(":")
            if len(parts) < 2:
                continue
            name = parts[1]
            classes = set(a.get("class", []))
            if "jail" in classes:
                jail_inmates.append(name)
            if "normal" in classes and name != own:
                if is_gangster:
                    if classes & _GANGSTER_CLASSES:
                        partners.append(name)
                else:
                    if not (classes & _EXCLUDE_CLASSES):
                        p = player_store.get(name, {})
                        p_city = p.get("homecity", "").lower()
                        if p_city == own_city:
                            partners.append(name)
    return {
        "jail_inmates": sorted(jail_inmates),
        "partners": sorted(partners),
    }


def request_respect_refresh():
    _respect_refresh_queue.put(True)


def request_ws_monitor(target=None):
    _ws_monitor_queue.put(target if target else True)


def request_clear_earn_queue():
    _clear_earn_event.set()


def request_clear_jail_duty_queue():
    _clear_jail_duty_queue_event.set()


def request_run_jail_duties():
    _run_jail_duties_event.set()


def request_bar_threads(timeout: float = 15.0) -> dict:
    while not _bar_threads_result.empty():
        _bar_threads_result.get_nowait()
    _bar_threads_request.put(True)
    result = _bar_threads_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result



def request_profile(timeout: float = 30.0) -> dict:
    while not _profile_result.empty():
        _profile_result.get_nowait()
    _profile_request.put(True)
    result = _profile_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def request_game_settings(kind: str, timeout: float = 45.0, **params) -> dict:
    """Run a Game Settings action ("fetch_game_options", "save_game_options",
    "quit_game") on the bot thread and return its result dict."""
    while not _game_settings_result.empty():
        _game_settings_result.get_nowait()
    _game_settings_request.put((kind, params), timeout=5)
    result = _game_settings_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def request_warrants(timeout: float = 30.0) -> list:
    while not _warrants_result.empty():
        _warrants_result.get_nowait()
    _warrants_request.put(True)
    result = _warrants_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def request_interact(crime: str, target: str, amount: int = 0, timeout: float = 90.0) -> dict:
    """Queue a single manual player interaction on the bot thread and return its result."""
    while not _interact_result.empty():
        _interact_result.get_nowait()
    _interact_request.put({"crime": crime, "target": target, "amount": amount})
    result = _interact_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def request_profile_task(kind: str, timeout: float = 90.0, **params) -> dict:
    """Run an on-demand UI task (Profile-tab sales and apartment stash, City →
    Hospital) on the bot thread and return its result dict ({"ok": bool, "message": str, ...})."""
    while not _profile_task_result.empty():
        _profile_task_result.get_nowait()
    _profile_task_request.put((kind, params), timeout=timeout)
    result = _profile_task_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result


def request_drug_task(kind: str, timeout: float = 120.0, **params) -> dict:
    """Run a Drugs-tab action in the drug window (its own Chrome window, see
    drug_window.py) and return its result dict ({"ok": bool, "message": str, ...})."""
    if kind not in drug_window.UI_ACTIONS:
        raise ValueError(f"Not a drug action: {kind}")
    reply_q: queue.Queue = queue.Queue(maxsize=1)
    _drug_task_request.put((kind, params, reply_q))
    try:
        return reply_q.get(timeout=timeout)
    except queue.Empty:
        raise RuntimeError("The drug window didn't answer in time — see the log.")


def request_navigate(url: str):
    _navigate_queue.put({"url": url})


def request_turn_in_warrant(url: str, case_id: str):
    _turn_in_warrant_queue.put({"url": url, "case_id": case_id})


def request_travel(target_city: str, method: str):
    _travel_queue.put({"target_city": target_city, "method": method})


def request_airport_task(target_city: str, method: str, retry: bool):
    """Start a trip from the City > Airport tab. With retry on, an airport
    that redirects to local.asp is tried again every 10 minutes."""
    with _airport_task_lock:
        _airport_task.clear()
        _airport_task.update({
            "target_city": target_city, "method": method, "retry": bool(retry),
            "status": "queued", "message": "Waiting for the bot to pick it up.",
            "attempts": 0, "updated_at": time.time(), "next_retry_at": None,
        })
    _travel_queue.put({"target_city": target_city, "method": method, "_airport_tab": True})


def cancel_airport_task():
    """Stop a pending retry from the City > Airport tab."""
    with _airport_task_lock:
        if _airport_task.get("status") == "retrying":
            _airport_task.update({"status": "cancelled", "next_retry_at": None,
                                  "message": "Retry cancelled.", "updated_at": time.time()})


def get_airport_task() -> dict:
    with _airport_task_lock:
        return dict(_airport_task)


def _airport_retry_due() -> bool:
    with _airport_task_lock:
        nxt = _airport_task.get("next_retry_at")
        return _airport_task.get("status") == "retrying" and bool(nxt) and time.time() >= nxt


def _queue_airport_task(state):
    with _airport_task_lock:
        _airport_task.update({"status": "queued", "next_retry_at": None, "updated_at": time.time()})
        target, method = _airport_task["target_city"], _airport_task["method"]
    state.add_log(f"Airport: retrying travel to {target}.")
    _travel_queue.put({"target_city": target, "method": method, "_airport_tab": True})


def _airport_task_finished(state, error: str = ""):
    """Record the outcome of an Airport-tab trip and schedule a retry if the
    airport was unavailable and retry is on."""
    import executor as _ex
    out = _ex.last_travel_outcome() or {}
    ok = bool(out.get("ok")) and not error
    code = "error" if error else out.get("code", "")
    message = error or out.get("message", "") or ("Done." if ok else "Travel failed.")
    with _airport_task_lock:
        _airport_task["attempts"] = _airport_task.get("attempts", 0) + 1
        _airport_task["updated_at"] = time.time()
        _airport_task["message"] = message
        if ok:
            _airport_task.update({"status": "done", "next_retry_at": None})
        elif code == "deferred":
            _airport_task.update({"status": "deferred", "next_retry_at": None})
        elif code == "airport_unavailable" and _airport_task.get("retry"):
            _airport_task.update({"status": "retrying",
                                  "next_retry_at": time.time() + AIRPORT_RETRY_SECS})
            state.add_log(f"Airport: unavailable — retrying travel to "
                          f"{_airport_task['target_city']} in {AIRPORT_RETRY_SECS // 60} minutes.")
        else:
            _airport_task.update({"status": "failed", "next_retry_at": None})


def request_use_skill(params: dict):
    _skill_queue.put(params)


def _fetch_travel_dests(method: str, home_city: str = "") -> list:
    import urls as _urls
    import travel_parser

    def _open(d) -> bool:
        # A lockdown doesn't apply to the character's own home city.
        return d["open"] or d["name"].lower() == (home_city or "").lower()
    if method == "own_vehicle":
        html = browser.navigate(_urls.BASE_URL + "/travel/travel.asp")
        return [
            {
                "value": d["name"],
                "label": d["name"] if d["open"] else f"{d['name']} (closed)",
                "open": _open(d),
            }
            for d in travel_parser.parse_vehicle_destinations(html)
        ]
    else:
        html = browser.navigate(_urls.BASE_URL + "/travel/airport.asp")
        return [
            {
                "value": d["name"],
                "label": d["label"] if d["open"] or "closed" in d["label"].lower()
                         else f"{d['label']} (closed)",
                "open": _open(d),
                "costs": d["costs"],
                "minutes": d["minutes"],
            }
            for d in travel_parser.parse_airport_destinations(html)
        ]


def request_travel_dests(method: str, timeout: float = 15.0) -> list:
    while not _travel_dests_result.empty():
        _travel_dests_result.get_nowait()
    _travel_dests_request.put(method)
    result = _travel_dests_result.get(timeout=timeout)
    if isinstance(result, Exception):
        raise result
    return result

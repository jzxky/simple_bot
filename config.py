import json
import os
import threading
import paths

CONFIG_PATH = os.path.join(paths.data_dir(), "config.json")
ENV_PATH = os.path.join(paths.data_dir(), ".env")
# Captured at import, before anything calls load() (which writes a default
# config.json when none exists) — the UI uses it to detect a first run.
CONFIG_EXISTED_AT_START = os.path.exists(CONFIG_PATH)

DEFAULT_CONFIG = {
    "earns": {
        "enabled": True,
        "earn_type": "surgeon",
        "earn_mode": "auto",
        "show_all": False,
        "check_interval_minutes": 30
    },
    "earn_planner": {
        "enabled": False,
        "limits": {}
    },
    "aggravated_crimes": {
        "enabled": True,
        "primary": {
            "crime": "hack",
            "energy_threshold": 60
        },
        "away_crime": {
            "crime": "pickpocket",
            "energy_threshold": 50
        },
        "armed": {
            "agg_private": False,
            "agg_drug_house": False,
            "payback_private": False,
            "payback_public": False
        },
        "torch": {
            "torch_private": False,
            "torch_payback_public": "everyone",
            "torch_payback_private": "everyone"
        },
        "fallback_to_away": False,
        "target_young_only": False,
        "young_age_threshold_hours": 24,
        "separate_tab": False
    },
    "action": {
        "enabled": True,
        "type": "community_service",
        "sub_option": "",
        "fallback_action": "",
        "career_training_stop_at_14": False,
        "use_automations": False,
        "automation_batch": 20
    },
    "away_action": {
        "enabled": False,
        "type": "drug_manufacturing"
    },
    "laundering": {
        "enabled": False,
        "launder_amount": 0,
        "preferred_contacts": []
    },
    "university": {
        "completed": []
    },
    "payback_mode": "everyone",
    "career_training": {
        "career": "fire"
    },
    "misc": {
        "logout_on_stop": True,
        "relog_on_session_expire": True,
        "scheduled_browser_restart": True,
        "browser_restart_hours": 24,
        "min_cash_on_hand": 0,
        "headless": False,
        "domain": "mafiamatrix.com",
        "show_scheduler": False,
        "debug_logging": False,
        "show_timers_row": True,
        "screenshot_errors": False,
        "auto_hire_lawyer": True
    },
    "event_boss": {
        "enabled": False,
        "consume": {
            "case": False, "launder": False, "travel": False, "agg_strength": False,
            "agg_pro": False, "earn": False, "action": False, "random": False,
        },
    },
    "case_work": {
        "enabled": False,
        "hospital": {
            "poll_interval": 31,
            "tasks": [
                {"type": "bionics",    "target": "all"},
                {"type": "sex_change", "target": "all"},
                {"type": "flu",        "target": "all"},
                {"type": "recover",    "target": "all"},
                {"type": "dna",        "enabled": True},
            ]
        },
        "fire": {
            "poll_interval": 31,
            "tasks": [
                {"type": "fires",          "enabled": True},
                {"type": "investigations", "enabled": True},
                {"type": "inspections",    "enabled": True},
            ]
        },
        "engineering": {
            "poll_interval": 31,
            "tasks": [
                {"type": "construct_apartment", "target": "all"},
                {"type": "repair_business",     "enabled": True},
                {"type": "repair_vehicle",      "target": "all"},
                {"type": "construct_vault",     "target": "all"},
            ]
        },
        "banking": {
            "poll_interval": 60
        },
        "law": {
            "poll_interval": 31,
            "auto_weed": False,
            "weed_queue_threshold": 1,
            "prioritize_friendly": False,
            "priority_targets": [],
            "client_skip": [],
            "client_skip_jail": [],
            "travel_guard": False,
            "auto_travel": False,
            "blacklisted_cases": []
        }
    },
    "players": {
        "enabled": True,
        "refresh_interval_minutes": 180
    },
    "gym": {
        "enabled": False,
        "activity": "weights",
        "auto_travel": False,
    },
    "casino": {
        "enabled": False,
        "activity": "slots",
        "bet_amount": 100,
        "auto_travel": False,
    },
    "banking": {
        "auto_invest_enabled": False,
        "investment_term": "3,2.25",
        "invest_amount": 0,
        "auto_weed": False,
        "weed_queue_threshold": 5,
        "launder_queue_size": 0,
    },
    "travel": {
        "ignore_closed": False,            # travel to cities in lockdown (Closed) anyway
        "halt_all": False,                 # never travel (smart travel, auto-travel, airport, urgent trips)
    },
    "smart_travel": {
        "enabled": False,
        "priority_order": ["bionics_window", "weapon_window", "lawyer_cases", "gym", "casino"],
        "home": "home_city",               # "home_city" | "Auckland" | "Beirut" | "Chicago"
    },
    "promo": {
        "monitor_top_job": False,
        "top_job_thread_id": "",
        "snipe_own_tab": True,             # run the top job sniper in its own (side browser) tab
        "snipe_interval": 1.0,             # seconds between the sniper's main.asp loads (0 = back-to-back)
        "auto_promo": {"enabled": False},
        "choices": {
            "schooled": "A", "mule": "A", "hardrock": "A", "lifer": "A",
            "mayor": "B",
            "bank_teller": "A", "loan_officer": "A", "bank_manager": "A",
            "fire_fighter": "B", "fire_chief": "B",
            "mortician_assistant": "B", "mortician": "A", "funeral_director": "A",
            "nurse": "A", "doctor": "B", "surgeon": "B", "hospital_director": "A",
            "legal_secretary": "B", "lawyer": "B", "judge": "A", "supreme_court_judge": "B",
            "mechanic": "A", "technician": "B", "engineer": "B", "chief_engineer": "A",
            "supervisor": "A", "superintendent": "B", "commissioner_general": "A",
            "sergeant": "B", "senior_sergeant": "A", "detective": "B", "commissioner": "B",
            "dealer": "A", "giovane_dhonore": "A", "enforcer": "A", "piciotto": "A",
            "sgarrista": "A", "capodecima": "A", "caporegime": "A", "boss": "B", "don": "A",
        }
    },
    "crossroads": {
        "enabled": False,
        "selection": "current",   # "current" | "new"
    },
    "black_market": {
        "check_enabled": True,             # read the local black market and upload prices to the hub
        "check_interval_min": 15,          # minutes between checks (also checks on arrival in a new city)
        "trading_enabled": False,          # buy before travel, sell after arriving
        "max_data_age_min": 60,            # target city prices older than this aren't trusted
        "min_profit_pct": 10,              # a buy or sell must clear this margin over cost
        "max_spend": 0,                    # most clean money spent on one trip's buys (0 = no cap)
        "keep_cash": 0,                    # never spend below this cash balance
    },
    "war_mode": {
        "enabled": False,
        "mode": "local",
        "checking_enabled": False,
        "monitor_interval_minutes": 5,
        "server_check_interval_minutes": 5,
        "business_check_interval_seconds": 31,
        "online_check_interval_minutes": 1,
        "home_city_check_interval_minutes": 5,
        "jail_check_interval_minutes": 5,
        "skip_pin": False,
        "discord_webhook_url": "",
    },
    "consumables": {
        "timer_limit": "00:00",
        "auto_consume": False,
        "auto_consumable": "",
        "consumable_limit": 33,
        "buffer": 0,
        "smart_consumables": False,
        "auto_detect_consumable_limit": False
    },
    "jail": {
        "enabled": False,
        "duty": "laundry",
        "duty_mode": "auto",
        "action": "gym",
        "use_consumables": False,
        "consumable": "cigarettes",
        "auto_jail_time": "off",
        "auto_jail_partner": "",
        "consumables_auto_off": False,
        "use_warrants": False,
        "auto_warrant_handling": "none",
        "jailbreak_execute_at": 0,
    },
    "character_history": {
        "enabled": False,
        "refresh_interval_minutes": 30,
        "obituary_last_run": 0
    },
    "bionics": {
        "enabled": False,
        "wanted_items": [],
        "priority_order": [],
        "check_interval_window_minutes": 5,      # check cadence while inside an active window
        "check_interval_no_window_minutes": 16,  # check cadence when window off / outside window
        "use_time_window": False,
        "window_start": "00:00",
        "window_end": "23:59",
        "auto_restock": False,
        "share_restocks_hub": True,   # send stock increases to the hub's Restocks page
        "use_hub_restocks": False     # set the window from the restock a hub user picked
    },
    "weapon_store": {
        "enabled": False,
        "wanted_items": [],
        "priority_order": [],
        "check_interval_window_minutes": 5,
        "check_interval_no_window_minutes": 16,
        "use_time_window": False,
        "window_start": "00:00",
        "window_end": "23:59",
        "auto_restock": False,
        "share_restocks_hub": True,   # send stock increases to the hub's Restocks page
        "use_hub_restocks": False     # set the window from the restock a hub user picked
    },
    "drug_store": {
        "enabled": False,
        "wanted_items": [],
        "priority_order": [],
        "check_interval_minutes": 5,
        "check_interval_seconds": 0
    },
    "autobuy": {
        "enabled": False,
        "drugs": {
            "marijuana": {"max_price": 1000,  "max_qty": 9999},
            "ecstasy":   {"max_price": 5000,  "max_qty": 500},
            "acid":      {"max_price": 1000,  "max_qty": 0},
            "speed":     {"max_price": 1500,  "max_qty": 0},
            "pice":      {"max_price": 2000,  "max_qty": 0},
            "heroin":    {"max_price": 3000,  "max_qty": 400},
            "cocaine":   {"max_price": 4500,  "max_qty": 500}
        }
    },
    "skills": {
        "combat_medic": {"target": ""},
        "biometric_virus": {"target": ""},
        "travel_expert": {"enabled": False, "target": "", "travel_timer_threshold": 2},
        "all_seeing_eye": {"enabled": False, "target": ""},
        "news_editor": {"target": "", "title": "", "event": ""},
    },
    "remote": {
        "enabled": False,
        "allow_plugins": False,
        "allow_discord": False,
        "share_actions": True,
        "forward_comms": False,
    },
    "sync": {
        "enabled": False,
        "server_url": "",
        "api_key": "",
        "share_crash_reports": False,
        "client_id": "",
        "interval_minutes": 2,
        "sync_online_time": True,
        "sync_lists": True,
        "sync_groups": True,
        "snapshot_enabled": True,
        "update_interval_minutes": 10,
        "profiles_per_update": 5,
    },
    "communications": {
        "enabled": False
    },
    "drug_house": {
        "allow_travel_with_stock": False,
        # Default selling prices to dealer contacts (Contact Prices overlay / Update All)
        "default_prices": {}
    },
    "middling": {
        "enabled": False,
        # In-game !middle only from Friendly players; others get a "restricted" reply
        "friendly_only": False,
        "max_on_hand": 500,
        # --all runs give up when the buyer hasn't accepted an offer within this long
        "accept_timeout_mins": 30,
        "prices": {
            "marijuana": 500,
            "ecstasy": 6000,
            "acid": 2000,
            "speed": 3000,
            "ice": 3500,
            "heroin": 5000,
            "cocaine": 5000,
        }
    },
    "drug_contacts": [],   # [{name, link}] from /income/deals.asp, refreshed by "Reload Contacts"
    "notifications": {
        "bionics_in_stock":        True,
        "bionics_purchased":       True,
        "bionics_restock":         False,
        "weapon_store_in_stock":   True,
        "weapon_store_purchased":  True,
        "weapon_store_restock":    False,
        "promotion_success":       True,
        "auto_promo":          True,
        "promo_forum_post":    True,
        "session_expired":     True,
        "cloudflare_detected": True,
        "jailed":              False,
        "targets_exhausted":   False,
        "mhs_protected":       True,
        "protection_dropped":  True,
        "lawyer_quit":         True,
        "warrants_outstanding": True,
        "agg_not_available":   True,
        "agg_missing_item":    True,
        "dog_trains_unavailable": False,
        "new_message":         False,
        "no_available_earns":  True,
        "earn_crime_blocked":  True,
        "discord_change":      True,
    }
}

_lock = threading.Lock()


def _load_env() -> dict:
    """Load MM_EMAIL and MM_PASSWORD from .env file."""
    creds = {"email": "", "password": ""}
    if not os.path.exists(ENV_PATH):
        return creds
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            key, _, val = line.partition("=")
            if key.strip() == "MM_EMAIL":
                creds["email"] = val.strip()
            elif key.strip() == "MM_PASSWORD":
                creds["password"] = val.strip()
    return creds


def get_env_var(key: str, default: str = "") -> str:
    """Read a single variable from the .env file, falling back to os.environ."""
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH) as f:
            for line in f:
                line = line.strip()
                if "=" not in line or line.startswith("#"):
                    continue
                k, _, v = line.partition("=")
                if k.strip() == key:
                    return v.strip()
    return os.environ.get(key, default)


def credentials_present() -> bool:
    creds = _load_env()
    return bool(creds["email"] and creds["password"])


def save_env(email: str = None, password: str = None, pin_required: bool = None, pin: str = None,
             hide_credentials: bool = None, remote_password: str = None):
    """Update the managed keys in .env. A None argument leaves that key as-is."""
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH) as f:
            lines = f.readlines()
    managed = {}
    if email is not None:
        managed["MM_EMAIL"] = email
    if password is not None:
        managed["MM_PASSWORD"] = password
    if pin_required is not None:
        managed["UI_PIN_REQUIRED"] = "true" if pin_required else "false"
    if pin is not None:
        managed["UI_PIN"] = pin
    if hide_credentials is not None:
        managed["UI_HIDE_CREDENTIALS"] = "true" if hide_credentials else "false"
    if remote_password is not None:
        managed["UI_REMOTE_PASSWORD"] = remote_password
    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in managed:
            new_lines.append(f"{key}={managed[key]}\n")
            seen.add(key)
        else:
            new_lines.append(line)
    for key, val in managed.items():
        if key not in seen:
            new_lines.append(f"{key}={val}\n")
    with _lock:
        with open(ENV_PATH, "w") as f:
            f.writelines(new_lines)


def get_pin_required() -> bool:
    # A blank PIN can never be required — that would lock everyone out.
    return (get_env_var("UI_PIN_REQUIRED", "false").lower() == "true"
            and bool(get_pin().strip()))


def get_pin() -> str:
    return get_env_var("UI_PIN", "")


def get_remote_password() -> str:
    """Optional password hub users must enter before using this bot remotely.
    Set in .env (UI_REMOTE_PASSWORD) or from the local control panel only."""
    return get_env_var("UI_REMOTE_PASSWORD", "").strip()


def get_hide_credentials() -> bool:
    """When true the UI never shows or writes MM_EMAIL / MM_PASSWORD — they can
    only be viewed and edited in .env. Turning it off is .env-only too."""
    return get_env_var("UI_HIDE_CREDENTIALS", "false").lower() == "true"


def get_or_create_secret_key() -> str:
    key = get_env_var("UI_SECRET_KEY", "")
    if key:
        return key
    import secrets
    key = secrets.token_hex(32)
    save_env_single("UI_SECRET_KEY", key)
    return key


def save_env_single(key: str, value: str):
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH) as f:
            lines = f.readlines()
    found = False
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        k = stripped.split("=", 1)[0].strip()
        if k == key:
            new_lines.append(f"{key}={value}\n")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"{key}={value}\n")
    with _lock:
        with open(ENV_PATH, "w") as f:
            f.writelines(new_lines)


def load():
    if not os.path.exists(CONFIG_PATH):
        save(DEFAULT_CONFIG)
        cfg = dict(DEFAULT_CONFIG)
    else:
        with open(CONFIG_PATH, "r") as f:
            cfg = json.load(f)
    _migrate_case_targets(cfg)
    cfg["credentials"] = _load_env()
    return cfg


def _migrate_case_targets(cfg):
    """Case work Target used to be Whitelist / Not Blacklist; it is now
    All / Friendly / Opps (Not Blacklist becomes All). Rewrite old saved values in place (saved on the
    next settings save)."""
    legacy = {"whitelist": "friendly", "not_blacklist": "all", "not_opps": "all"}
    for career in ("hospital", "engineering"):
        for t in cfg.get("case_work", {}).get(career, {}).get("tasks", []) or []:
            if isinstance(t, dict) and t.get("target") in legacy:
                t["target"] = legacy[t["target"]]
    # Payback used Whitelist Only / Not Blacklist; now Friendly / Not Opps.
    pay = {"whitelist_only": "friendly", "not_blacklist": "not_opps"}
    if cfg.get("payback_mode") in pay:
        cfg["payback_mode"] = pay[cfg["payback_mode"]]
    torch = cfg.get("aggravated_crimes", {}).get("torch", {})
    for k in ("torch_payback_public", "torch_payback_private"):
        if torch.get(k) in pay:
            torch[k] = pay[torch[k]]


def save(cfg):
    # Never write credentials to the JSON file
    safe = {k: v for k, v in cfg.items() if k != "credentials"}
    with _lock:
        with open(CONFIG_PATH, "w") as f:
            json.dump(safe, f, indent=2)


def blind_eye_queue_add(name: str):
    cfg = load()
    q = cfg.get("blind_eye_queue", [])
    q.append(name)
    cfg["blind_eye_queue"] = q
    save(cfg)


def drug_contacts_get() -> list:
    return load().get("drug_contacts", [])


def drug_contacts_set(contacts: list):
    cfg = load()
    cfg["drug_contacts"] = contacts
    save(cfg)


def dealer_contacts_get() -> list:
    """Dealers a drug-house rank supplies (from /income/contacts.asp): [{name, link, deals}]."""
    return load().get("dealer_contacts", [])


def dealer_contacts_set(contacts: list):
    cfg = load()
    cfg["dealer_contacts"] = contacts
    save(cfg)


def blind_eye_queue_peek() -> list[str]:
    return load().get("blind_eye_queue", [])


def blind_eye_queue_remove(name: str):
    cfg = load()
    q = cfg.get("blind_eye_queue", [])
    if name in q:
        q.remove(name)
    cfg["blind_eye_queue"] = q
    save(cfg)

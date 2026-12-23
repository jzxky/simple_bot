"""
panel_schema.py — Settings described as a list of fields, for the owner's
Discord control panel on Player Hub (and anything else that wants to read or
change one setting at a time).

Each field says which tab it belongs to, its label, its kind (bool, choice,
number), the config path it reads and writes, its allowed values and when it
is shown (the same rules the bot's own UI uses to hide rows). The hub draws
whatever comes back, so a new setting only needs a line here.

    describe(tab, cfg, state)            -> {"tab", "title", "fields": [...]}
    apply(tab, changes, cfg, state)      -> (cfg, [change text]) or PanelError

Credentials, the hub connection and the remote password are never listed.
"""

import earn_planner

TABS = {          # in the bot UI's Income tab order
    "earns": "Earns",
    "aggs": "Aggravated Crimes",
    "actions": "Actions",
    "casework": "Case Work",
    "banking": "Banking",
    "jail": "Jail",
    "skills": "Skills",
    "drugs": "Drugs",
    "blackmarket": "Black Market",
    # City tabs (Hospital and Airport are one-off actions, not settings) and Consumables
    "bionics": "Bionics",
    "weapons": "Weapons",
    "drugstore": "Drug Store",
    "gym": "Gym",
    "casino": "Casino",
    "travel": "Travel",
    "consumables": "Consumables",
}

AGG_CRIMES = [("pickpocket", "Pickpocket"), ("mugging", "Mugging"), ("breaking", "Breaking & Entering"),
              ("armed", "Armed Robbery"), ("torch", "Torch Business"), ("hack", "Hack Bank Account")]
AWAY_CRIMES = [c for c in AGG_CRIMES if c[0] != "hack"]
# Energy % for an agg and the minutes it takes, as in the bot's own picker.
ENERGY = [("7.5", 10), ("8.3", 11), ("9.2", 12), ("13.3", 13), ("15.6", 14), ("16.7", 15), ("17.8", 16),
          ("18.9", 17), ("30.0", 18), ("31.7", 19), ("33.3", 20), ("35.0", 21), ("36.7", 22), ("38.3", 23),
          ("53.3", 24), ("55.6", 25), ("57.8", 26), ("60.0", 27), ("62.2", 28), ("64.4", 29), ("100", 30)]
ENERGY_CHOICES = [(v, f"{v}% - {m} mins") for v, m in ENERGY]
PAYBACK = [("everyone", "Everyone"), ("friendly", "Friendly"), ("not_opps", "Not Opps"), ("nobody", "Nobody")]
ACTIONS = [("community_service", "Community Service"), ("fire_duties", "Fire Duties"),
           ("career_training", "Career Training"), ("university", "University Training"),
           ("training_centre", "Training Centre"), ("drug_manufacturing", "Drug Manufacturing"),
           ("dog_trains", "Dog Trains")]
AWAY_ACTIONS = [("", "None"), ("drug_manufacturing", "Drug Manufacturing"),
                ("community_service", "Community Service"), ("dog_trains", "Dog Trains")]
FALLBACK_ACTIONS = AWAY_ACTIONS
# Sub-options per action (the bot UI's ACTION_SUB_MAP).
ACTION_SUBS = {
    "career_training": [("fire", "Fire Department"), ("customs", "Customs"), ("police", "Police")],
    "university": [("", "All"), ("Business", "Business"), ("Science", "Science"), ("Medicine", "Medicine"),
                   ("Engineering", "Engineering"), ("Law", "Law")],
    "training_centre": [("Jui Jitsu", "Jui Jitsu"), ("Muay Thai", "Muay Thai"), ("Karate", "Karate"),
                        ("MMA", "MMA")],
}
AUTOMATION_ACTIONS = {"community_service", "dog_trains", "drug_manufacturing"}
FALLBACK_FOR = {"career_training", "university", "training_centre"}


class PanelError(ValueError):
    """A change that can't be made, with the reason to show."""


def _get(c: dict, path):
    for k in path:
        if not isinstance(c, dict):
            return None
        c = c.get(k)
    return c


def _set(c: dict, path, value):
    for k in path[:-1]:
        c = c.setdefault(k, {})
    c[path[-1]] = value


# ---------------------------------------------------------------------------
# Choices that depend on the character
# ---------------------------------------------------------------------------

def _earn_value(e: dict) -> str:
    if e.get("schedule_value"):
        return e["schedule_value"]
    return "manual:" + str(e["data_earn"]) if e.get("data_earn") not in (None, "") else ""


def _earn_usable(e: dict, manual: bool) -> bool:
    """Same rule as the bot UI's earn picker."""
    if e.get("enabled") is False:
        return False
    if manual:
        if "manual_available" in e:
            return e["manual_available"] is True and bool(_earn_value(e))
        return e.get("available") is True and bool(_earn_value(e))
    return bool(e.get("schedule_value")) and e.get("available") is True


def earn_choices(c: dict, state=None) -> list:
    """Earn picker: usable earns (every earn when Show All Earns is on);
    others are marked "(not available)"."""
    manual = (_get(c, ("earns", "earn_mode")) or "auto") == "manual"
    show_all = bool(_get(c, ("earns", "show_all")))
    out = []
    for e in earn_planner._load_catalog():
        v = _earn_value(e)
        if not v or (v.startswith("manual:") and not manual):
            continue
        usable = _earn_usable(e, manual)
        if not usable and not show_all:
            continue
        out.append((v, (e.get("label") or v) + ("" if usable else " (not available)")))
    return out


def planner_default_choices(c: dict, state=None) -> list:
    out = [("", "None (disable earns)")]
    for e in earn_planner._load_catalog():
        if e.get("schedule_value"):
            out.append((e["schedule_value"], e.get("label") or e["schedule_value"]))
    return out


def _offered(state, attr):
    v = getattr(state, attr, None) if state is not None else None
    return v if isinstance(v, list) else None


def _crimes(options, attr):
    def build(c, state=None):
        offered = _offered(state, attr)
        return [(v, l if offered is None or v in offered else l + " (not available)") for v, l in options]
    return build


def _action_subs(c, state=None):
    return ACTION_SUBS.get(_get(c, ("action", "type")) or "", [])


# ---------------------------------------------------------------------------
# The fields
# ---------------------------------------------------------------------------

def _field(tab, key, label, kind, path, choices=None, cast=None, show=None, lo=None, hi=None, note="",
           group=None, read=None, write=None, pattern=None):
    """`show(c)` or `show(c, state)` hides the field like the bot UI hides its row.
    `group` is the heading it sits under (as in the bot UI; "" for none).
    `pattern` is the regex a "text" field must match.
    `read(c)` / `write(c, value)` replace the plain config path when the value
    lives somewhere odd (e.g. inside a list of case work tasks)."""
    return {"tab": tab, "key": key, "label": label, "kind": kind, "path": path, "choices": choices,
            "cast": cast, "show": show, "min": lo, "max": hi, "note": note, "group": group,
            "read": read, "write": write, "pattern": pattern}


def _primary(c):
    return _get(c, ("aggravated_crimes", "primary", "crime")) or ""


def _action_type(c):
    return _get(c, ("action", "type")) or ""


# --- Case work (shown for the character's career, like the bot UI) ---

CASE_TARGETS = [("all", "All"), ("friendly", "Friendly"), ("opps", "Opps")]
CW_CAREERS = {
    "hospital": {"Nurse", "Doctor", "Surgeon", "Hospital Director"},
    "fire": {"Volunteer Fire Fighter", "Fire Fighter", "Fire Chief"},
    "engineering": {"Mechanic", "Technician", "Engineer", "Chief Engineer"},
    "banking": {"Bank Teller", "Loan Officer", "Bank Manager"},
    "law": {"Lawyer"},
}


def _career(section):
    """Show a case work section only for its careers (all of them while the career isn't known yet)."""
    def show(c, state=None):
        occ = (getattr(state, "occupation", "") or "") if state is not None else ""
        return not occ or occ in CW_CAREERS[section]
    return show


def _tasks(c, section):
    import config as _cfg
    tasks = _get(c, ("case_work", section, "tasks"))
    if not isinstance(tasks, list) or not tasks:
        tasks = _get(_cfg.DEFAULT_CONFIG, ("case_work", section, "tasks")) or []
    return [dict(t) for t in tasks if isinstance(t, dict)]


def _task(section, ttype, attr):
    """read / write for one case work task's Target (all/friendly/opps) or on/off."""
    def read(c):
        t = next((t for t in _tasks(c, section) if t.get("type") == ttype), {})
        if attr == "target":
            import case_targets
            return case_targets.normalize(t.get("target", "all"))
        return bool(t.get("enabled", True))

    def write(c, value):
        tasks = _tasks(c, section)
        t = next((t for t in tasks if t.get("type") == ttype), None)
        if t is None:
            t = {"type": ttype}
            tasks.append(t)
        t[attr] = value
        _set(c, ("case_work", section, "tasks"), tasks)
    return read, write


def _cw_target(section, ttype, label):
    read, write = _task(section, ttype, "target")
    return _field("casework", f"cw_{ttype}_target", label, "choice", None, CASE_TARGETS,
                  show=_career(section), group=GROUP_NAMES[section], read=read, write=write)


def _cw_on(section, ttype, label):
    read, write = _task(section, ttype, "enabled")
    return _field("casework", f"cw_{section}_{ttype}_enabled", label, "bool", None,
                  show=_career(section), group=GROUP_NAMES[section], read=read, write=write)


GROUP_NAMES = {"hospital": "Hospital", "fire": "Fire", "engineering": "Engineering", "banking": "Banking",
               "law": "Law"}


def _has_skill(skill):
    def show(c, state=None):
        have = getattr(state, "available_skills", None) if state is not None else None
        return not have or skill in have          # all shown until the skills page has been read
    return show


JAIL_DUTIES = [("laundry", "Laundry"), ("kitchen", "Kitchen"), ("workshop", "Workshop"),
               ("makeshank", "Make Shank"), ("digtunnel", "Dig Tunnel")]
WARRANT_HANDLING = [("none", "None"), ("failed_no_jail", "Failed – No Jail"),
                    ("failed_incl_jail", "Failed – Incl. Jail"), ("all", "All")]
AUTO_JAIL_TIME = [("off", "Off"), ("respect_change", "Respect Change"), ("always", "Always")]
INVEST_TERMS = [("3,2.25", "3 Hours @ 2.25%"), ("5,3", "5 Hours @ 3.0%"), ("7,3.75", "7 Hours @ 3.75%"),
                ("10,5", "10 Hours @ 5%")]
MIDDLE_DRUGS = [("marijuana", "Marijuana"), ("ecstasy", "Ecstasy"), ("acid", "Acid"), ("speed", "Speed"),
                ("ice", "P / ICE"), ("heroin", "Heroin"), ("cocaine", "Cocaine")]
BIG = 10 ** 12
GYM_ACTIVITIES = [("weights", "Hit the weights"), ("pool", "Do some lengths in the pool"),
                  ("treadmill", "Work the treadmill"), ("spa", "Have a spa/sauna")]
CASINO_ACTIVITIES = [("slots", "Slots"), ("blackjack", "Blackjack")]
TRAVEL_HOMES = [("home_city", "Home City"), ("Auckland", "Auckland"), ("Beirut", "Beirut"), ("Chicago", "Chicago")]
CONSUMABLE_LIMITS = [(v, str(v)) for v in (0, 15, 30, 33, 46, 61, 66, 77, 99, 132, 165)]
CONSUMABLES = [("", "None"), ("marijuana", "Marijuana"), ("cocaine", "Cocaine"), ("ecstasy", "Ecstasy"),
               ("acid", "Acid"), ("speed", "Speed"), ("pice", "P / Ice"), ("heroin", "Heroin")]
AUTOBUY_DRUGS = [("marijuana", "Marijuana"), ("ecstasy", "Ecstasy"), ("acid", "Acid"), ("speed", "Speed"),
                 ("pice", "P/Ice"), ("heroin", "Heroin"), ("cocaine", "Cocaine")]
HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"
MMSS = r"^\d{1,3}:[0-5]\d$"


def _store(tab, section, title):
    """Bionics / Weapons store tabs: the same rows under the store's heading."""
    def f(key, label, kind, attr, **kw):
        return _field(tab, f"{section}_{key}", label, kind, (section, attr), group=title, **kw)
    return [
        f("enabled", f"Enable {'Bionics' if section == 'bionics' else 'Weapons Store'}", "bool", "enabled"),
        # Numbers, not drop-downs: Discord menus hold 25 choices and the UI offers 1-30 minutes.
        f("interval_window", "Check interval — Window (min)", "number", "check_interval_window_minutes",
          cast=int, lo=1, hi=30),
        f("interval_no_window", "Check interval — No window (min)", "number", "check_interval_no_window_minutes",
          cast=int, lo=1, hi=30),
        f("use_time_window", "Check during window only", "bool", "use_time_window"),
        f("window_start", "Window start (HH:MM)", "text", "window_start", pattern=HHMM),
        f("window_end", "Window end (HH:MM)", "text", "window_end", pattern=HHMM),
        f("auto_restock", "Auto-restock detection", "bool", "auto_restock"),
        f("share_restocks_hub", "Share restocks with hub", "bool", "share_restocks_hub",
          read=lambda c: bool(_get(c, (section, "share_restocks_hub")) is not False)),   # on by default
        f("use_hub_restocks", "Use hub restock times", "bool", "use_hub_restocks"),
    ]


FIELDS = [
    # Earns
    _field("earns", "earns_enabled", "Enable Earns", "bool", ("earns", "enabled")),
    _field("earns", "earn_mode", "Earn Mode", "choice", ("earns", "earn_mode"),
           [("auto", "Auto"), ("manual", "Manual")]),
    _field("earns", "earn_show_all", "Show All Earns", "bool", ("earns", "show_all")),
    _field("earns", "earn_type", "Earn", "choice", ("earns", "earn_type"), earn_choices,
           show=lambda c: not _get(c, ("earn_planner", "enabled"))),
    _field("earns", "earn_planner", "Earn Planner", "bool", ("earn_planner", "enabled")),
    _field("earns", "earn_default", "Default earn (planner)", "choice", ("earn_planner", "default_earn"),
           planner_default_choices, show=lambda c: bool(_get(c, ("earn_planner", "enabled"))),
           note="Used when no earn in the planner's queue is available."),
    # Aggravated crimes
    _field("aggs", "crimes_enabled", "Enable Aggravated Crimes", "bool", ("aggravated_crimes", "enabled")),
    _field("aggs", "primary_crime", "Home City", "choice", ("aggravated_crimes", "primary", "crime"),
           _crimes(AGG_CRIMES, "aggs_home")),
    _field("aggs", "primary_threshold", "Energy % (home)", "choice",
           ("aggravated_crimes", "primary", "energy_threshold"), ENERGY_CHOICES, cast=float),
    _field("aggs", "away_crime", "Out of Home City", "choice", ("aggravated_crimes", "away_crime", "crime"),
           _crimes(AWAY_CRIMES, "aggs_away"), show=lambda c: _primary(c) == "hack"),
    _field("aggs", "away_threshold", "Energy % (out of home city)", "choice",
           ("aggravated_crimes", "away_crime", "energy_threshold"), ENERGY_CHOICES, cast=float,
           show=lambda c: _primary(c) == "hack"),
    _field("aggs", "payback_mode", "Payback", "choice", ("payback_mode",), PAYBACK),
    _field("aggs", "fallback_to_away", "Fall back to second option if no hacking targets", "bool",
           ("aggravated_crimes", "fallback_to_away"), show=lambda c: _primary(c) == "hack"),
    _field("aggs", "agg_separate_tab", "Run in separate tab", "bool", ("aggravated_crimes", "separate_tab")),
    _field("aggs", "target_young_only", "Target young chars only", "bool",
           ("aggravated_crimes", "target_young_only")),
    _field("aggs", "young_age_threshold_hours", "Max age (hours)", "number",
           ("aggravated_crimes", "young_age_threshold_hours"), cast=float, lo=1, hi=100000,
           show=lambda c: bool(_get(c, ("aggravated_crimes", "target_young_only")))),
    _field("aggs", "armed_agg_private", "Armed: Agg Private", "bool", ("aggravated_crimes", "armed", "agg_private")),
    _field("aggs", "armed_agg_drug_house", "Armed: Agg Drug House", "bool",
           ("aggravated_crimes", "armed", "agg_drug_house")),
    _field("aggs", "torch_private", "Torch: Torch Private", "bool", ("aggravated_crimes", "torch", "torch_private")),
    _field("aggs", "torch_payback_public", "Torch: Payback Public", "choice",
           ("aggravated_crimes", "torch", "torch_payback_public"), PAYBACK),
    _field("aggs", "torch_payback_private", "Torch: Payback Private", "choice",
           ("aggravated_crimes", "torch", "torch_payback_private"), PAYBACK),
    # Actions
    _field("actions", "action_enabled", "Enable Actions", "bool", ("action", "enabled")),
    _field("actions", "action_type", "Action", "choice", ("action", "type"), ACTIONS),
    _field("actions", "action_sub", "Sub-option", "choice", ("action", "sub_option"), _action_subs,
           show=lambda c: bool(ACTION_SUBS.get(_action_type(c)))),
    _field("actions", "action_fallback", "Fallback action", "choice", ("action", "fallback_action"),
           FALLBACK_ACTIONS, show=lambda c: _action_type(c) in FALLBACK_FOR),
    _field("actions", "career_training_stop_at_14", "Stop career training at 14", "bool",
           ("action", "career_training_stop_at_14"), show=lambda c: _action_type(c) == "career_training"),
    _field("actions", "action_use_automations", "Use Automations queue", "bool", ("action", "use_automations"),
           show=lambda c: _action_type(c) in AUTOMATION_ACTIONS),
    _field("actions", "action_automation_batch", "Automations batch size", "number",
           ("action", "automation_batch"), cast=int, lo=1, hi=100,
           show=lambda c: _action_type(c) in AUTOMATION_ACTIONS and bool(_get(c, ("action", "use_automations")))),
    _field("actions", "away_action_type", "Away action", "choice", ("away_action", "type"), AWAY_ACTIONS),
    # Case Work
    _field("casework", "case_work_enabled", "Enable Case Work", "bool", ("case_work", "enabled"), group=""),
    _field("casework", "hospital_poll_interval", "Poll every (seconds)", "number",
           ("case_work", "hospital", "poll_interval"), cast=int, lo=31, hi=3600, show=_career("hospital"),
           group="Hospital"),
    _cw_target("hospital", "bionics", "Fit Bionics"),
    _cw_target("hospital", "sex_change", "Sex Change"),
    _cw_target("hospital", "flu", "Treat Flu"),
    _cw_target("hospital", "recover", "Recover"),
    _cw_on("hospital", "dna", "DNA Testing"),
    _field("casework", "fire_poll_interval", "Poll every (seconds)", "number",
           ("case_work", "fire", "poll_interval"), cast=int, lo=31, hi=3600, show=_career("fire"), group="Fire"),
    _cw_on("fire", "fires", "Attend Fires"),
    _cw_on("fire", "investigations", "Police Investigations"),
    _cw_on("fire", "inspections", "Building Inspections"),
    _field("casework", "engineering_poll_interval", "Poll every (seconds)", "number",
           ("case_work", "engineering", "poll_interval"), cast=int, lo=31, hi=3600,
           show=_career("engineering"), group="Engineering"),
    _cw_target("engineering", "construct_apartment", "Construct Apartment"),
    _cw_on("engineering", "repair_business", "Repair Business"),
    _cw_target("engineering", "repair_vehicle", "Repair Vehicle"),
    _cw_target("engineering", "construct_vault", "Construct Vault"),
    _field("casework", "law_poll_interval", "Poll defend page every (seconds)", "number",
           ("case_work", "law", "poll_interval"), cast=int, lo=10, hi=3600, show=_career("law"), group="Law"),
    _field("casework", "law_auto_weed", "Auto-Weed", "bool", ("case_work", "law", "auto_weed"),
           show=_career("law"), group="Law"),
    _field("casework", "law_weed_queue_threshold", "Auto-Weed when queue ≥", "number",
           ("case_work", "law", "weed_queue_threshold"), cast=int, lo=1, hi=100, show=_career("law"), group="Law"),
    _field("casework", "law_prioritize_friendly", "Prioritize Friendly Groups", "bool",
           ("case_work", "law", "prioritize_friendly"), show=_career("law"), group="Law"),
    _field("casework", "law_travel_guard", "Travel Guard", "bool", ("case_work", "law", "travel_guard"),
           show=_career("law"), group="Law", note="Don't leave the city while cases remain"),
    _field("casework", "law_auto_travel", "Auto-Travel", "bool", ("case_work", "law", "auto_travel"),
           show=_career("law"), group="Law", note="Travel to cities with pending cases"),
    _field("casework", "banking_poll_interval", "Check for money to launder every (seconds)", "number",
           ("case_work", "banking", "poll_interval"), cast=int, lo=31, hi=3600, show=_career("banking"),
           group="Banking"),
    _field("casework", "banking_auto_weed", "Auto-Weed", "bool", ("banking", "auto_weed"),
           show=_career("banking"), group="Banking"),
    _field("casework", "banking_weed_queue_threshold", "Auto-Weed when queue ≥", "number",
           ("banking", "weed_queue_threshold"), cast=int, lo=1, hi=100, show=_career("banking"), group="Banking"),
    # Banking
    _field("banking", "min_cash_on_hand", "Min Cash on Hand", "number", ("misc", "min_cash_on_hand"),
           cast=int, lo=0, hi=BIG, group="Cash"),
    _field("banking", "banking_auto_invest_enabled", "Auto-Invest", "bool", ("banking", "auto_invest_enabled"),
           group="Investments"),
    _field("banking", "banking_investment_term", "Investment Term", "choice", ("banking", "investment_term"),
           INVEST_TERMS, group="Investments"),
    _field("banking", "banking_invest_amount", "Amount to Invest", "number", ("banking", "invest_amount"),
           cast=int, lo=0, hi=1500000, group="Investments", note="Max 1,500,000 (0 = max available)"),
    _field("banking", "laundering_enabled", "Enable Laundering", "bool", ("laundering", "enabled"),
           group="Laundering"),
    _field("banking", "launder_amount", "Launder Amount", "number", ("laundering", "launder_amount"),
           cast=int, lo=0, hi=BIG, group="Laundering", note="0 = launder max"),
    # Jail
    _field("jail", "jail_enabled", "Enabled", "bool", ("jail", "enabled"), group="General"),
    _field("jail", "jail_duty", "Jail Duties", "choice", ("jail", "duty"), JAIL_DUTIES, group="General"),
    _field("jail", "jail_duty_mode", "Duty Mode", "choice", ("jail", "duty_mode"),
           [("auto", "Auto"), ("manual", "Manual")], group="General"),
    _field("jail", "jail_action", "Jail Action", "choice", ("jail", "action"),
           [("gym", "Gym"), ("stuffing", "Stuffing")], group="General"),
    _field("jail", "jail_use_consumables", "Use Consumables", "bool", ("jail", "use_consumables"),
           group="General"),
    _field("jail", "auto_warrant_handling", "Auto Handling", "choice", ("jail", "auto_warrant_handling"),
           WARRANT_HANDLING, group="Warrants"),
    _field("jail", "auto_jail_time", "Mode", "choice", ("jail", "auto_jail_time"), AUTO_JAIL_TIME,
           group="Auto Jail Time"),
    _field("jail", "use_warrants", "Use Warrants", "bool", ("jail", "use_warrants"), group="Auto Jail Time"),
    # Skills
    _field("skills", "skill_travel_expert_enabled", "Auto Travel Expert", "bool",
           ("skills", "travel_expert", "enabled"), show=_has_skill("skill_jetsetter"), group="Automated"),
    _field("skills", "skill_travel_expert_threshold", "Travel Timer Threshold (minutes)", "number",
           ("skills", "travel_expert", "travel_timer_threshold"), cast=int, lo=0, hi=1440,
           show=_has_skill("skill_jetsetter"), group="Automated"),
    _field("skills", "skill_all_seeing_eye_enabled", "Auto Respect Check", "bool",
           ("skills", "all_seeing_eye", "enabled"), show=_has_skill("skill_allseeingeye"), group="Automated",
           note="Targets come from Player Hub's Respect page"),
    # Drugs
    _field("drugs", "drug_house_allow_travel", "Allow travel while carrying stock", "bool",
           ("drug_house", "allow_travel_with_stock"), group="Drug House"),
    _field("drugs", "middling_enabled", "Enable Middling", "bool", ("middling", "enabled"), group="Drug Middling"),
    _field("drugs", "middling_friendly_only", "!middle: Friendly players only", "bool",
           ("middling", "friendly_only"), group="Drug Middling",
           note="Others get a 'restricted' reply; Run Middle Command in the bot isn't affected"),
    _field("drugs", "middling_max_on_hand", "Max drugs on hand", "number", ("middling", "max_on_hand"),
           cast=int, lo=1, hi=100000, group="Drug Middling"),
    _field("drugs", "middling_accept_timeout_mins", "--all: wait for accept (minutes)", "number",
           ("middling", "accept_timeout_mins"), cast=int, lo=1, hi=1440, group="Drug Middling"),
] + [
    _field("drugs", f"middling_price_{k}", label, "number", ("middling", "prices", k), cast=int, lo=0, hi=BIG,
           group="Accepted Buy Prices (max per unit)")
    for k, label in MIDDLE_DRUGS
] + [
    # Black Market
    _field("blackmarket", "bm_check_enabled", "Check prices and share them with Player Hub", "bool",
           ("black_market", "check_enabled"), group="Black Market"),
    _field("blackmarket", "bm_check_interval_min", "Check every (minutes)", "number",
           ("black_market", "check_interval_min"), cast=int, lo=1, hi=240, group="Black Market"),
    _field("blackmarket", "bm_trading_enabled", "Trade before and after travel", "bool",
           ("black_market", "trading_enabled"), group="Black Market"),
    _field("blackmarket", "bm_min_profit_pct", "Minimum profit (%)", "number", ("black_market", "min_profit_pct"),
           cast=float, lo=0, hi=1000, group="Black Market"),
    _field("blackmarket", "bm_max_data_age_min", "Trust prices up to (minutes old)", "number",
           ("black_market", "max_data_age_min"), cast=int, lo=1, hi=1440, group="Black Market"),
    _field("blackmarket", "bm_max_spend", "Most to spend per trip ($, 0 = no cap)", "number",
           ("black_market", "max_spend"), cast=int, lo=0, hi=BIG, group="Black Market"),
    _field("blackmarket", "bm_keep_cash", "Always keep cash ($)", "number", ("black_market", "keep_cash"),
           cast=int, lo=0, hi=BIG, group="Black Market"),
] + _store("bionics", "bionics", "Bionics Store (Chicago)") + _store("weapons", "weapon_store", "Weapons Store (Auckland)") + [
    # Drug Store
    _field("drugstore", "drug_store_enabled", "Enable Drug Store", "bool", ("drug_store", "enabled"),
           group="Drug Store (Auckland)"),
    _field("drugstore", "drug_store_interval_minutes", "Check interval (minutes)", "number",
           ("drug_store", "check_interval_minutes"), cast=int, lo=0, hi=59, group="Drug Store (Auckland)"),
    _field("drugstore", "drug_store_interval_seconds", "Check interval (seconds)", "number",
           ("drug_store", "check_interval_seconds"), cast=int, lo=0, hi=59, group="Drug Store (Auckland)",
           note="At least 5 seconds when minutes is 0"),
    # Gym
    _field("gym", "gym_enabled", "Enable Gym", "bool", ("gym", "enabled"), group="Gym"),
    _field("gym", "gym_activity", "Activity", "choice", ("gym", "activity"), GYM_ACTIVITIES, group="Gym"),
    _field("gym", "gym_auto_travel", "Auto-Travel to Chicago", "bool", ("gym", "auto_travel"), group="Gym"),
    # Casino
    _field("casino", "casino_enabled", "Enable Casino", "bool", ("casino", "enabled"), group="Casino (Beirut)"),
    _field("casino", "casino_activity", "Activity", "choice", ("casino", "activity"), CASINO_ACTIVITIES,
           group="Casino (Beirut)"),
    _field("casino", "casino_bet_amount", "Bet Amount", "number", ("casino", "bet_amount"), cast=int,
           lo=100, hi=99999, group="Casino (Beirut)"),
    _field("casino", "casino_auto_travel", "Auto-Travel to Beirut", "bool", ("casino", "auto_travel"),
           group="Casino (Beirut)"),
    # Travel
    _field("travel", "travel_halt_all", "Stop the bot from travelling", "bool", ("travel", "halt_all"),
           group="Halt All Travel"),
    _field("travel", "travel_ignore_closed", "Travel to closed cities anyway", "bool", ("travel", "ignore_closed"),
           group="City Lockdown"),
    _field("travel", "smart_travel_enabled", "Enabled", "bool", ("smart_travel", "enabled"),
           group="Auto-Travel Home / Smart Travel"),
    _field("travel", "smart_travel_home", "Home", "choice", ("smart_travel", "home"), TRAVEL_HOMES,
           group="Auto-Travel Home / Smart Travel"),
    # Consumables
    _field("consumables", "smart_consumables", "Smart Consumables", "bool", ("consumables", "smart_consumables"),
           group="General"),
    _field("consumables", "auto_detect_consumable_limit", "Auto Detect Consumable Limit", "bool",
           ("consumables", "auto_detect_consumable_limit"), group="General",
           show=lambda c: bool(_get(c, ("character_history", "enabled"))), note="Needs Character History"),
    _field("consumables", "consumable_limit", "Daily Limit", "choice", ("consumables", "consumable_limit"),
           CONSUMABLE_LIMITS, cast=int, group="General"),
    _field("consumables", "consumable_buffer", "Buffer", "number", ("consumables", "buffer"), cast=int,
           lo=0, hi=1000, group="General"),
    _field("consumables", "auto_consume", "Enabled", "bool", ("consumables", "auto_consume"), group="Auto-Consume"),
    _field("consumables", "auto_consumable", "Consumable", "choice", ("consumables", "auto_consumable"),
           CONSUMABLES, group="Auto-Consume"),
    _field("consumables", "consume_timer_limit", "Timer Limit (mm:ss)", "text", ("consumables", "timer_limit"),
           pattern=MMSS, group="Auto-Consume"),
    _field("consumables", "autobuy_enabled", "Enabled", "bool", ("autobuy", "enabled"), group="Autobuy",
           note="Accept or decline Drug Trade Offers by the limits below"),
] + [
    _field("consumables", f"autobuy_{what}_{k}", f"{label} {title}", "number",
           ("autobuy", "drugs", k, attr), cast=int, lo=0, hi=BIG, group="Autobuy")
    for k, label in AUTOBUY_DRUGS
    for what, attr, title in (("price", "max_price", "max price"), ("qty", "max_qty", "max qty to hold"))
]
_BY_KEY = {f["key"]: f for f in FIELDS}


def _choices(f, c, state):
    ch = f["choices"]
    return list(ch(c, state) if callable(ch) else (ch or []))


def _same(f, a, b) -> bool:
    if f["cast"] is float:
        try:
            return float(a) == float(b)
        except (TypeError, ValueError):
            return False
    return str(a if a is not None else "") == str(b if b is not None else "")


def _shown(f, c, state=None) -> bool:
    if f["show"] is None:
        return True
    if f["show"].__code__.co_argcount >= 2:
        return bool(f["show"](c, state))
    return bool(f["show"](c))


def _read(f, c):
    """The field's value; the bot's default when the config doesn't have it yet."""
    if f["read"]:
        return f["read"](c)
    value = _get(c, f["path"])
    if value is None:
        import config as _cfg
        value = _get(_cfg.DEFAULT_CONFIG, f["path"])
    return value


def _write(f, c, value):
    if f["write"]:
        f["write"](c, value)
    else:
        _set(c, f["path"], value)


def _value_label(f, c, state, value) -> str:
    if f["kind"] == "bool":
        return "On" if value else "Off"
    if f["kind"] == "choice":
        for v, l in _choices(f, c, state):
            if _same(f, v, value):
                return l
        return str(value) if value not in (None, "") else "None"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10000:
        return f"{value:,}"
    return str(value)


def describe_field(f, c, state=None) -> dict:
    value = _read(f, c)
    out = {"key": f["key"], "label": f["label"], "kind": f["kind"],
           "value": value, "display": _value_label(f, c, state, value)}
    if f["group"] is not None:
        out["group"] = f["group"]
    if f["kind"] == "choice":
        out["choices"] = [{"value": v, "label": l, "selected": _same(f, v, value)}
                          for v, l in _choices(f, c, state)]
        if value not in (None, "") and not any(ch["selected"] for ch in out["choices"]):
            # Kept as it is (e.g. an earn the character can't do now).
            out["choices"].insert(0, {"value": value, "label": f"{value} (current)", "selected": True})
    if f["kind"] == "number":
        out["min"], out["max"] = f["min"], f["max"]
    if f["note"]:
        out["note"] = f["note"]
    if f["key"] == "action_type":
        # So a quick command can offer the sub-options of the action it's switching to.
        out["sub_options"] = {t: [{"value": v, "label": l} for v, l in subs] for t, subs in ACTION_SUBS.items()}
    return out


def describe(tab: str, c: dict, state=None) -> dict:
    if tab not in TABS:
        raise PanelError(f"Unknown settings tab: {tab}")
    return {"tab": tab, "title": TABS[tab],
            "fields": [describe_field(f, c, state) for f in FIELDS if f["tab"] == tab and _shown(f, c, state)]}


def _coerce(f, c, state, raw):
    """The value to store, or PanelError."""
    kind = f["kind"]
    if kind == "bool":
        if isinstance(raw, str):
            if raw.lower() in ("true", "on", "1", "yes"):
                return True
            if raw.lower() in ("false", "off", "0", "no"):
                return False
            raise PanelError(f"{f['label']} must be on or off.")
        return bool(raw)
    if kind == "text":
        import re
        v = str(raw if raw is not None else "").strip()
        if f["pattern"] and not re.match(f["pattern"], v):
            raise PanelError(f"{f['label']}: {v or 'that'} isn't the right format.")
        return v
    if kind == "number":
        try:
            v = (f["cast"] or float)(float(str(raw).replace(",", "").strip()))
        except (TypeError, ValueError):
            raise PanelError(f"{f['label']} must be a number.")
        if (f["min"] is not None and v < f["min"]) or (f["max"] is not None and v > f["max"]):
            raise PanelError(f"{f['label']} must be between {f['min']} and {f['max']}.")
        return v
    # choice
    raw = "" if raw is None else str(raw)
    if f["key"] == "earn_type" and raw.startswith("manual:") and (_get(c, ("earns", "earn_mode")) or "auto") != "manual":
        raise PanelError("That earn can only be used in Manual earn mode.")
    choices = _choices(f, c, state)
    match = next((v for v, _ in choices if _same(f, v, raw)), None)
    if match is None:
        # Also accept the label ("Hack Bank Account", "Pickpocket").
        match = next((v for v, l in choices if l.lower().split(" (not available)")[0] == raw.lower()), None)
    if match is None:
        raise PanelError(f"{raw or 'That'} isn't a choice for {f['label']}.")
    if f["key"] in ("primary_crime", "away_crime"):
        label = dict(choices)[match]
        if label.endswith("(not available)"):
            raise PanelError(f"{label.replace(' (not available)', '')} isn't offered to your character "
                             f"{'in its home city' if f['key'] == 'primary_crime' else 'out of its home city'} right now.")
    return f["cast"](match) if f["cast"] else match


def _after(key, c, before):
    """Knock-on changes the bot's own UI makes when this setting changes."""
    if key in ("drug_store_interval_minutes", "drug_store_interval_seconds"):
        # The drug store tab polls no faster than every 5 seconds (same as the bot UI's save).
        if not _get(c, ("drug_store", "check_interval_minutes")) and (_get(c, ("drug_store", "check_interval_seconds")) or 0) < 5:
            _set(c, ("drug_store", "check_interval_seconds"), 5)
    if key == "action_type":
        subs = ACTION_SUBS.get(_action_type(c), [])
        if subs and _get(c, ("action", "sub_option")) not in [v for v, _ in subs]:
            _set(c, ("action", "sub_option"), subs[0][0])
        elif not subs:
            _set(c, ("action", "sub_option"), "")
    if key == "action_enabled":
        # The away action runs only while actions are on (the UI keeps them together).
        _set(c, ("away_action", "enabled"), bool(_get(c, ("action", "enabled"))))
    if key == "away_action_type":
        _set(c, ("away_action", "enabled"), bool(_get(c, ("action", "enabled"))))
    if key == "earn_mode" and before != "manual" and _get(c, ("earns", "earn_mode")) == "manual":
        # Switching to Manual empties the game's earn queue: the planner's
        # queued final batches are gone (same as the bot UI's save).
        if _get(c, ("earn_planner", "done")):
            c["earn_planner"]["done"] = {}


def apply(tab: str, changes: dict, c: dict, state=None):
    """Set one or more fields of `tab` on config `c` (changed in place).
    Returns [(field key, old display, new display)] for what changed."""
    if tab not in TABS:
        raise PanelError(f"Unknown settings tab: {tab}")
    if not isinstance(changes, dict) or not changes:
        raise PanelError("Nothing to change.")
    done = []
    for key, raw in changes.items():
        f = _BY_KEY.get(key)
        if f is None or f["tab"] != tab:
            raise PanelError(f"Unknown setting: {key}")
        value = _coerce(f, c, state, raw)
        before = _read(f, c)
        old = _value_label(f, c, state, before)
        _write(f, c, value)
        _after(key, c, before)
        new = _value_label(f, c, state, value)
        if not _same(f, before, value):
            # "Enabled" means little in a change note without its heading.
            label = f["group"] if f["label"] == "Enabled" and f["group"] else f["label"]
            done.append((label, old, new))
    return done


def describe_changes(done) -> str:
    return "; ".join(f"{label}: {old} → {new}" for label, old, new in done)


# ---------------------------------------------------------------------------
# Name lists (Discord /prioritylaw, /friendly, /opps)
# ---------------------------------------------------------------------------

LISTS = {
    "prioritylaw": "Priority Targets",
    "friendly": "Friendlies",
    "opps": "Opps",
}
WAR_SIDES = {"friendly": "friendlies", "opps": "opps"}


def _hub_lists(c) -> bool:
    """War lists come from Player Hub (War Mode in server mode): local edits don't count."""
    wm, sc = c.get("war_mode", {}), c.get("sync", {})
    return bool(wm.get("mode") == "server" and sc.get("enabled") and sc.get("server_url") and sc.get("api_key"))


def _player_name(name: str) -> str:
    """The player's name as the player database spells it, or PanelError."""
    import player_db
    name = (name or "").strip()
    if not name:
        raise PanelError("Name a player.")
    match = next((u for u in player_db.get_usernames() if u.lower() == name.lower()), None)
    if match is None:
        raise PanelError(f"{name} isn't in the player database.")
    return match


def list_names(which: str, c: dict) -> dict:
    if which not in LISTS:
        raise PanelError(f"Unknown list: {which}")
    out = {"list": which, "title": LISTS[which], "editable": True, "note": ""}
    if which == "prioritylaw":
        out["names"] = list(_get(c, ("case_work", "law", "priority_targets")) or [])
    else:
        import war_mode
        side = WAR_SIDES[which]
        out["names"] = [n for s, n in war_mode.all_names() if s == side]
        if _hub_lists(c):
            out["editable"] = False
            out["note"] = ("War Mode gets its Friendlies and Opps from Player Hub, so change them on the "
                           "hub's War page.")
    return out


def change_list(which: str, add: str, remove: str, c: dict) -> str:
    """Add or remove one name. Changes `c` in place for prioritylaw (save it);
    the war lists save themselves. Returns what changed."""
    info = list_names(which, c)
    if not info["editable"]:
        raise PanelError(info["note"])
    title = info["title"]
    if which == "prioritylaw":
        names = info["names"]
        if add:
            name = _player_name(add)
            if any(n.lower() == name.lower() for n in names):
                raise PanelError(f"{name} is already on {title}.")
            _set(c, ("case_work", "law", "priority_targets"), names + [name])
            return f"Added {name} to {title}"
        match = next((n for n in names if n.lower() == (remove or "").strip().lower()), None)
        if match is None:
            raise PanelError(f"{(remove or '').strip() or 'That name'} isn't on {title}.")
        _set(c, ("case_work", "law", "priority_targets"), [n for n in names if n != match])
        return f"Removed {match} from {title}"
    import war_mode
    side = WAR_SIDES[which]
    if add:
        ok, msg = war_mode.add_name(_player_name(add), side)
        if not ok:
            raise PanelError(msg)
        return f"Added {_player_name(add)} to {title}"
    match = next((n for n in info["names"] if n.lower() == (remove or "").strip().lower()), None)
    if match is None:
        raise PanelError(f"{(remove or '').strip() or 'That name'} isn't on {title}.")
    war_mode.remove_name(match, side)
    return f"Removed {match} from {title}"

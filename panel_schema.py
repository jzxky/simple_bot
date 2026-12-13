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

TABS = {
    "earns": "Earns",
    "aggs": "Aggravated Crimes",
    "actions": "Actions",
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

def _field(tab, key, label, kind, path, choices=None, cast=None, show=None, lo=None, hi=None, note=""):
    return {"tab": tab, "key": key, "label": label, "kind": kind, "path": path, "choices": choices,
            "cast": cast, "show": show, "min": lo, "max": hi, "note": note}


def _primary(c):
    return _get(c, ("aggravated_crimes", "primary", "crime")) or ""


def _action_type(c):
    return _get(c, ("action", "type")) or ""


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


def _shown(f, c) -> bool:
    return f["show"] is None or bool(f["show"](c))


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
    return str(value)


def describe_field(f, c, state=None) -> dict:
    value = _get(c, f["path"])
    out = {"key": f["key"], "label": f["label"], "kind": f["kind"],
           "value": value, "display": _value_label(f, c, state, value)}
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
            "fields": [describe_field(f, c, state) for f in FIELDS if f["tab"] == tab and _shown(f, c)]}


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
        before = _get(c, f["path"])
        old = _value_label(f, c, state, before)
        _set(c, f["path"], value)
        _after(key, c, before)
        new = _value_label(f, c, state, value)
        if not _same(f, before, value):
            done.append((f["label"], old, new))
    return done


def describe_changes(done) -> str:
    return "; ".join(f"{label}: {old} → {new}" for label, old, new in done)

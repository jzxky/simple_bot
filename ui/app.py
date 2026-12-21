"""
Flask web UI for bot configuration and control.
"""

import re
import sys
import os
import subprocess
if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from flask import Flask, render_template, request, jsonify, abort, send_file, session, redirect, url_for, g
import config as cfg
import bot
import paths
import players as pl
import character_history as ch
import action_log
import consumable_limit_detector as cld
import trait_requirements as tr
import notifications_store
import remote_control
import event_consumables as _ec_mod
from tasks import hospital as _hospital
from tasks import journal as _journal
from state import is_gangster as _is_gangster
import pathlib

_APP_VERSION = pathlib.Path(os.path.dirname(os.path.dirname(__file__)), "VERSION").read_text().strip()

NOTIFICATION_EVENTS = [
    ("bionics_in_stock",       "Bionics in stock"),
    ("bionics_purchased",      "Bionic purchased"),
    ("bionics_restock",        "Bionics restock detected"),
    ("weapon_store_in_stock",  "Weapon store in stock"),
    ("weapon_store_purchased", "Weapon store purchased"),
    ("weapon_store_restock",   "Weapon store restock detected"),
    ("drug_store_in_stock",    "Drug store in stock"),
    ("drug_store_purchased",   "Drug store purchased"),
    ("drug_store_restock",     "Drug store restock detected"),
    ("promotion_success",   "Rank promotion"),
    ("auto_promo",          "Auto-promotion triggered"),
    ("promo_forum_post",    "Top job forum post"),
    ("session_expired",     "Session expired"),
    ("jailed",              "Went to jail"),
    ("targets_exhausted",   "Crime targets exhausted"),
    ("mhs_protected",       "MHS Protection Attempt"),
    ("protection_dropped",  "Protection dropped (now vulnerable)"),
    ("lawyer_quit",         "Personal lawyer quit (and who was hired)"),
    ("warrants_outstanding", "Outstanding warrants (travel blocked)"),
    ("drug_stock_travel_block", "Carrying drug house stock (travel blocked)"),
    ("agg_not_available",   "Agg crime not available"),
    ("agg_missing_item",    "Agg crime needs an item or weapon (switched to pickpocket)"),
    ("dog_trains_unavailable", "Dog trains unavailable"),
    ("no_available_earns",  "No available earns (earn planner)"),
    ("earn_crime_blocked",  "Earns blocked by high city crime"),
    ("discord_change",      "Changed from Discord"),
    ("bank_hacked",         "Bank account hacked"),
]

# Settings layout for the notification toggles: a stores grid plus folding
# groups. Any event not listed here lands in an "Other" group automatically.
NOTIFICATION_STORES = [("Bionics", "bionics"), ("Weapons", "weapon_store"), ("Drugs", "drug_store")]
NOTIFICATION_STORE_KINDS = [("In stock", "in_stock"), ("Bought", "purchased"), ("Restock", "restock")]
NOTIFICATION_GROUPS = [
    ("Career",         ["promotion_success", "auto_promo", "promo_forum_post"]),
    ("Account & jail", ["session_expired", "jailed", "warrants_outstanding", "mhs_protected", "protection_dropped", "lawyer_quit", "discord_change", "bank_hacked"]),
    ("Crimes & earns", ["targets_exhausted", "agg_not_available", "agg_missing_item", "dog_trains_unavailable", "no_available_earns", "earn_crime_blocked"]),
]


def _notification_layout():
    labels = dict(NOTIFICATION_EVENTS)
    store_slugs = {f"{k}_{s}" for _, k in NOTIFICATION_STORES for _, s in NOTIFICATION_STORE_KINDS}
    grouped = {slug for _, slugs in NOTIFICATION_GROUPS for slug in slugs} | store_slugs
    groups = [(title, [(s, labels[s]) for s in slugs if s in labels]) for title, slugs in NOTIFICATION_GROUPS]
    other = [(s, l) for s, l in NOTIFICATION_EVENTS if s not in grouped]
    if other:
        groups.append(("Other", other))
    return {"stores": NOTIFICATION_STORES, "kinds": NOTIFICATION_STORE_KINDS,
            "groups": [g for g in groups if g[1]]}


def _effective_consumable_limit():
    c = cfg.load()
    cons = c.get("consumables", {})
    if cons.get("auto_detect_consumable_limit", False):
        rank = bot.state.rank if bot.state else ""
        result = cld.detect(rank)
        if result.get("limit") is not None:
            return result["limit"]
    return int(cons.get("consumable_limit", 33))


_ui_root = os.path.join(paths.resource_dir(), "ui")
app = Flask(__name__,
            template_folder=os.path.join(_ui_root, "templates"),
            static_folder=os.path.join(_ui_root, "static"))
app.secret_key = cfg.get_or_create_secret_key()


def _is_remote() -> bool:
    """This request was relayed from Player Hub (see remote_control.py)."""
    return bool(request.environ.get(remote_control.REMOTE_ENVIRON_KEY))


def _is_discord() -> bool:
    """This request came from the bot owner's Discord, through Player Hub."""
    return _is_remote() and request.environ.get(remote_control.REMOTE_VIA_ENVIRON_KEY) == "discord"


# What the owner can do from Discord, and how each shows in the bot's
# "Changed from Discord" notification. Anything else is refused.
DISCORD_ROUTES = {
    ("POST", "/start"): "Bot started",
    ("POST", "/stop"): "Bot stopped",
    ("POST", "/pause"): "Bot paused",
    ("POST", "/resume"): "Bot resumed",
    # /update on Discord: the same steps as the Update button on the hub's Remote page.
    ("GET", "/check_update"): "",
    ("POST", "/apply_update"): "Update installed",
    ("POST", "/restart"): "Bot restarted",
}
# Settings pages and quick commands (panel_schema.py); their notification
# text says what changed.
DISCORD_PREFIXES = (("GET", "/api/panel/"), ("POST", "/api/panel/"))


def _discord_allowed_route() -> bool:
    if (request.method, request.path) in DISCORD_ROUTES:
        return True
    return any(request.method == m and request.path.startswith(p) for m, p in DISCORD_PREFIXES)


def _discord_gate():
    """None when a Discord request may go ahead, else the refusal."""
    if not cfg.load().get("remote", {}).get("allow_discord", False):
        return jsonify({"error": "Discord control is off on this bot. Turn on \"Allow Discord control\" "
                                 "in the bot's own settings (Players & Hub)."}), 403
    if not _discord_allowed_route():
        return jsonify({"error": "That can't be done from Discord."}), 403
    return None


def _local_only():
    return jsonify({"error": "This can only be changed on the bot's own computer, not through Player Hub."}), 403


def _remote_unlock_key():
    return remote_control.unlock_key(request.environ.get(remote_control.REMOTE_ENVIRON_KEY, ""),
                                     request.environ.get(remote_control.REMOTE_SID_ENVIRON_KEY, ""))


@app.before_request
def require_pin():
    # Hub users were already signed in and approved on the hub; the local PIN
    # doesn't apply to them, the optional remote password does.
    if _is_discord():
        # The hub checked the Discord account is linked to the bot's owner;
        # the remote password is for people opening the bot's pages.
        return _discord_gate()
    if _is_remote():
        if not cfg.get_remote_password() or request.endpoint in ("remote_login", "static", "pwa_manifest"):
            return
        if remote_control.is_unlocked(_remote_unlock_key()):
            return
        if request.method != "GET" or request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "Enter the remote password first."}), 401
        return redirect(url_for("remote_login"))
    if not cfg.get_pin_required():
        return
    if request.endpoint in ("login", "static", "pwa_manifest", "pwa_service_worker"):
        return
    if request.path == "/war" or request.path.startswith("/api/war/"):
        if cfg.load().get("war_mode", {}).get("skip_pin", False):
            return
    if not session.get("authenticated"):
        return redirect(url_for("login"))


@app.after_request
def _notify_discord_change(resp):
    """Every change made from Discord shows up as a bot notification, so a
    change the owner didn't make is noticed."""
    if resp.status_code < 400 and request.method == "POST" and _is_discord():
        label = g.get("discord_change") or DISCORD_ROUTES.get((request.method, request.path))
        if label and cfg.load().get("notifications", {}).get("discord_change", True):
            who = request.environ.get(remote_control.REMOTE_ENVIRON_KEY) or "hub"
            try:
                bot.state.push_notification("discord_change", f"{label} from Discord ({who})")
            except Exception:
                pass
    return resp


@app.context_processor
def _pwa_context():
    return {"pwa_remote": _is_remote()}


# Installable app (PWA). The manifest and service worker are served from the
# site root so the app's scope covers every page. Browsers fetch them without
# the PIN cookie, so they skip the PIN check (neither holds any data).
@app.route("/manifest.webmanifest")
def pwa_manifest():
    r = app.send_static_file("manifest.webmanifest")
    r.headers["Content-Type"] = "application/manifest+json"
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.route("/sw.js")
def pwa_service_worker():
    r = app.send_static_file("sw.js")
    r.headers["Content-Type"] = "application/javascript"
    r.headers["Cache-Control"] = "no-cache"
    r.headers["Service-Worker-Allowed"] = "/"
    return r


@app.route("/login", methods=["GET", "POST"])
def login():
    if not cfg.get_pin_required():
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if request.form.get("pin") == cfg.get_pin():
            session["authenticated"] = True
            return redirect(url_for("index"))
        error = "Incorrect PIN"
    return render_template("login.html", error=error)


@app.route("/remote-login", methods=["GET", "POST"])
def remote_login():
    """Remote password prompt for hub users (see remote_control.py)."""
    if not _is_remote() or not cfg.get_remote_password():
        return redirect(url_for("index"))
    user = request.environ.get(remote_control.REMOTE_ENVIRON_KEY, "")
    error = None
    if request.method == "POST":
        wait = remote_control.locked_out(user)
        if not wait and remote_control.try_unlock(user, _remote_unlock_key(),
                                                  request.form.get("pin", ""), cfg.get_remote_password()):
            return redirect(url_for("index"))
        wait = remote_control.locked_out(user)
        error = f"Too many attempts. Try again in {max(1, wait // 60)} min." if wait else "Incorrect password"
    return render_template("login.html", error=error, heading="Enter remote password",
                           placeholder="Remote password", action="/remote-login")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# First-run setup overlay
# ---------------------------------------------------------------------------

_setup_completed = False

SETUP_ACTIONS = [
    ("community_service", "Community Service"),
    ("fire_duties", "Fire Duties"),
    ("career_training", "Career Training"),
    ("university", "University Training"),
    ("training_centre", "Training Centre"),
    ("drug_manufacturing", "Drug Manufacturing"),
    ("dog_trains", "Dog Trains"),
]
SETUP_FALLBACKS = [
    ("", "Nothing (stop actions)"),
    ("community_service", "Community Service"),
    ("drug_manufacturing", "Drug Manufacturing"),
    ("dog_trains", "Dog Trains"),
]
SETUP_CRIMES = [
    ("pickpocket", "Pickpocket"), ("mugging", "Mugging"), ("breaking", "Breaking & Entering"),
    ("armed", "Armed Robbery"), ("torch", "Torch Business"), ("hack", "Hack Bank Account"),
]
SETUP_GYM = [("weights", "Hit the weights"), ("pool", "Do some lengths in the pool"),
             ("treadmill", "Work the treadmill"), ("spa", "Have a spa/sauna")]
SETUP_CASINO = [("slots", "Slots"), ("blackjack", "Blackjack")]


def _needs_setup() -> bool:
    """First run: no game credentials in .env, or config.json didn't exist
    when the bot launched (and the setup form hasn't been completed since)."""
    if not cfg.credentials_present():
        return True
    return not cfg.CONFIG_EXISTED_AT_START and not _setup_completed


def _earn_catalog_grouped() -> list:
    """[(category, [(schedule_value, label), ...]), ...] for the setup earn list."""
    import json
    catalog = []
    for path in (paths.earn_catalog_path(), os.path.join(paths.resource_dir(), "available_earns.json")):
        try:
            with open(path, encoding="utf-8") as f:
                catalog = json.load(f)
            if catalog:
                break
        except Exception:
            continue
    groups = {}
    for e in catalog:
        if e.get("schedule_value") and e.get("label"):
            groups.setdefault(e.get("category") or "Other", []).append((e["schedule_value"], e["label"]))
    return list(groups.items()) or [("Hospital", [("surgeon", "Surgeon at local hospital")])]


def _setup_prefill(c: dict, remote: bool = False) -> dict:
    """Values the setup form starts with. A brand-new install gets earns and
    actions on and everything else off; if config.json already existed (only
    the credentials are missing) the current settings are shown."""
    creds = cfg._load_env()
    # Hidden credentials that are already in .env stay out of the form; if
    # they're missing the form still has to collect them.
    creds_locked = cfg.get_hide_credentials() and cfg.credentials_present()
    if creds_locked or remote:
        creds = {"email": "", "password": ""}
    fresh = not cfg.CONFIG_EXISTED_AT_START
    agg = c.get("aggravated_crimes", {})
    action = c.get("action", {})
    gym, casino = c.get("gym", {}), c.get("casino", {})
    return {
        "email": creds["email"],
        "password": creds["password"],
        "creds_locked": creds_locked,
        "earns_enabled": True if fresh else c.get("earns", {}).get("enabled", True),
        "earn_type": c.get("earns", {}).get("earn_type", "surgeon"),
        "action_enabled": True if fresh else action.get("enabled", True),
        "action_type": action.get("type", "community_service"),
        "action_sub": action.get("sub_option", ""),
        "action_fallback": action.get("fallback_action", "") if not fresh else "community_service",
        "agg_enabled": False if fresh else agg.get("enabled", False),
        "agg_crime": agg.get("primary", {}).get("crime", "hack"),
        "agg_threshold": int(agg.get("primary", {}).get("energy_threshold", 60)),
        "away_crime": agg.get("away_crime", {}).get("crime", "pickpocket"),
        "case_work_enabled": False if fresh else c.get("case_work", {}).get("enabled", False),
        "gym_enabled": False if fresh else gym.get("enabled", False),
        "gym_activity": gym.get("activity", "weights"),
        "gym_auto_travel": gym.get("auto_travel", False),
        "casino_enabled": False if fresh else casino.get("enabled", False),
        "casino_activity": casino.get("activity", "slots"),
        "casino_bet_amount": int(casino.get("bet_amount", 100)),
        "casino_auto_travel": casino.get("auto_travel", False),
    }


def _apply_setup(c: dict, data: dict) -> dict:
    """Write the setup form's choices onto config dict `c` (credentials are
    handled separately — they never go into config.json)."""
    valid = lambda v, opts, default: v if v in [o[0] for o in opts] else default

    earns = c.setdefault("earns", {})
    earns["enabled"] = bool(data.get("earns_enabled"))
    if data.get("earn_type"):
        earns["earn_type"] = str(data["earn_type"])
    earns["earn_mode"] = "auto"

    action = c.setdefault("action", {})
    action["enabled"] = bool(data.get("action_enabled"))
    action["type"] = valid(data.get("action_type"), SETUP_ACTIONS, "community_service")
    action["sub_option"] = str(data.get("action_sub") or "")
    action["fallback_action"] = valid(data.get("action_fallback", ""), SETUP_FALLBACKS, "")
    c.setdefault("away_action", {})["enabled"] = False

    agg = c.setdefault("aggravated_crimes", {})
    agg["enabled"] = bool(data.get("agg_enabled"))
    agg.setdefault("primary", {})["crime"] = valid(data.get("agg_crime"), SETUP_CRIMES, "hack")
    try:
        threshold = float(data.get("agg_threshold", 60))
    except (TypeError, ValueError):
        threshold = 60.0
    agg["primary"]["energy_threshold"] = max(1.0, min(100.0, threshold))
    agg.setdefault("away_crime", {})["crime"] = valid(data.get("away_crime"), SETUP_CRIMES[:5], "pickpocket")

    c.setdefault("case_work", {})["enabled"] = bool(data.get("case_work_enabled"))

    gym = c.setdefault("gym", {})
    gym["enabled"] = bool(data.get("gym_enabled"))
    gym["activity"] = valid(data.get("gym_activity"), SETUP_GYM, "weights")
    gym["auto_travel"] = bool(data.get("gym_auto_travel"))

    casino = c.setdefault("casino", {})
    casino["enabled"] = bool(data.get("casino_enabled"))
    casino["activity"] = valid(data.get("casino_activity"), SETUP_CASINO, "slots")
    try:
        bet = int(data.get("casino_bet_amount", 100) or 100)
    except (TypeError, ValueError):
        bet = 100
    casino["bet_amount"] = max(100, min(99999, bet))
    casino["auto_travel"] = bool(data.get("casino_auto_travel"))
    return c


@app.route("/setup", methods=["POST"])
def setup():
    global _setup_completed
    import settings_rev
    data = request.get_json(silent=True) or {}
    if _is_remote() and not cfg.credentials_present():
        return jsonify({"error": "Enter the game email and password on the bot's own computer."}), 403
    if not _is_remote() and not (cfg.get_hide_credentials() and cfg.credentials_present()):
        email = str(data.get("email", "")).strip()
        password = str(data.get("password", ""))
        if not email or not password:
            return jsonify({"error": "Email and password are required."}), 400
        if any(ch in email + password for ch in "\r\n"):
            return jsonify({"error": "Email and password can't contain line breaks."}), 400
        cfg.save_env(email, password)

    c = cfg.load()
    c.pop("credentials", None)
    cfg.save(_apply_setup(c, data))
    _setup_completed = True
    settings_rev.bump()

    if bot.is_running():
        bot.request_reload()
    elif data.get("start_now"):
        bot.start()
    return jsonify({"ok": True})


@app.route("/")
def index():
    c = cfg.load()
    needs_setup = _needs_setup()
    remote = _is_remote()
    hide_credentials = cfg.get_hide_credentials() or remote
    if hide_credentials:
        c["credentials"] = {"email": "", "password": ""}
    if remote:
        # Never relay secrets through the hub.
        c.setdefault("sync", {})["api_key"] = ""
    return render_template("index.html", config=c, notification_events=NOTIFICATION_EVENTS,
                           notif_layout=_notification_layout(),
                           notif_defaults=cfg.DEFAULT_CONFIG["notifications"],
                           pin_required=cfg.get_pin_required(), ui_pin="" if remote else cfg.get_pin(),
                           hide_credentials=hide_credentials, remote_session=remote,
                           remote_password="" if remote else cfg.get_remote_password(),
                           app_version=_APP_VERSION, event_consumables=_ec_mod,
                           action_category_labels=action_log.CATEGORY_LABELS,
                           setup=_setup_prefill(c, remote) if needs_setup else None,
                           setup_earns=_earn_catalog_grouped() if needs_setup else [],
                           setup_actions=SETUP_ACTIONS, setup_fallbacks=SETUP_FALLBACKS,
                           setup_crimes=SETUP_CRIMES, setup_gym=SETUP_GYM,
                           setup_casino=SETUP_CASINO)


def _merge_changed(target: dict, before: dict, after: dict):
    """Copy into `target` only the leaves that differ between `before` and
    `after` (i.e. the ones this client actually changed). Recurses into nested
    dicts so untouched sibling keys — and any values written by the bot in the
    background — are preserved."""
    for k, av in after.items():
        bv = before.get(k) if isinstance(before, dict) else None
        if isinstance(av, dict) and isinstance(bv, dict):
            tv = target.get(k)
            if not isinstance(tv, dict):
                tv = {}
                target[k] = tv
            _merge_changed(tv, bv, av)
        elif av != bv:
            target[k] = av
    if isinstance(before, dict):
        for k in before:
            if k not in after:
                target.pop(k, None)


def _clean_planner_limits(raw: dict) -> dict:
    """Keep known earns with a positive whole-number limit, in order."""
    import earn_planner as _ep
    valid_values = set(_ep._catalog_labels().keys()) | set(_ep.HISTORY_NAME.keys())
    clean = {}
    for k, v in raw.items():
        if k not in valid_values:
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            clean[k] = n
    return clean


def _planner_payload_ok(c: dict, data: dict) -> bool:
    """Plans are per character: only accept a page's planner queue/default if
    it was loaded for the character the saved plan now belongs to (a page
    left open across a character change must not overwrite the new plan)."""
    if "earn_planner_character" not in data:
        return True
    return (data.get("earn_planner_character") or "") == c.get("earn_planner", {}).get("character", "")


def _apply_payload(c: dict, data: dict) -> dict:
    """Populate config dict `c` from a settings payload `data`. Pure — no env
    writes, no bot signals, no persistence (those are handled by save())."""
    c["earns"]["enabled"] = data.get("earns_enabled", False)
    c["earns"]["earn_type"] = data.get("earn_type", "surgeon")
    c["earns"]["earn_mode"] = data.get("earn_mode", "auto")
    c["earns"]["show_all"] = data.get("earn_show_all", False)

    if _planner_payload_ok(c, data) and "earn_planner_limits" in data and isinstance(data["earn_planner_limits"], dict):
        c.setdefault("earn_planner", {})["limits"] = _clean_planner_limits(data["earn_planner_limits"])
    c.setdefault("earn_planner", {})["enabled"] = bool(data.get("earn_planner_enabled", False))
    if _planner_payload_ok(c, data) and "earn_planner_default" in data:
        import earn_planner as _ep
        default = str(data.get("earn_planner_default") or "")
        valid = set(_ep._catalog_labels().keys()) | set(_ep.HISTORY_NAME.keys())
        c["earn_planner"]["default_earn"] = default if default in valid else ""

    c["aggravated_crimes"]["enabled"] = data.get("crimes_enabled", False)
    c["aggravated_crimes"]["primary"]["crime"] = data.get("primary_crime", "pickpocket")
    c["aggravated_crimes"]["primary"]["energy_threshold"] = float(data.get("primary_threshold", 50))
    c["aggravated_crimes"].setdefault("away_crime", {})
    c["aggravated_crimes"]["away_crime"]["crime"] = data.get("away_crime", "pickpocket")
    c["aggravated_crimes"]["away_crime"]["energy_threshold"] = float(data.get("away_threshold", 50))
    c["aggravated_crimes"].setdefault("armed", {})
    c["aggravated_crimes"]["armed"]["agg_private"] = data.get("armed_agg_private", False)
    c["aggravated_crimes"]["armed"]["agg_drug_house"] = data.get("armed_agg_drug_house", False)
    c["aggravated_crimes"].setdefault("torch", {})
    c["aggravated_crimes"]["torch"]["torch_private"] = data.get("torch_private", False)
    c["aggravated_crimes"]["torch"]["torch_payback_public"] = data.get("torch_payback_public", "everyone")
    c["aggravated_crimes"]["torch"]["torch_payback_private"] = data.get("torch_payback_private", "everyone")
    c["aggravated_crimes"]["fallback_to_away"] = data.get("fallback_to_away", False)
    c["aggravated_crimes"]["separate_tab"] = data.get("agg_separate_tab", False)
    c["aggravated_crimes"]["target_young_only"] = data.get("target_young_only", False)
    try:
        _young_hours = float(data.get("young_age_threshold_hours", 24) or 24)
    except (TypeError, ValueError):
        _young_hours = 24
    c["aggravated_crimes"]["young_age_threshold_hours"] = max(1, _young_hours)

    c["action"]["enabled"] = data.get("action_enabled", False)
    c["action"]["type"] = data.get("action_type", "community_service")
    c["action"]["sub_option"] = data.get("action_sub", "")
    c["action"]["fallback_action"] = data.get("action_fallback", "")
    c["action"]["career_training_stop_at_14"] = data.get("career_training_stop_at_14", False)
    c["action"]["use_automations"] = bool(data.get("action_use_automations", c["action"].get("use_automations", False)))
    try:
        _batch = int(data.get("action_automation_batch", c["action"].get("automation_batch", 20)))
    except (TypeError, ValueError):
        _batch = 20
    c["action"]["automation_batch"] = max(1, min(100, _batch))

    c.setdefault("away_action", {})
    c["away_action"]["enabled"] = data.get("away_action_enabled", False)
    c["away_action"]["type"] = data.get("away_action_type", "drug_manufacturing")

    c.setdefault("laundering", {})
    c["laundering"]["enabled"] = data.get("laundering_enabled", False)
    c["laundering"]["launder_amount"] = int(data.get("launder_amount", 0) or 0)
    c["laundering"]["preferred_contacts"] = data.get("laundering_preferred_contacts", [])

    c["payback_mode"] = data.get("payback_mode", "nobody")

    c.setdefault("players", {})
    c["players"]["enabled"] = data.get("player_list_enabled", True)
    c["players"]["refresh_interval_minutes"] = int(data.get("player_refresh_interval", 30))

    c.setdefault("consumables", {})
    c["consumables"]["timer_limit"] = data.get("consume_timer_limit", "00:00")
    c["consumables"]["auto_consume"] = data.get("auto_consume", False)
    c["consumables"]["auto_consumable"] = data.get("auto_consumable", "")
    c["consumables"]["consumable_limit"] = int(data.get("consumable_limit", 33))
    c["consumables"]["buffer"] = int(data.get("consumable_buffer", 0))
    c["consumables"]["smart_consumables"] = data.get("smart_consumables", False)
    c["consumables"]["auto_detect_consumable_limit"] = data.get("auto_detect_consumable_limit", False)

    c.setdefault("promo", {})
    c["promo"]["monitor_top_job"] = data.get("monitor_top_job", False)
    c["promo"]["top_job_thread_id"] = data.get("promo_thread_id", "")
    c["promo"]["snipe_own_tab"] = bool(data.get("snipe_own_tab", c["promo"].get("snipe_own_tab", True)))
    if "snipe_interval" in data:
        try:
            v = float(str(data.get("snipe_interval")).strip())
            if v == v and v >= 0:  # not NaN, not negative
                c["promo"]["snipe_interval"] = round(v, 3)
        except (TypeError, ValueError):
            pass  # keep the previous value on bad input
    c["promo"].setdefault("auto_promo", {})
    c["promo"]["auto_promo"]["enabled"] = data.get("auto_promo_enabled", False)
    if "promo_choices" in data and isinstance(data.get("promo_choices"), dict):
        c["promo"]["choices"] = data["promo_choices"]

    c.setdefault("crossroads", {})
    c["crossroads"]["enabled"] = data.get("crossroads_enabled", False)
    c["crossroads"]["selection"] = data.get("crossroads_selection", "current")

    c.setdefault("war_mode", {})
    c["war_mode"]["enabled"] = data.get("war_mode_enabled", False)
    c["war_mode"]["mode"] = data.get("war_mode_mode", "local")
    c["war_mode"]["checking_enabled"] = data.get("war_mode_checking_enabled", False)
    c["war_mode"]["skip_pin"] = data.get("war_mode_skip_pin", False)
    c["war_mode"]["discord_webhook_url"] = data.get("war_mode_discord_webhook_url", "")

    c.setdefault("jail", {})
    c["jail"]["enabled"] = data.get("jail_enabled", False)
    c["jail"]["duty"] = data.get("jail_duty", "laundry")
    c["jail"]["duty_mode"] = "manual" if data.get("jail_duty_mode") == "manual" else "auto"
    c["jail"]["action"] = data.get("jail_action", "gym")
    c["jail"]["use_consumables"] = data.get("jail_use_consumables", False)
    c["jail"]["auto_jail_time"] = data.get("auto_jail_time", "off")
    c["jail"]["use_warrants"] = data.get("use_warrants", False)
    c["jail"]["auto_warrant_handling"] = data.get("auto_warrant_handling", "none")
    c["jail"]["auto_jail_partner"] = data.get("auto_jail_partner", "")

    c.setdefault("misc", {})
    c["misc"]["logout_on_stop"] = data.get("logout_on_stop", True)
    c["misc"]["relog_on_session_expire"] = data.get("relog_on_session_expire", True)
    c["misc"]["auto_hire_lawyer"] = data.get("auto_hire_lawyer", True)
    c["misc"]["scheduled_browser_restart"] = data.get("scheduled_browser_restart", True)
    try:
        c["misc"]["browser_restart_hours"] = max(1, int(data.get("browser_restart_hours", 24)))
    except (TypeError, ValueError):
        c["misc"]["browser_restart_hours"] = 24
    c["misc"]["min_cash_on_hand"] = int(data.get("min_cash_on_hand", 0))
    c["misc"]["headless"] = data.get("headless", False)
    c.setdefault("communications", {})
    c["communications"]["enabled"] = data.get("comms_enabled", False)
    c["misc"]["show_scheduler"] = data.get("show_scheduler", False)
    c["misc"]["debug_logging"] = data.get("debug_logging", False)
    c["misc"]["screenshot_errors"] = data.get("screenshot_errors", False)
    c["misc"]["show_timers_row"] = data.get("show_timers_row", True)
    c.setdefault("event_boss", {})
    c["event_boss"]["enabled"] = data.get("event_boss_enabled", False)
    import event_consumables as _ec
    # Keyed by effect; replaces any legacy per-item-name keys.
    c["event_boss"]["consume"] = {
        _eff: data.get(f"event_consume_{_eff}", False) for _eff in _ec.EFFECT_ORDER
    }

    c.setdefault("sync", {})
    c["sync"]["enabled"]          = data.get("sync_enabled", False)
    c["sync"]["server_url"]       = data.get("sync_server_url", "").strip()
    c["sync"]["api_key"]          = data.get("sync_api_key", "").strip()
    c["sync"]["client_id"]        = data.get("sync_client_id", "").strip()
    c["sync"]["interval_minutes"] = int(data.get("sync_interval", 2))
    c["sync"]["sync_online_time"] = data.get("sync_online_time", True)
    c["sync"]["sync_lists"]       = data.get("sync_lists", True)
    c["sync"]["sync_groups"]      = data.get("sync_groups", True)
    c["sync"]["share_crash_reports"] = bool(data.get("sync_share_crash_reports", c["sync"].get("share_crash_reports", False)))

    c.setdefault("character_history", {})
    c["character_history"]["enabled"] = data.get("char_history_enabled", False)
    c["character_history"]["refresh_interval_minutes"] = int(data.get("char_history_interval", 30))

    c.setdefault("autobuy", {})
    c["autobuy"]["enabled"] = data.get("autobuy_enabled", False)
    c["autobuy"].setdefault("drugs", {})
    _AB_DRUGS = ["marijuana", "ecstasy", "acid", "speed", "pice", "heroin", "cocaine"]
    for key in _AB_DRUGS:
        c["autobuy"]["drugs"].setdefault(key, {})
        if f"autobuy_price_{key}" in data:
            c["autobuy"]["drugs"][key]["max_price"] = int(data[f"autobuy_price_{key}"])
        if f"autobuy_qty_{key}" in data:
            c["autobuy"]["drugs"][key]["max_qty"] = int(data[f"autobuy_qty_{key}"])

    c.setdefault("middling", {})
    c["middling"]["enabled"] = data.get("middling_enabled", False)
    if "middling_friendly_only" in data:
        c["middling"]["friendly_only"] = bool(data["middling_friendly_only"])
    if isinstance(data.get("drug_house_default_prices"), dict):
        c.setdefault("drug_house", {})["default_prices"] = {
            k: int(v) for k, v in data["drug_house_default_prices"].items()
            if k in _DRUG_KEYS and str(v).isdigit() and int(v) > 0}
    if "drug_house_allow_travel" in data:
        c.setdefault("drug_house", {})["allow_travel_with_stock"] = bool(data["drug_house_allow_travel"])
    c["middling"]["max_on_hand"] = int(data.get("middling_max_on_hand", 500) or 500)
    c["middling"]["accept_timeout_mins"] = max(1, int(data.get("middling_accept_timeout_mins", 30) or 30))
    c["middling"].setdefault("prices", {})
    _MID_DRUGS = ["marijuana", "ecstasy", "acid", "speed", "ice", "heroin", "cocaine"]
    for key in _MID_DRUGS:
        if f"middling_price_{key}" in data:
            c["middling"]["prices"][key] = int(data[f"middling_price_{key}"])

    c.setdefault("gym", {})
    c["gym"]["enabled"] = data.get("gym_enabled", False)
    c["gym"]["activity"] = data.get("gym_activity", "weights")
    c["gym"]["auto_travel"] = data.get("gym_auto_travel", False)

    c.setdefault("casino", {})
    c["casino"]["enabled"] = data.get("casino_enabled", False)
    c["casino"]["activity"] = data.get("casino_activity", "slots")
    c["casino"]["bet_amount"] = max(100, min(99999, int(data.get("casino_bet_amount", 100) or 100)))
    c["casino"]["auto_travel"] = data.get("casino_auto_travel", False)

    c.setdefault("travel", {})
    c["travel"]["ignore_closed"] = bool(data.get("travel_ignore_closed", False))
    if "travel_halt_all" in data:
        c["travel"]["halt_all"] = bool(data.get("travel_halt_all"))

    if "bm_check_enabled" in data:
        bm = c.setdefault("black_market", {})

        def _num(key, default, lo, hi, cast=int):
            try:
                return max(lo, min(hi, cast(data.get(key, default))))
            except (TypeError, ValueError):
                return default
        bm["check_enabled"] = bool(data.get("bm_check_enabled", True))
        bm["check_interval_min"] = _num("bm_check_interval_min", 15, 1, 240)
        bm["trading_enabled"] = bool(data.get("bm_trading_enabled", False))
        bm["min_profit_pct"] = _num("bm_min_profit_pct", 10, 0, 1000, float)
        bm["max_data_age_min"] = _num("bm_max_data_age_min", 60, 1, 1440)
        bm["max_spend"] = _num("bm_max_spend", 0, 0, 10**12)
        bm["keep_cash"] = _num("bm_keep_cash", 0, 0, 10**12)

    c.setdefault("smart_travel", {})
    c["smart_travel"]["enabled"] = data.get("smart_travel_enabled", False)
    c["smart_travel"]["priority_order"] = data.get("smart_travel_priority_order",
        ["bionics_window", "weapon_window", "lawyer_cases", "gym", "casino"])
    c["smart_travel"]["home"] = data.get("smart_travel_home", "home_city")

    c.setdefault("bionics", {})
    c["bionics"]["enabled"] = data.get("bionics_enabled", False)
    c["bionics"]["wanted_items"] = data.get("bionics_wanted_items", [])
    c["bionics"]["check_interval_window_minutes"] = max(1, min(30, int(data.get("bionics_interval_window", 5) or 5)))
    c["bionics"]["check_interval_no_window_minutes"] = max(1, min(30, int(data.get("bionics_interval_no_window", 16) or 16)))
    c["bionics"]["use_time_window"] = data.get("bionics_use_time_window", False)
    c["bionics"]["window_start"] = data.get("bionics_window_start", "00:00")
    c["bionics"]["window_end"] = data.get("bionics_window_end", "23:59")
    c["bionics"]["priority_order"] = data.get("bionics_priority_order", [])
    c["bionics"]["auto_restock"] = data.get("bionics_auto_restock", False)

    c.setdefault("weapon_store", {})
    c["weapon_store"]["enabled"] = data.get("weapon_store_enabled", False)
    c["weapon_store"]["wanted_items"] = data.get("weapon_store_wanted_items", [])
    c["weapon_store"]["priority_order"] = data.get("weapon_store_priority_order", [])
    c["weapon_store"]["check_interval_window_minutes"] = max(1, min(30, int(data.get("weapon_store_interval_window", 5) or 5)))
    c["weapon_store"]["check_interval_no_window_minutes"] = max(1, min(30, int(data.get("weapon_store_interval_no_window", 16) or 16)))
    c["weapon_store"]["use_time_window"] = data.get("weapon_store_use_time_window", False)
    c["weapon_store"]["window_start"] = data.get("weapon_store_window_start", "00:00")
    c["weapon_store"]["window_end"] = data.get("weapon_store_window_end", "23:59")
    c["weapon_store"]["auto_restock"] = data.get("weapon_store_auto_restock", False)

    c.setdefault("drug_store", {})
    c["drug_store"]["enabled"] = data.get("drug_store_enabled", False)
    c["drug_store"]["wanted_items"] = data.get("drug_store_wanted_items", [])
    c["drug_store"]["priority_order"] = data.get("drug_store_priority_order", [])
    ds_min = data.get("drug_store_interval_minutes", 5)
    ds_min = max(0, min(59, int(5 if ds_min is None or ds_min == "" else ds_min)))
    ds_sec = max(0, min(59, int(data.get("drug_store_interval_seconds", 0) or 0)))
    if ds_min == 0 and ds_sec < 5:
        ds_sec = 5  # drug store tab polls no faster than every 5s
    c["drug_store"]["check_interval_minutes"] = ds_min
    c["drug_store"]["check_interval_seconds"] = ds_sec

    c.setdefault("skills", {})
    c["skills"].setdefault("travel_expert", {})
    c["skills"]["travel_expert"]["enabled"] = data.get("skill_travel_expert_enabled", False)
    c["skills"]["travel_expert"]["travel_timer_threshold"] = int(data.get("skill_travel_expert_threshold", 2) or 2)
    c["skills"].setdefault("all_seeing_eye", {})
    c["skills"]["all_seeing_eye"]["enabled"] = data.get("skill_all_seeing_eye_enabled", False)

    c.setdefault("case_work", {})
    c["case_work"]["enabled"] = data.get("case_work_enabled", False)
    c["case_work"].setdefault("hospital", {})
    c["case_work"]["hospital"]["poll_interval"] = max(31, int(data.get("hospital_poll_interval", 31)))
    if data.get("hospital_tasks"):
        c["case_work"]["hospital"]["tasks"] = data["hospital_tasks"]
    c["case_work"].setdefault("fire", {})
    c["case_work"]["fire"]["poll_interval"] = max(31, int(data.get("fire_poll_interval", 31)))
    if data.get("fire_tasks"):
        c["case_work"]["fire"]["tasks"] = data["fire_tasks"]
    c["case_work"].setdefault("engineering", {})
    c["case_work"]["engineering"]["poll_interval"] = max(31, int(data.get("engineering_poll_interval", 31)))
    c["case_work"].setdefault("banking", {})
    c["case_work"]["banking"]["poll_interval"] = max(31, int(data.get("banking_poll_interval", 60)))
    c["case_work"].setdefault("law", {})
    c["case_work"]["law"]["poll_interval"] = max(10, int(data.get("law_poll_interval", 31)))
    c["case_work"]["law"]["auto_weed"] = data.get("law_auto_weed", False)
    c["case_work"]["law"]["weed_queue_threshold"] = int(data.get("law_weed_queue_threshold", 1) or 1)
    c["case_work"]["law"]["prioritize_friendly"] = data.get("law_prioritize_friendly", False)
    if isinstance(data.get("law_priority_targets"), list):
        seen, targets = set(), []
        for n in data["law_priority_targets"]:
            n = str(n or "").strip()
            if n and n.lower() not in seen:
                seen.add(n.lower())
                targets.append(n)
        c["case_work"]["law"]["priority_targets"] = targets
    import lawyer_clients as _lc
    for _key in ("client_skip", "client_skip_jail"):
        if isinstance(data.get("law_" + _key), list):
            c["case_work"]["law"][_key] = _lc.clean_name_list(data["law_" + _key])
    c["case_work"]["law"]["travel_guard"] = data.get("law_travel_guard", False)
    c["case_work"]["law"]["auto_travel"] = data.get("law_auto_travel", False)
    if data.get("engineering_tasks"):
        c["case_work"]["engineering"]["tasks"] = data["engineering_tasks"]

    import re as _re
    c.setdefault("banking", {})
    c["banking"]["auto_invest_enabled"] = data.get("banking_auto_invest_enabled", False)
    c["banking"]["investment_term"] = data.get("banking_investment_term", "3,2.25")
    raw_amt = _re.sub(r"[^0-9]", "", str(data.get("banking_invest_amount", 0) or "0"))
    c["banking"]["invest_amount"] = min(int(raw_amt or 0), 1500000)
    c["banking"]["auto_weed"] = data.get("banking_auto_weed", False)
    c["banking"]["weed_queue_threshold"] = int(data.get("banking_weed_queue_threshold", 5) or 5)
    for _key, _cast, _min in (("history_enabled", bool, None), ("history_sync_hours", int, 1),
                              ("bankwork_enabled", bool, None), ("bankwork_hours", int, 1)):
        if f"banking_{_key}" in data:
            try:
                _v = _cast(data[f"banking_{_key}"])
            except (TypeError, ValueError):
                continue
            c["banking"][_key] = max(_min, _v) if _min else _v

    c.setdefault("notifications", {})
    for slug, _ in NOTIFICATION_EVENTS:
        c["notifications"][slug] = data.get(f"notif_{slug}", False)

    c.setdefault("remote", {})
    c["remote"]["enabled"] = bool(data.get("remote_enabled", c["remote"].get("enabled", False)))
    c["remote"]["allow_plugins"] = bool(data.get("remote_allow_plugins", c["remote"].get("allow_plugins", False)))
    c["remote"]["allow_discord"] = bool(data.get("remote_allow_discord", c["remote"].get("allow_discord", False)))
    c["remote"]["share_actions"] = bool(data.get("remote_share_actions", c["remote"].get("share_actions", True)))
    c["remote"]["forward_comms"] = bool(data.get("remote_forward_comms", c["remote"].get("forward_comms", False)))

    return c


@app.route("/save", methods=["POST"])
def save():
    import copy
    import settings_rev
    data = request.get_json() or {}
    base = data.pop("_base", None)

    c_live = cfg.load()
    remote = _is_remote()
    # Settings a hub user can't change: the hub connection itself.
    protected = {k: copy.deepcopy(c_live.get(k, {})) for k in ("remote", "sync")}
    prev_jail = dict(c_live.get("jail", {}))
    prev_duty = prev_jail.get("duty", "laundry")
    prev_earn_mode = c_live.get("earns", {}).get("earn_mode", "auto")

    if isinstance(base, dict) and base:
        # Partial/diff apply: only overwrite the leaves this client changed vs
        # the snapshot it rendered from — never touching other tabs' fields or
        # values the bot wrote in the background.
        before = _apply_payload(copy.deepcopy(c_live), base)
        after  = _apply_payload(copy.deepcopy(c_live), data)
        _merge_changed(c_live, before, after)
        c = c_live
        # Earn planner limits are a self-contained dict — always write directly
        # to avoid diff-merge issues with mutable object references.
        if (_planner_payload_ok(c, data) and "earn_planner_limits" in data
                and isinstance(data["earn_planner_limits"], dict)):
            c.setdefault("earn_planner", {})["limits"] = _clean_planner_limits(data["earn_planner_limits"])
        creds_changed = (data.get("email") != base.get("email")
                         or data.get("password") != base.get("password"))
        pin_changed = (data.get("pin_required") != base.get("pin_required")
                       or data.get("ui_pin") != base.get("ui_pin"))
    else:
        # Legacy full apply (no base sent — e.g. very first save).
        c = _apply_payload(c_live, data)
        creds_changed = True
        pin_changed = True

    # Switching to MANUAL earns empties the game's earn queue (the bot clears it
    # before a manual earn), so the planner's queued final batches are gone:
    # drop their hand-off records now so the planner stops showing them queued.
    if prev_earn_mode != "manual" and c.get("earns", {}).get("earn_mode") == "manual":
        if c.get("earn_planner", {}).get("done"):
            c["earn_planner"]["done"] = {}

    # Once credentials are hidden the UI can't write them, and can't un-hide
    # them either — both are .env-only from then on.
    hide_credentials = cfg.get_hide_credentials()
    enable_hide = not hide_credentials and bool(data.get("hide_credentials"))
    if not str(data.get("ui_pin") or "").strip():
        data["pin_required"] = False
    remote_pw_changed = (data.get("remote_password") is not None
                         and (not isinstance(base, dict) or data.get("remote_password") != base.get("remote_password")))
    if remote_pw_changed and not remote:
        cfg.save_env(remote_password=str(data.get("remote_password") or "").strip())
        remote_control.lock_all()

    if remote:
        c["remote"] = protected["remote"]
        for k in ("server_url", "api_key", "client_id"):
            c.setdefault("sync", {})[k] = protected["sync"].get(k, "")
    elif creds_changed or pin_changed or enable_hide:
        cfg.save_env(None if hide_credentials else data.get("email", ""),
                     None if hide_credentials else data.get("password", ""),
                     pin_required=data.get("pin_required"),
                     pin=data.get("ui_pin"),
                     hide_credentials=True if enable_hide else None)

    from tasks.jail_duties import duty_is_manual
    new_duty = c.get("jail", {}).get("duty", "laundry")
    was_manual = duty_is_manual(prev_jail)
    now_manual = duty_is_manual(c.get("jail", {}))
    if (new_duty != prev_duty or was_manual != now_manual) and bot.is_running():
        bot.request_clear_jail_duty_queue()
        if was_manual and not now_manual:
            bot.request_run_jail_duties()

    cfg.save(c)
    settings_rev.bump()
    remote_control.nudge()
    if bot.is_running():
        bot.request_reload()
    return jsonify({"ok": True, "settings_rev": settings_rev.get()})


# ---------------------------------------------------------------------------
# One setting at a time (the owner's Discord panel on Player Hub; see
# panel_schema.py). Same effect as changing it in this UI.
# ---------------------------------------------------------------------------

@app.route("/api/panel/lawyer", methods=["POST"])
def panel_lawyer():
    """Set the personal lawyer in the game's options, leaving the case fee
    and default agg value as they are."""
    name = str((request.get_json(silent=True) or {}).get("lawyer", "")).strip()
    if not name:
        return jsonify({"error": "Name a lawyer."}), 400
    if len(name) > 40:
        return jsonify({"error": "That name is too long."}), 400
    if not bot.is_running():
        return jsonify({"error": "Start the bot to change the personal lawyer."}), 409
    try:
        result = bot.request_game_settings("save_game_options", values={"lawyer": name})
    except Exception as e:
        return jsonify({"error": f"Couldn't save the personal lawyer: {e}"}), 500
    stored = (result.get("options") or {}).get("lawyer", name)
    if result.get("success") is False:
        return jsonify({"error": result.get("message") or "The game didn't accept that lawyer."}), 400
    g.discord_change = f"Personal lawyer set to {stored}"
    return jsonify({"ok": True, "lawyer": stored, "message": result.get("message") or ""})


# ---------------------------------------------------------------------------
# One-off actions from Discord (/consume, /deposit, /withdraw, /middle, /fly,
# /msg, /reply). Each queues the same work as the matching button in this UI.
# ---------------------------------------------------------------------------

CONSUMABLE_NAMES = {"marijuana": "Weed", "cocaine": "Cocaine", "ecstasy": "Ecstasy", "acid": "Acid",
                    "speed": "Speed", "heroin": "Heroin", "pice": "P/Ice"}


def _need_running(what: str):
    if not bot.is_running():
        return jsonify({"error": f"Start the bot to {what}."}), 409
    return None


@app.route("/api/panel/do/items", methods=["GET"])
def panel_do_items():
    """What /consume can use now: consumables and event items the bot holds."""
    s = bot.state
    items = [{"key": k, "label": n, "qty": int((s.consumables or {}).get(k) or 0), "event": False}
             for k, n in CONSUMABLE_NAMES.items() if (s.consumables or {}).get(k)]
    items += [{"key": n, "label": n, "qty": int(v.get("qty") or 0), "event": True}
              for n, v in sorted((s.event_consumables or {}).items()) if (v or {}).get("qty")]
    return jsonify({"items": items, "away": bool(s.current_city and s.home_city
                                                 and s.current_city != s.home_city)})


@app.route("/api/panel/do/<what>", methods=["POST"])
def panel_do(what):
    data = request.get_json(silent=True) or {}
    s = bot.state
    if what == "consume":
        item = str(data.get("item") or "").strip()
        refused = _need_running("use a consumable")
        if refused:
            return refused
        if item in CONSUMABLE_NAMES:
            if not (s.consumables or {}).get(item):
                return jsonify({"error": f"No {CONSUMABLE_NAMES[item]} left."}), 400
            if item != "ecstasy" and s.current_city and s.home_city and s.current_city != s.home_city:
                return jsonify({"error": "Only Ecstasy can be used away from the home city."}), 400
            bot.request_consume(item)
            g.discord_change = f"Use {CONSUMABLE_NAMES[item]}"
        else:
            ev = next((n for n in (s.event_consumables or {}) if n.lower() == item.lower()), None)
            if not ev:
                return jsonify({"error": f"The bot doesn't hold any \"{item}\"."}), 400
            if not (s.event_consumables[ev] or {}).get("qty"):
                return jsonify({"error": f"No {ev} left."}), 400
            bot.request_event_consume(ev)
            g.discord_change = f"Use {ev}"
        return jsonify({"ok": True, "message": f"Queued: {g.discord_change.lower()}."})

    if what == "deposit":
        refused = _need_running("deposit")
        if refused:
            return refused
        bot.request_deposit()
        g.discord_change = "Deposit to the bank"
        return jsonify({"ok": True, "message": "Queued a deposit of the bot's clean money."})

    if what == "withdraw":
        refused = _need_running("withdraw")
        if refused:
            return refused
        amount = _whole_number(data.get("amount"))
        if not amount:
            return jsonify({"error": "Say how much to withdraw."}), 400
        bot.request_withdraw(amount)
        g.discord_change = f"Withdraw ${amount:,}"
        return jsonify({"ok": True, "message": f"Queued a withdrawal of ${amount:,}."})

    if what == "middle":
        refused = _need_running("middle drugs")
        if refused:
            return refused
        cmd, error = _queue_middle(data, "Discord")
        if error:
            return jsonify({"error": error}), 400
        g.discord_change = f"Middling: {cmd.lstrip('!')}"
        return jsonify({"ok": True, "message": f"Queued {cmd}. Progress shows in the Drug Log."})

    if what == "fly":
        refused = _need_running("travel")
        if refused:
            return refused
        target = str(data.get("city") or "").strip()
        method = data.get("method") or "airport"
        if method not in ("airport", "own_vehicle"):
            return jsonify({"error": "Unknown travel method."}), 400
        if not target:
            return jsonify({"error": "Pick a city."}), 400
        if s.current_city and target.lower() == s.current_city.lower():
            return jsonify({"error": f"The bot is already in {s.current_city}."}), 400
        if cfg.load().get("travel", {}).get("halt_all"):
            return jsonify({"error": "Halt All Travel is on. Turn it off first (/travelhalt Off)."}), 400
        retry = bool(data.get("retry")) and method == "airport"
        bot.request_airport_task(target, method, retry)
        how = "by plane" if method == "airport" else "by own vehicle"
        g.discord_change = f"Travel to {target} {how}" + (" (retry every 10 min)" if retry else "")
        return jsonify({"ok": True, "message": f"Queued travel to {target} {how}"
                        + (", retrying every 10 minutes while the airport is closed." if retry else ".")})

    if what == "fly_cancel":
        bot.cancel_airport_task()
        g.discord_change = "Travel retry cancelled"
        return jsonify({"ok": True, "message": "Cancelled the travel retry.", "task": bot.get_airport_task()})

    if what == "msg":
        refused = _need_running("send messages")
        if refused:
            return refused
        body = str(data.get("body") or "").strip()
        if not body:
            return jsonify({"error": "Write a message."}), 400
        if len(body) > 2000:
            return jsonify({"error": "That message is too long (2,000 characters at most)."}), 400
        conv_id = str(data.get("conv_id") or "").strip()
        if conv_id:
            bot.request_reply_comms(conv_id, body)
            who = str(data.get("to") or "").strip()
            g.discord_change = "Reply sent" + (f" to {who}" if who else "")
            return jsonify({"ok": True, "message": g.discord_change + "."})
        to_name = _living_player(data.get("to"))
        if not to_name:
            return jsonify({"error": f"\"{str(data.get('to') or '').strip()}\" isn't a living player "
                                     "in the bot's player database."}), 400
        subject = str(data.get("subject") or "").strip()[:100]
        bot.request_send_comms(to_name, subject, body)
        g.discord_change = f"Message sent to {to_name}"
        return jsonify({"ok": True, "message": g.discord_change + "."})

    return jsonify({"error": "Unknown action."}), 404


@app.route("/api/panel/notifications", methods=["GET"])
def panel_notifications():
    """Latest notifications for Discord's /notifications (newest first): unread
    ones, or every one with ?all=1. Read-only: nothing is marked read."""
    labels = dict(NOTIFICATION_EVENTS)
    show_all = request.args.get("all") in ("1", "true")
    notifs = [n for n in notifications_store.load()
              if n.get("status") != "deleted" and (show_all or n.get("status") == "unread")]
    notifs.sort(key=lambda n: n.get("id", ""), reverse=True)
    unread = sum(1 for n in notifications_store.load() if n.get("status") == "unread")
    return jsonify({"unread": unread, "notifications": [
        {"id": n.get("id"), "created_at": n.get("created_at"), "ts": n.get("ts"),
         "type": labels.get(n.get("event_type"), n.get("event_type") or ""),
         "message": n.get("message") or "", "unread": n.get("status") == "unread"}
        for n in notifs[:15]]})


@app.route("/api/panel/lists/<which>", methods=["GET"])
def panel_list_get(which):
    import panel_schema
    try:
        return jsonify(panel_schema.list_names(which, cfg.load()))
    except panel_schema.PanelError as e:
        return jsonify({"error": str(e)}), 404


@app.route("/api/panel/lists/<which>", methods=["POST"])
def panel_list_set(which):
    """{"add": name} or {"remove": name} -> {"ok", "message", "list"}"""
    import panel_schema
    import settings_rev
    data = request.get_json(silent=True) or {}
    add, remove = str(data.get("add") or "").strip(), str(data.get("remove") or "").strip()
    if bool(add) == bool(remove):
        return jsonify({"error": "Say one name to add or remove."}), 400
    c = cfg.load()
    try:
        text = panel_schema.change_list(which, add, remove, c)
    except panel_schema.PanelError as e:
        return jsonify({"error": str(e)}), 400
    if which == "prioritylaw":
        cfg.save(c)
        settings_rev.bump()
        remote_control.nudge()
        if bot.is_running():
            bot.request_reload()
    elif add and bot.is_running():
        bot.request_ws_monitor(add)       # same as adding on the War page: check the new name now
    g.discord_change = text
    return jsonify({"ok": True, "message": text, "list": panel_schema.list_names(which, cfg.load())})


@app.route("/api/panel/<tab>", methods=["GET"])
def panel_get(tab):
    import panel_schema
    try:
        return jsonify(panel_schema.describe(tab, cfg.load(), bot.state))
    except panel_schema.PanelError as e:
        return jsonify({"error": str(e)}), 404


@app.route("/api/panel/<tab>", methods=["POST"])
def panel_set(tab):
    """{"set": {field key: value, ...}} -> {"ok", "changes", "panel"}"""
    import panel_schema
    import settings_rev
    data = request.get_json(silent=True) or {}
    c = cfg.load()
    try:
        done = panel_schema.apply(tab, data.get("set"), c, bot.state)
    except panel_schema.PanelError as e:
        return jsonify({"error": str(e)}), 400
    text = panel_schema.describe_changes(done)
    if done:
        cfg.save(c)
        settings_rev.bump()
        remote_control.nudge()
        if bot.is_running():
            bot.request_reload()
        g.discord_change = f"{panel_schema.TABS[tab]}: {text}"
    return jsonify({"ok": True, "changes": text, "settings_rev": settings_rev.get(),
                    "panel": panel_schema.describe(tab, c, bot.state)})


@app.route("/api/notifications", methods=["GET"])
def api_notifications_list():
    notifs = [n for n in notifications_store.load() if n.get("status") != "deleted"]
    notifs.sort(key=lambda n: n.get("id", ""), reverse=True)
    return jsonify(notifs)


def _sync_state_notifications():
    bot.state.notifications = notifications_store.load()


@app.route("/api/notifications/toggle_read", methods=["POST"])
def api_notifications_toggle_read():
    nid = (request.get_json() or {}).get("id")
    if not nid:
        return jsonify({"ok": False}), 400
    current = next((n for n in notifications_store.load() if n.get("id") == nid), None)
    if not current:
        return jsonify({"ok": False}), 404
    new_status = "unread" if current.get("status") == "read" else "read"
    notifications_store.set_status(nid, new_status)
    _sync_state_notifications()
    return jsonify({"ok": True, "status": new_status})


@app.route("/api/notifications/mark_all_read", methods=["POST"])
def api_notifications_mark_all_read():
    notifications_store.mark_all_read()
    _sync_state_notifications()
    return jsonify({"ok": True})


@app.route("/api/notifications/delete", methods=["POST"])
def api_notifications_delete():
    nid = (request.get_json() or {}).get("id")
    if not nid:
        return jsonify({"ok": False}), 400
    notifications_store.set_status(nid, "deleted")
    _sync_state_notifications()
    return jsonify({"ok": True})


@app.route("/travel/clear-warrant-cooldown", methods=["POST"])
def clear_warrant_cooldown():
    import executor
    executor._travel_warrant_cooldown_until = 0.0
    return jsonify({"ok": True})


@app.route("/earn_catalog", methods=["GET"])
def earn_catalog_get():
    import json, os
    path = paths.earn_catalog_path()
    if not os.path.exists(path):
        return jsonify([])
    try:
        with open(path, encoding="utf-8") as f:
            return jsonify(json.load(f))
    except Exception:
        return jsonify([])


@app.route("/earn_catalog", methods=["POST"])
def earn_catalog_post():
    import json
    data = request.get_json() or []
    path = paths.earn_catalog_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/start", methods=["POST"])
def start():
    bot.start()
    return jsonify({"running": True, "paused": False})


def _who() -> str:
    if _is_discord():
        return f"from Discord ({request.environ.get(remote_control.REMOTE_ENVIRON_KEY) or 'hub'})"
    if _is_remote():
        return f"via Player Hub ({request.environ.get(remote_control.REMOTE_ENVIRON_KEY) or 'hub'})"
    return "from the control panel"


@app.route("/stop", methods=["POST"])
def stop():
    bot.stop(f"Stop {_who()}")
    return jsonify({"running": False, "paused": False})


@app.route("/cancel-snipe", methods=["POST"])
def cancel_snipe():
    bot.cancel_snipe()
    return jsonify({"ok": True})


@app.route("/start-snipe", methods=["POST"])
def start_snipe():
    bot.start_snipe()
    return jsonify({"ok": True})


@app.route("/cancel-agg-tab", methods=["POST"])
def cancel_agg_tab():
    bot.cancel_agg_tab()
    return jsonify({"ok": True})


@app.route("/banklaunder/bulk_add", methods=["POST"])
def banklaunder_bulk_add():
    if not bot.is_running():
        return jsonify({"ok": False, "error": "Bot is not running."})
    bot.request_bulk_launder()
    return jsonify({"ok": True})


@app.route("/banklaunder/add_one", methods=["POST"])
def banklaunder_add_one():
    if not bot.is_running():
        return jsonify({"ok": False, "error": "Bot is not running."})
    name = ((request.get_json(silent=True) or {}).get("username") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Enter a username."})
    bot.request_add_launder(name)
    return jsonify({"ok": True})


@app.route("/jail/partner_candidates")
def jail_partner_candidates():
    """Valid jail-break partners from the player-list DB (including offline players,
    sorted by character age ascending)."""
    import player_db as _db
    s = bot.state
    own = (s.own_name if s else "") or ""
    self_gangster = _is_gangster(s.occupation if s else "", s.rank if s else "")
    home = ((s.home_city if s else "") or "").lower()
    rows = []
    for p in _db.get_all_players():
        if not p.get("active"):
            continue
        name = p.get("username")
        if not name or name == own:
            continue
        p_gangster = _is_gangster(p.get("occupation", ""), p.get("rank", ""))
        if self_gangster:
            # Gangster: any gangster character.
            if not p_gangster:
                continue
        else:
            # Non-gangster: only other non-gangster characters in the same home city.
            if p_gangster:
                continue
            if (p.get("homecity") or "").lower() != home:
                continue
        rows.append((p.get("character_age") or 0, name))
    rows.sort(key=lambda r: r[0])  # character age ascending
    return jsonify({
        "partners": [n for _, n in rows],
        # Diagnostics for troubleshooting the filter:
        "self": {"name": own, "occupation": (s.occupation if s else ""),
                 "rank": (s.rank if s else ""), "home_city": (s.home_city if s else ""),
                 "is_gangster": self_gangster},
    })


@app.route("/jail/auto_jail_check", methods=["POST"])
def jail_auto_check():
    if not bot.is_running():
        return jsonify({"ok": False, "error": "Bot is not running."})
    bot.request_auto_jail_check()
    return jsonify({"ok": True})


@app.route("/pause", methods=["POST"])
def pause():
    bot.pause()
    return jsonify({"running": True, "paused": True})


@app.route("/resume", methods=["POST"])
def resume():
    bot.resume()
    return jsonify({"running": True, "paused": False})


# On Windows, keep git from flashing a console window (and from waiting on
# stdin) every time it runs.
_NO_WINDOW = {"stdin": subprocess.DEVNULL,
              "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}

_git_repo_cached: "bool | None" = None


def _is_git_repo() -> bool:
    """Whether the bot runs from a git checkout. Worked out once and cached:
    /status asks on every poll, and spawning git each time kept popping up
    a git.exe error on machines where git can't start. The packaged .exe is
    never a checkout, so it doesn't run git at all."""
    global _git_repo_cached
    if _git_repo_cached is None:
        _git_repo_cached = _detect_git_repo()
    return _git_repo_cached


def _detect_git_repo() -> bool:
    if getattr(sys, "frozen", False):
        return False
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True, cwd=paths.resource_dir(), timeout=15, **_NO_WINDOW,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_run(*args) -> "tuple[int, str]":
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True,
                           cwd=paths.resource_dir(), **_NO_WINDOW)
    except OSError as e:
        return 1, f"Could not run git: {e}"
    return r.returncode, (r.stdout + r.stderr).strip()


def _get_earns_mtime() -> float:
    try:
        return os.path.getmtime(paths.earn_catalog_path())
    except Exception:
        return 0.0

def _get_last_gym_use() -> float:
    try:
        from tasks.gym import load_last_gym_use
        return load_last_gym_use()
    except Exception:
        return 0.0


def _get_respect_data() -> dict:
    try:
        from tasks.respect import load_respect_data
        return load_respect_data()
    except Exception:
        return {"respect_pct": None, "last_check": 0.0}


def _get_casino_release_at() -> float:
    try:
        from tasks.casino import load_casino_release_at
        return load_casino_release_at()
    except Exception:
        return 0.0


def _get_banking_mature_at() -> float:
    try:
        from tasks.banking import load_mature_date
        return load_mature_date()
    except Exception:
        return 0.0


def _get_bionics_next_check_at(state) -> "float | None":
    import time as _time
    task = bot.get_bionics_task()
    if not task or task.last_checked_at <= 0:
        return None
    import store_windows
    b = cfg.load().get("bionics", {})
    interval_secs = store_windows.interval_secs(b, state.ingame_mins)
    next_at = task.last_checked_at + interval_secs

    if b.get("use_time_window", False) and state.server_time is not None:
        # An empty or malformed window time (e.g. a cleared field) means no
        # usable window: keep the plain interval instead of crashing /status.
        start_mins = store_windows.hhmm_to_mins(b.get("window_start", "00:00"))
        end_mins   = store_windows.hhmm_to_mins(b.get("window_end",   "23:59"))
        ingame = state.ingame_mins
        _outside = (start_mins is not None and end_mins is not None
                    and ingame is not None and not store_windows.in_window(b, ingame))
        if _outside:
            # Outside window — next check is at window start
            now = state._estimated_server_time()
            ingame_secs_now = now.hour * 3600 + now.minute * 60 + now.second
            secs_until_start = start_mins * 60 - ingame_secs_now
            if secs_until_start <= 0:
                secs_until_start += 86400  # rolls over to tomorrow
            next_at = _time.time() + secs_until_start

    return next_at


def _get_weapon_store_next_check_at(state) -> "float | None":
    import time as _time
    task = bot.get_weapon_store_task()
    if not task or task.last_checked_at <= 0:
        return None
    import store_windows
    w = cfg.load().get("weapon_store", {})
    interval_secs = store_windows.interval_secs(w, state.ingame_mins)
    next_at = task.last_checked_at + interval_secs

    if w.get("use_time_window", False) and state.server_time is not None:
        # An empty or malformed window time (e.g. a cleared field) means no
        # usable window: keep the plain interval instead of crashing /status.
        start_mins = store_windows.hhmm_to_mins(w.get("window_start", "00:00"))
        end_mins   = store_windows.hhmm_to_mins(w.get("window_end",   "23:59"))
        ingame = state.ingame_mins
        _outside = (start_mins is not None and end_mins is not None
                    and ingame is not None and not store_windows.in_window(w, ingame))
        if _outside:
            now = state._estimated_server_time()
            ingame_secs_now = now.hour * 3600 + now.minute * 60 + now.second
            secs_until_start = start_mins * 60 - ingame_secs_now
            if secs_until_start <= 0:
                secs_until_start += 86400
            next_at = _time.time() + secs_until_start

    return next_at


def _get_drug_store_next_check_at(state) -> "float | None":
    """Next drug store tab poll (or end of post-purchase cooldown); None while
    the tab isn't open."""
    task = bot.get_drug_store_task()
    if not task or not state.drug_store_tab_active:
        return None
    return task.next_poll_at()


@app.route("/status")
def status():
    s = bot.state
    return jsonify({
        "running": bot.is_running(),
        "paused": bot.is_paused(),
        "log": s.log[-500:],
        "drug_log": s.drug_log[-200:],
        "energy": s.energy,
        "action_ready": s.action_available(),
        "city": s.current_city,
        "home_city": s.home_city,
        "error": s.last_error,
        "rank": s.rank,
        "occupation": s.occupation,
        "health": s.health,
        "clean_money": s.clean_money,
        "dirty_money": s.dirty_money,
        "bank_balance": s.bank_balance,
        "next_rank": s.next_rank,
        "rank_progress": s.rank_progress,
        "earns_24h": s.earns_24h,
        "consumables_24h": s.consumables_24h,
        "consumable_limit": _effective_consumable_limit(),
        "energy_threshold": cfg.load().get("aggravated_crimes", {}).get("primary", {}).get("energy_threshold", 50),
        "agg_pro_active": s.agg_pro_active,
        "server_time": s.server_time.strftime("%m/%d/%Y %I:%M:%S %p") if s.server_time else None,
        "server_time_now": _now.strftime("%H:%M:%S") if (_now := s._estimated_server_time()) else None,
        "timers": {
            k: {"ready": v["ready"], "end": v["end"].strftime("%m/%d/%Y %I:%M:%S %p") if v.get("end") else None}
            for k, v in s.timers.items()
        },
        "consumables": s.consumables,
        "own_name": s.own_name,
        "action_enabled": cfg.load().get("action", {}).get("enabled", False),
        "action_type": cfg.load().get("action", {}).get("type", ""),
        "action_sub": cfg.load().get("action", {}).get("sub_option", ""),
        "action_fallback": cfg.load().get("action", {}).get("fallback_action", ""),
        "earns_enabled": cfg.load().get("earns", {}).get("enabled", True),
        "earn_type": cfg.load().get("earns", {}).get("earn_type", ""),
        "earn_mode": cfg.load().get("earns", {}).get("earn_mode", "auto"),
        "current_task": s.current_task,
        "snipe_active": s.snipe_active,
        "agg_tab_active": s.agg_tab_active,
        "agg_tab_crime": s.agg_tab_crime,
        # Agg crimes the game offers (None = not read yet / bot off: show all)
        "aggs_home": s.aggs_home if bot.is_running() else None,
        "aggs_away": s.aggs_away if bot.is_running() else None,
        "in_jail": s.in_jail,
        "jail_rank": s.jail_rank,
        "jail_consumables": s.jail_consumables,
        "jail_release_secs": s.jail_release_secs,
        "hold_action_timer": s.hold_action_timer,
        "action_hold_secs": max(0, int(s.manual_hold_until - __import__("time").time())) if s.manual_hold_until else 0,
        "in_hospital": s.in_hospital,
        "cs_sentence": s.cs_sentence,
        "agg_fail_count": s.agg_fail_count(),
        "online_players": list(s.online_players),
        "local_players": list(s.local_players),
        "jail_players": list(s.jail_players),
        "has_new_journals": s.has_new_journals,
        "journals_updated_at": s.journals_updated_at,
        "has_new_comms": s.has_new_comms,
        "comms_updated_at": s.comms_updated_at,
        "earns_updated_at": _get_earns_mtime(),
        "comms_enabled": cfg.load().get("communications", {}).get("enabled", False),
        "event_boss_enabled": cfg.load().get("event_boss", {}).get("enabled", False),
        "event_consumables": s.event_consumables,
        "settings_rev": __import__("settings_rev").get(),
        "actions_rev": action_log.revision(),
        "bank_rev": __import__("bank_history").revision(),
        "remote": _remote_status_payload(),
        "last_gym_use": _get_last_gym_use(),
        "casino_release_at": _get_casino_release_at(),
        "bionics_next_check_at": _get_bionics_next_check_at(s),
        "bionics_window_start": cfg.load().get("bionics", {}).get("window_start", "00:00"),
        "bionics_window_end":   cfg.load().get("bionics", {}).get("window_end",   "23:59"),
        "bionics_views": ({"current": bot.get_bionics_task().last_views[0], "max": bot.get_bionics_task().last_views[1]} if bot.get_bionics_task() and bot.get_bionics_task().last_views else None),
        "weapon_store_next_check_at": _get_weapon_store_next_check_at(s),
        "weapon_store_window_start": cfg.load().get("weapon_store", {}).get("window_start", "00:00"),
        "weapon_store_window_end":   cfg.load().get("weapon_store", {}).get("window_end",   "23:59"),
        "drug_store_next_check_at": _get_drug_store_next_check_at(s),
        "drug_store_last_restock_at": cfg.load().get("drug_store", {}).get("last_restock_at", ""),
        "is_git_repo": _is_git_repo(),
        "flight_departs_at": s.flight_departs_at,
        "airport_task": bot.get_airport_task(),
        "vehicle_health": s.vehicle_health,
        "char_history_updated_at": s.char_history_updated_at,
        "hospital_release_at": s.hospital_release_at,
        "blind_eyes": _journal.active_blind_eyes(s),
        "sex_change_available_at": _hospital.load_hospital_state().get("sex_change_available_at"),
        "sex_change_cooldown_secs": _hospital.sex_change_cooldown_secs(s),
        "respect_pct": _get_respect_data().get("respect_pct"),
        "respect_last_check": _get_respect_data().get("last_check", 0.0),
        "notifications_unread_count": sum(1 for n in bot.state.notifications if n.get("status") == "unread"),
        "launder_cooldown": __import__("executor").launder_cooldown_remaining(),
        "banking_mature_at": _get_banking_mature_at(),
        "available_skills": sorted(bot.state.available_skills),
        "lawyer_cases_by_city": bot.state.lawyer_cases_by_city,
        "lawyer_case_details": bot.state.lawyer_case_details,
    })


def _remote_status_payload():
    import plugin_sync
    st = remote_control.status()
    st["hub_plugins"] = plugin_sync.summary()
    if not _is_remote():
        # The pairing code is shown only on this computer, never through the hub.
        st["pairing"] = remote_control.pairing()
    return st


@app.route("/remote/pair", methods=["POST"])
def remote_pair():
    if _is_remote():
        return _local_only()
    if not cfg.load().get("remote", {}).get("enabled", False):
        return jsonify({"error": "Turn on Remote control first."}), 400
    return jsonify(remote_control.start_pairing())


@app.route("/remote/pair/cancel", methods=["POST"])
def remote_pair_cancel():
    if _is_remote():
        return _local_only()
    remote_control.cancel_pairing()
    return jsonify({"ok": True})


@app.route("/remote/unpair", methods=["POST"])
def remote_unpair():
    if _is_remote():
        return _local_only()
    remote_control.request_unpair()
    return jsonify({"ok": True})


@app.route("/api/shutdown", methods=["POST"])
def shutdown():
    import signal, threading
    if _is_remote():
        return _local_only()
    threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    return jsonify({"ok": True})


@app.route("/respect/refresh", methods=["POST"])
def respect_refresh():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_respect_refresh()
    return jsonify({"ok": True})


@app.route("/clear_earn_queue", methods=["POST"])
def clear_earn_queue():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_clear_earn_queue()
    return jsonify({"ok": True})


@app.route("/clear_jail_duty_queue", methods=["POST"])
def clear_jail_duty_queue():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_clear_jail_duty_queue()
    return jsonify({"ok": True})


@app.route("/consume", methods=["POST"])
def consume():
    consume_type = request.get_json().get("type", "")
    if consume_type:
        bot.request_consume(consume_type)
    return jsonify({"ok": True})


@app.route("/consume-event", methods=["POST"])
def consume_event():
    name = request.get_json().get("name", "")
    if name:
        bot.request_event_consume(name)
    return jsonify({"ok": True})


@app.route("/journal-action", methods=["POST"])
def journal_action():
    data = request.get_json()
    entry_id = data.get("entry_id", "")
    action_url = data.get("action_url", "")
    action_type = data.get("action_type", "")
    if action_url:
        bot.request_journal_action(entry_id, action_url, action_type)
    return jsonify({"ok": True})


@app.route("/refresh-journals", methods=["POST"])
def refresh_journals():
    bot.state.has_new_journals = True
    return jsonify({"ok": True})


@app.route("/clear-launder-cooldown", methods=["POST"])
def clear_launder_cooldown():
    import executor
    executor.clear_launder_cooldown()
    return jsonify({"ok": True})


@app.route("/toggle-monitoring", methods=["POST"])
def toggle_monitoring():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json(silent=True) or {}
    username = data.get("username", "")
    on = data.get("on", False)
    if not username:
        return jsonify({"error": "missing username"}), 400
    import player_db
    player_db.toggle_monitoring(username, on)
    return jsonify({"ok": True})


@app.route("/scrape-players", methods=["POST"])
def scrape_players():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_scrape_players()
    return jsonify({"ok": True})


@app.route("/players/<username>/scrape", methods=["POST"])
def scrape_player(username):
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_scrape_player(username)
    return jsonify({"ok": True})


@app.route("/deposit", methods=["POST"])
def deposit():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    bot.request_deposit()
    return jsonify({"ok": True})


@app.route("/withdraw", methods=["POST"])
def withdraw():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    amount = int(request.get_json().get("amount", 0))
    if amount <= 0:
        return jsonify({"error": "Amount must be greater than zero."}), 400
    bot.request_withdraw(amount)
    return jsonify({"ok": True})


@app.route("/tasks/online_population")
def tasks_online_population():
    return jsonify(bot.online_population())


@app.route("/tasks/jail_inmates_check")
def tasks_jail_inmates_check():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running to check jail."}), 400
    try:
        result = bot.request_jail_inmates(timeout=15.0)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tasks/jailbreak_plan", methods=["POST"])
def tasks_jailbreak_plan():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json()
    target = data.get("target", "").strip()
    partner = data.get("partner", "").strip()
    hold = bool(data.get("hold_action_timer", False))
    if not target:
        return jsonify({"error": "Target is required."}), 400
    if not partner:
        return jsonify({"error": "Partner is required."}), 400
    bot.request_jailbreak_plan(target, partner, hold)
    return jsonify({"ok": True})


@app.route("/tasks/action_hold", methods=["POST"])
def tasks_action_hold():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    bot.hold_actions()
    return jsonify({"ok": True})


@app.route("/tasks/action_resume", methods=["POST"])
def tasks_action_resume():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    bot.resume_actions()
    return jsonify({"ok": True})


@app.route("/tasks/jailbreak_execute", methods=["POST"])
def tasks_jailbreak_execute():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    bot.request_jailbreak_execute()
    return jsonify({"ok": True})


@app.route("/tasks/jailbreak_calloff", methods=["POST"])
def tasks_jailbreak_calloff():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    bot.request_jailbreak_calloff()
    return jsonify({"ok": True})


@app.route("/tasks/archive_journals", methods=["POST"])
def tasks_archive_journals():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    pages = data.get("pages")
    if pages is not None:
        try:
            pages = int(pages)
        except (ValueError, TypeError):
            return jsonify({"error": "pages must be an integer"}), 400
    bot.request_archive_journals(pages)
    return jsonify({"ok": True})


@app.route("/journals")
def journals():
    from tasks.journal import _load_journals
    char = bot.state.own_name
    if not char:
        return jsonify({})
    return jsonify(_load_journals(char))


@app.route("/communications")
def communications():
    from tasks.communications import _load_comms
    char = bot.state.own_name
    if not char:
        return jsonify({})
    return jsonify(_load_comms(char))


@app.route("/communications/<conv_id>")
def communications_thread(conv_id):
    from tasks.communications import _load_comms
    char = bot.state.own_name
    if not char:
        return jsonify({})
    data = _load_comms(char)
    return jsonify(data.get(conv_id, {}))


@app.route("/communications/send", methods=["POST"])
def communications_send():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    data = request.get_json()
    to_name = data.get("to", "").strip()
    subject = data.get("subject", "").strip()
    body = data.get("body", "").strip()
    if not to_name or not body:
        return jsonify({"error": "Recipient and message body are required."}), 400
    valid, reason = _validate_player(to_name)
    if not valid:
        return jsonify({"error": reason}), 400
    bot.request_send_comms(to_name, subject, body)
    return jsonify({"ok": True})


@app.route("/communications/reply", methods=["POST"])
def communications_reply():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    data = request.get_json()
    conv_id = data.get("conv_id", "").strip()
    body = data.get("body", "").strip()
    if not conv_id or not body:
        return jsonify({"error": "Conversation ID and message body are required."}), 400
    bot.request_reply_comms(conv_id, body)
    return jsonify({"ok": True})


@app.route("/communications/refresh", methods=["POST"])
def communications_refresh():
    if not bot.state:
        return jsonify({"error": "Bot state not available."}), 400
    bot.state.has_new_comms = True
    return jsonify({"ok": True})


@app.route("/tasks/archive_comms", methods=["POST"])
def tasks_archive_comms():
    if not bot.is_running():
        return jsonify({"error": "Bot is not running."}), 400
    data = request.get_json(silent=True) or {}
    pages = data.get("pages")
    if pages is not None:
        try:
            pages = int(pages)
        except (ValueError, TypeError):
            pages = None
    bot.request_archive_comms(pages)
    return jsonify({"ok": True})


@app.route("/communications/validate-player/<name>")
def validate_player(name):
    valid, reason = _validate_player(name)
    return jsonify({"valid": valid, "reason": reason})


def _validate_player(name: str) -> tuple[bool, str]:
    import player_db
    try:
        con = player_db._conn()
        row = con.execute(
            "SELECT active FROM players WHERE username = ? COLLATE NOCASE", (name,)
        ).fetchone()
        con.close()
    except Exception:
        return False, "Database error."
    if not row:
        return False, f"Player '{name}' not found."
    if not row["active"]:
        return False, f"Player '{name}' is not active (dead or inactive)."
    return True, "OK"


_DRUG_KEYS = ("marijuana", "ecstasy", "acid", "speed", "ice", "heroin", "cocaine")
_DEALS_LINK_RE = re.compile(r"/income/deals\.asp\?action=list&id=\d+")


def _living_player(name: str):
    """Exact username of a living player in the database, or None."""
    import player_db as _db
    name = (name or "").strip().lower()
    return next((p["username"] for p in _db.get_active_player_names()
                 if p["username"].lower() == name), None)


def _whole_number(value):
    """Non-negative int from a number or a "$1,500"-style string, else None."""
    digits = re.sub(r"[$,\s]", "", str(value if value is not None else ""))
    return int(digits) if digits.isdigit() else None


def _drug_request_rows(rows, with_price=False):
    """({drug: qty}, total_price, None) from [{drug, qty, price?}] request rows,
    or (None, 0, error).  Rows with qty 0 are skipped; qty is capped at 999 like the game."""
    quantities, total = {}, 0
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None, 0, "Malformed drug list."
    for r in rows:
        drug = str(r.get("drug") or "").strip().lower()
        qty = _whole_number(r.get("qty") or 0)
        if drug not in _DRUG_KEYS or qty is None or qty > 999:
            return None, 0, f"Bad quantity for {drug or 'a drug'}."
        if not qty:
            continue
        if with_price:
            unit = _whole_number(r.get("price") or 0)
            if unit is None:
                return None, 0, f"Bad price for {drug}."
            total += qty * unit
        quantities[drug] = qty
    if not quantities:
        return None, 0, "Enter at least one drug quantity."
    return quantities, total, None


def _drug_task(kind: str, **params):
    """Drugs-tab actions run in the drug window (their own Chrome window)."""
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    try:
        return jsonify(bot.request_drug_task(kind, **params))
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or "The request failed — see the log."}), 500


@app.route("/agg/hack-blacklist/remove", methods=["POST"])
def hack_blacklist_remove():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip().lower()
    c = cfg.load()
    agg = c.setdefault("aggravated_crimes", {})
    bl = [n for n in agg.get("hack_blacklist", []) if n.lower() != name]
    agg["hack_blacklist"] = bl
    cfg.save(c)
    return jsonify({"ok": True, "count": len(bl)})


@app.route("/earns/refresh-catalog", methods=["POST"])
def earns_refresh_catalog():
    """Re-read earn.asp into the earn catalogue on the bot thread's next loop
    (waits while the character is in jail or hospital)."""
    if not bot.is_running() or bot.state is None:
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    bot.state.earn_catalog_refresh_pending = True
    return jsonify({"ok": True, "message": "Refreshing the earns list…"})


@app.route("/drugs/players")
def drugs_players():
    """Customer and customs-official lists for the Drugs tab (living players, not us)."""
    import player_db as _db
    from state import norm_rank
    s = bot.state
    own = ((s.own_name if s else "") or "").lower()
    alive = [p for p in _db.get_all_players()
             if p.get("active") and p.get("username") and p["username"].lower() != own]
    from tasks.middling import MIDDLING_RANKS
    customs_ranks = {norm_rank(r) for r in _CAREER_GROUPS["Customs"]}
    contacts = {(c.get("name") or "").lower()
                for c in cfg.drug_contacts_get() + cfg.dealer_contacts_get()}
    local = {n.lower() for n in ((s.local_players if s else None) or set())}
    names = lambda pred: sorted((p["username"] for p in alive if pred(p)), key=str.lower)
    return jsonify({
        "customs": names(lambda p: "customs" in (p.get("occupation") or "").lower()
                         or norm_rank(p.get("rank")) in customs_ranks),
        "local_online": names(lambda p: p["username"].lower() in local),
        "all_alive": names(lambda p: True),
        # Saved drug contacts: the runners a !middle run can buy from.
        "contacts": sorted({c.get("name") for c in cfg.drug_contacts_get() if c.get("name")}, key=str.lower),
        # Dealing ranks a drug-house rank can take on as contacts, minus existing contacts.
        "dealers": names(lambda p: norm_rank(p.get("rank")) in MIDDLING_RANKS
                         and p["username"].lower() not in contacts),
        # Shown beside names in the Smuggling and Add Drug Contact pickers.
        "home_cities": {p["username"].lower(): p.get("homecity") or "" for p in alive if p.get("homecity")},
    })


@app.route("/drugs/middle", methods=["POST"])
def drugs_middle():
    """Run the !middle command from the Drugs tab: same checks and queue as the in-game
    command; results go to the log (Drug Log) instead of a comms reply."""
    cmd, error = _queue_middle(request.get_json(silent=True) or {}, "the UI")
    if error:
        return jsonify({"ok": False, "message": error + " — pick from the suggestions."
                        if error.startswith("Not a living") else error}), 400
    return jsonify({"ok": True, "message": f"Queued {cmd} — progress shows in the Drug Log below."})


def _queue_middle(data: dict, source: str):
    """Queue a !middle run from {"runner", "buyer", "drugs", "all"}.
    Returns (command text, None) or (None, why not)."""
    from tasks.middling import MIDDLE_DRUGS, describe_command
    if not cfg.load().get("middling", {}).get("enabled", False):
        return None, "Turn on Enable Middling first."
    runner = _living_player(data.get("runner"))
    buyer = _living_player(data.get("buyer"))
    missing = [str(n or "").strip() for n, p in ((data.get("runner"), runner), (data.get("buyer"), buyer)) if not p]
    if missing:
        return None, "Not a living player in the player database: " + ", ".join(missing)
    drugs = [k for k in MIDDLE_DRUGS if k in set(data.get("drugs") or [])]
    item = {"runner": runner, "buyer": buyer, "drugs": drugs, "unknown": [],
            "all": bool(data.get("all"))}
    bot.request_middle(item)
    cmd = describe_command(item)
    bot.state.add_log(f"Middling command queued from {source}: {cmd}")
    return cmd, None


@app.route("/drugs/middle-blacklist", methods=["POST"])
def drugs_middle_blacklist():
    """Add a living player to, or remove a name from, the middling blacklist: their
    in-game !middle commands are ignored."""
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    raw = str(data.get("name") or "").strip()
    c = cfg.load()
    mid = c.setdefault("middling", {})
    bl = list(mid.get("blacklist", []) or [])
    if action == "add":
        name = _living_player(raw)
        if not name:
            return jsonify({"ok": False, "message": f"Not a living player in the player database: {raw or '(blank)'} — pick from the suggestions."}), 400
        if any(n.lower() == name.lower() for n in bl):
            return jsonify({"ok": True, "message": f"{name} is already on the blacklist.", "blacklist": bl})
        bl.append(name)
        msg = f"Added {name} — their !middle commands will be ignored."
    elif action == "remove":
        bl = [n for n in bl if n.lower() != raw.lower()]
        msg = f"Removed {raw}."
    else:
        return jsonify({"ok": False, "message": "Unknown action."}), 400
    mid["blacklist"] = bl
    cfg.save(c)
    return jsonify({"ok": True, "message": msg, "blacklist": bl})


@app.route("/drugs/blind-eye", methods=["POST"])
def drugs_blind_eye():
    data = request.get_json(silent=True) or {}
    target = _living_player(data.get("target"))
    if not target:
        return jsonify({"ok": False, "message": "Pick a living customs official."}), 400
    price = _whole_number(data.get("price"))
    if price is None or not 1000 <= price <= 99999:
        return jsonify({"ok": False, "message": "Bribe must be between $1,000 and $99,999."}), 400
    return _drug_task("send_blind_eye", target=target, price=price)


@app.route("/drugs/contacts", methods=["POST"])
def drugs_contacts():
    return _drug_task("load_drug_contacts")


@app.route("/drugs/carrying", methods=["POST"])
def drugs_carrying():
    return _drug_task("load_carrying_stock")


@app.route("/drugs/stock", methods=["POST"])
def drugs_stock():
    link = ((request.get_json(silent=True) or {}).get("link") or "").strip()
    if not _DEALS_LINK_RE.fullmatch(link):
        return jsonify({"ok": False, "message": "Unknown contact — reload contacts."}), 400
    return _drug_task("load_contact_stock", link=link)


@app.route("/drugs/buy", methods=["POST"])
def drugs_buy():
    data = request.get_json(silent=True) or {}
    link = (data.get("link") or "").strip()
    if not _DEALS_LINK_RE.fullmatch(link):
        return jsonify({"ok": False, "message": "Unknown contact — reload contacts."}), 400
    drugs, _, err = _drug_request_rows(data.get("drugs"))
    if err:
        return jsonify({"ok": False, "message": err}), 400
    return _drug_task("buy_contact_drugs", link=link, drugs=drugs)


@app.route("/drugs/offer", methods=["POST"])
def drugs_offer():
    data = request.get_json(silent=True) or {}
    target = _living_player(data.get("target"))
    if not target:
        return jsonify({"ok": False, "message": "Customer must be a living player in the player database."}), 400
    drugs, total, err = _drug_request_rows(data.get("drugs"), with_price=True)
    if err:
        return jsonify({"ok": False, "message": err}), 400
    if total <= 0:
        return jsonify({"ok": False, "message": "Total price must be above $0."}), 400
    return _drug_task("create_drug_offer", target=target, price=total, drugs=drugs)


@app.route("/drugs/house/stock", methods=["POST"])
def drugs_house_stock():
    return _drug_task("load_drug_house_stock")


@app.route("/drugs/house/buy", methods=["POST"])
def drugs_house_buy():
    drugs, _, err = _drug_request_rows((request.get_json(silent=True) or {}).get("drugs"))
    if err:
        return jsonify({"ok": False, "message": err}), 400
    return _drug_task("buy_drug_house", drugs=drugs)


@app.route("/drugs/house/contact", methods=["POST"])
def drugs_house_contact():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_ .'`-]{1,40}", name):
        return jsonify({"ok": False, "message": "Enter a player name."}), 400
    return _drug_task("add_drug_contact", name=_living_player(name) or name)


_CONTACT_PRICES_LINK_RE = re.compile(r"/income/contacts\.asp\?action=prices&id=\d+")


def _price_rows(rows):
    """({drug: price}, None) from [{drug, price}] request rows, or (None, error)."""
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None, "Malformed price list."
    prices = {}
    for r in rows:
        drug = str(r.get("drug") or "").strip().lower()
        price = _whole_number(r.get("price"))
        if drug not in _DRUG_KEYS or price is None or price > 99999:
            return None, f"Bad price for {drug or 'a drug'}."
        prices[drug] = price
    if not prices:
        return None, "Enter at least one price."
    return prices, None


@app.route("/drugs/house/contacts", methods=["POST"])
def drugs_house_contacts():
    return _drug_task("load_dealer_contacts")


@app.route("/drugs/house/prices", methods=["POST"])
def drugs_house_prices():
    link = ((request.get_json(silent=True) or {}).get("link") or "").strip()
    if not _CONTACT_PRICES_LINK_RE.fullmatch(link):
        return jsonify({"ok": False, "message": "Unknown contact — reload contacts."}), 400
    return _drug_task_saving_ranges("load_contact_prices", link=link)


def _drug_task_saving_ranges(kind: str, **params):
    """A contact-prices drug task whose reply lists each drug's allowed range:
    keep the ranges so Default Prices can show them."""
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    try:
        res = bot.request_drug_task(kind, **params)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or "The request failed — see the log."}), 500
    try:
        ranges = {r["key"]: [int(r["min"]), int(r["max"])] for r in (res.get("prices") or [])
                  if r.get("key") and r.get("max")}
        if ranges:
            c = cfg.load()
            dh = c.setdefault("drug_house", {})
            if dh.get("price_ranges") != {**dh.get("price_ranges", {}), **ranges}:
                dh["price_ranges"] = {**dh.get("price_ranges", {}), **ranges}
                cfg.save(c)
    except Exception:
        pass
    return jsonify(res)


@app.route("/drugs/house/set-prices", methods=["POST"])
def drugs_house_set_prices():
    data = request.get_json(silent=True) or {}
    everyone = bool(data.get("everyone"))
    link = (data.get("link") or "").strip()
    if link and not _CONTACT_PRICES_LINK_RE.fullmatch(link):
        return jsonify({"ok": False, "message": "Unknown contact — reload contacts."}), 400
    if not link and not everyone:
        return jsonify({"ok": False, "message": "Pick a contact."}), 400
    prices, err = _price_rows(data.get("prices"))
    if err:
        return jsonify({"ok": False, "message": err}), 400
    return _drug_task("set_contact_prices", link=link, prices=prices, everyone=everyone)


@app.route("/character_history")
def character_history():
    return jsonify(ch.load(request.args.get("char", "")))


@app.route("/character_history/list")
def character_history_list():
    current = bot.state.own_name if bot.state else ""
    return jsonify({"characters": ch.list_saved(), "current": current})


@app.route("/trait_requirements")
def trait_requirements():
    data = ch.load(request.args.get("char", ""))
    result = {}
    for name, entry in tr.REQUIREMENTS.items():
        if name in tr.HIDDEN_FROM_LOCKED:
            continue
        progress = tr.evaluate_progress(name, data)
        result[name] = {
            "ranks": entry["ranks"],
            "description": entry["description"],
            "progress": progress,
        }
    return jsonify(result)


@app.route("/character_history/refresh", methods=["POST"])
def character_history_refresh():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running to refresh character history."}), 400
    bot.request_char_history_refresh()
    return jsonify({"ok": True})


@app.route("/consumable_limit/detect")
def consumable_limit_detect():
    rank = bot.state.rank if bot.state else ""
    result = cld.detect(rank)
    return jsonify(result)


@app.route("/api/interact", methods=["POST"])
def api_interact():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(force=True) or {}
    crime  = (data.get("crime") or "").strip()
    target = (data.get("target") or "").strip()
    amount = int(data.get("amount") or 0)
    if not crime or not target:
        return jsonify({"ok": False, "message": "Missing crime or target."}), 400
    if data.get("active_only"):
        # Banking → Transfer Money: only living players (active=1) in the player list.
        import player_db as _db
        match = next((p["username"] for p in _db.get_active_player_names()
                      if p["username"].lower() == target.lower()), None)
        if not match:
            return jsonify({"ok": False, "message": f"'{target}' isn't an active player in the player list."}), 400
        target = match
    try:
        result = bot.request_interact(crime, target, amount)
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/profile")
def profile():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    try:
        result = bot.request_profile(timeout=30)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _game_settings_warnings() -> dict:
    """Extra warning lines for the Game Settings quit dialogs, based on what
    the bot is configured to do."""
    c = cfg.load()
    action = c.get("action", {})
    warnings = {}
    action_labels = {"university": "University Training", "career_training": "Career Training"}
    if action.get("enabled") and action.get("type") in action_labels:
        warnings["training"] = (f"The bot's {action_labels[action['type']]} action is enabled — "
                                "it will start again at the next action timer.")
    career_users = []
    if c.get("earns", {}).get("enabled"):
        career_users.append("earns")
    if c.get("case_work", {}).get("enabled"):
        career_users.append("case work")
    if career_users:
        warnings["career"] = (f"Bot {' and '.join(career_users)} that depend on your occupation "
                              "may stop working until you have a new career.")
    return warnings


def _known_lawyers() -> list:
    """Living players whose occupation is Lawyer, from the player database —
    choices for the Personal Lawyer selector."""
    try:
        import player_db
        return player_db.get_active_players_by_occupation("Lawyer")
    except Exception:
        return []


def _int_or_blank(value) -> "str | None":
    """Whole number >= 0 as a string, or "" for blank; None if invalid."""
    text = str(value if value is not None else "").strip().replace(",", "")
    if text == "":
        return ""
    return text if text.isdigit() else None


@app.route("/game-options", methods=["GET"])
def game_options_get():
    if not bot.is_running():
        return jsonify({"error": "Start the bot to load game settings."}), 400
    try:
        result = bot.request_game_settings("fetch_game_options")
        result["warnings"] = _game_settings_warnings()
        result["lawyers"] = _known_lawyers()
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/game-options", methods=["POST"])
def game_options_save():
    if not bot.is_running():
        return jsonify({"error": "Start the bot to save game settings."}), 400
    data = request.get_json(silent=True) or {}
    values = {"lawyer": str(data.get("lawyer", "")).strip()}
    for key, label in (("fee", "Case Fee"), ("aggvalue", "Default Agg Value")):
        v = _int_or_blank(data.get(key, ""))
        if v is None:
            return jsonify({"error": f"{label} must be a whole number."}), 400
        values[key] = v
    try:
        return jsonify(bot.request_game_settings("save_game_options", values=values))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/game-options/quit", methods=["POST"])
def game_options_quit():
    if not bot.is_running():
        return jsonify({"error": "Start the bot first."}), 400
    data = request.get_json(silent=True) or {}
    what = data.get("what")
    if what not in ("career", "training", "crew"):
        return jsonify({"error": "Unknown quit option."}), 400
    if data.get("confirm") is not True:
        return jsonify({"error": "Confirmation required."}), 400
    try:
        return jsonify(bot.request_game_settings("quit_game", what=what))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/navigate", methods=["POST"])
def navigate():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400
    bot.request_navigate(url)
    return jsonify({"ok": True})


def _sale_buyer_and_price(data: dict):
    """Validated (buyer, price) from a sale request, or (None, error message).
    The buyer must be a living player in the database; returns their exact name."""
    import player_db as _db
    name = (data.get("buyer") or "").strip().lower()
    buyer = next((p["username"] for p in _db.get_active_player_names()
                  if p["username"].lower() == name), None)
    if not buyer:
        return None, "Buyer is not a living player in the player database."
    price = _int_or_blank(data.get("price"))
    if not price or int(price) <= 0:
        return None, "Price must be a whole number above 0."
    return (buyer, int(price)), None


def _run_profile_task(kind: str, **params):
    try:
        return jsonify(bot.request_profile_task(kind, **params))
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or "The request failed — see the log."}), 500


@app.route("/sell_weapon", methods=["POST"])
def sell_weapon_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    weapon = (data.get("weapon") or "").strip()
    if not re.fullmatch(r"/weapons\.asp\?action=sell[a-z]*", url) or not weapon:
        return jsonify({"ok": False, "message": "Unknown weapon — refresh the profile."}), 400
    parsed, err = _sale_buyer_and_price(data)
    if err:
        return jsonify({"ok": False, "message": err}), 400
    buyer, price = parsed
    return _run_profile_task("sell_weapon", url=url, weapon=weapon, buyer=buyer, price=price)


@app.route("/cancel_weapon_sale", methods=["POST"])
def cancel_weapon_sale_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    return _run_profile_task("cancel_weapon_sale")


@app.route("/sell_vehicle", methods=["POST"])
def sell_vehicle_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    vid = str(data.get("vehicle_id") or "").strip()
    vehicle = (data.get("vehicle") or "").strip()
    if not vid.isdigit() or not vehicle:
        return jsonify({"ok": False, "message": "Unknown vehicle — refresh the profile."}), 400
    parsed, err = _sale_buyer_and_price(data)
    if err:
        return jsonify({"ok": False, "message": err}), 400
    buyer, price = parsed
    return _run_profile_task("sell_vehicle", vehicle_id=vid, vehicle=vehicle, buyer=buyer, price=price)


_WEAPON_DISPOSE_URL = re.compile(r"/weapons\.asp\?action=dispose\w*")
_WEAPON_ACTION_URL = re.compile(r"/weapons\.asp\?action=\w+(&id=\d+)?")


@app.route("/weapon_dispose_form", methods=["POST"])
def weapon_dispose_form_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not _WEAPON_DISPOSE_URL.fullmatch(url):
        return jsonify({"ok": False, "message": "Unknown weapon — refresh the profile."}), 400
    return _run_profile_task("fetch_dispose_weapon", url=url)


@app.route("/dispose_weapon", methods=["POST"])
def dispose_weapon_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    weapon = (data.get("weapon") or "").strip()
    wid = str(data.get("weapon_id") or "").strip()
    if not _WEAPON_DISPOSE_URL.fullmatch(url) or not weapon or (wid and not wid.isdigit()):
        return jsonify({"ok": False, "message": "Unknown weapon — refresh the profile."}), 400
    return _run_profile_task("dispose_weapon", url=url, weapon=weapon, weapon_id=wid)


@app.route("/weapon_action", methods=["POST"])
def weapon_action_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not _WEAPON_ACTION_URL.fullmatch(url):
        return jsonify({"ok": False, "message": "Unknown weapon action — refresh the profile."}), 400
    return _run_profile_task("weapon_link", url=url,
                             label=str(data.get("label") or "Weapon action")[:20],
                             weapon=str(data.get("weapon") or "")[:60])


@app.route("/apartment")
def apartment_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    return _run_profile_task("fetch_apartment")


@app.route("/apartment/close", methods=["POST"])
def apartment_close_route():
    if not bot.is_running():
        return jsonify({"ok": True, "message": ""})
    return _run_profile_task("close_apartment_tab")


@app.route("/apartment/money", methods=["POST"])
def apartment_money_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    amount = _int_or_blank(data.get("amount"))
    if mode not in ("stash", "grab"):
        return jsonify({"ok": False, "message": "Choose stash or grab."}), 400
    if not amount or not 0 < int(amount) <= 99_999_999:
        return jsonify({"ok": False, "message": "Amount must be a whole number from 1 to 99,999,999."}), 400
    return _run_profile_task("apartment_money", mode=mode, amount=int(amount))


@app.route("/hospital/check", methods=["POST"])
def hospital_check_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    return _run_profile_task("hospital_check")


@app.route("/hospital/bionics_install", methods=["POST"])
def hospital_bionics_install_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    bionic = (data.get("bionic") or "").strip()
    if not re.fullmatch(r"[A-Za-z]{1,20}", bionic):
        return jsonify({"ok": False, "message": "Choose a bionic — check the hospital first."}), 400
    return _run_profile_task("hospital_bionics_install", bionic=bionic)


@app.route("/hospital/sex_change", methods=["POST"])
def hospital_sex_change_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    return _run_profile_task("hospital_sex_change")


@app.route("/apartment/drugs", methods=["POST"])
def apartment_drugs_route():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    values = {}
    for name, raw in (data.get("values") or {}).items():
        v = _int_or_blank(raw)
        if not re.fullmatch(r"[sg][A-Za-z]+", str(name)) or v is None or int(v or 0) > 99_999:
            return jsonify({"ok": False, "message": f"Invalid amount for {name}."}), 400
        if v and int(v) > 0:
            values[name] = int(v)
    if not values:
        return jsonify({"ok": False, "message": "Enter at least one amount."}), 400
    return _run_profile_task("stash_drugs", values=values)


@app.route("/api/item_image/<key>")
def api_item_image(key):
    import item_images as _ii
    path = _ii.path_for_key(key)
    if not path:
        abort(404)
    return send_file(path)


@app.route("/api/players/names")
def api_player_names():
    import player_db as _db
    return jsonify({"players": _db.get_active_player_names()})


@app.route("/repair_vehicle", methods=["POST"])
def repair_vehicle_route():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    return _run_profile_task("repair_vehicle_ui")


@app.route("/tasks/check_warrants", methods=["POST"])
def tasks_check_warrants():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    try:
        warrants = bot.request_warrants(timeout=30.0)
        return jsonify({"warrants": warrants})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tasks/turn_in_warrant", methods=["POST"])
def tasks_turn_in_warrant():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json()
    url = data.get("url", "").strip()
    case_id = data.get("case_id", "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400
    bot.request_turn_in_warrant(url, case_id)
    return jsonify({"ok": True})




@app.route("/logs/list")
def logs_list():
    logs_dir = os.path.join(paths.data_dir(), "logs")
    files = []
    if os.path.isdir(logs_dir):
        files = sorted(
            [f for f in os.listdir(logs_dir) if f.endswith(".log")],
            reverse=True,
        )
    return jsonify({"files": files})


def _logs_dir() -> str:
    return os.path.join(paths.data_dir(), "logs")


@app.route("/logs")
def logs_index():
    logs_dir = _logs_dir()
    files = []
    if os.path.isdir(logs_dir):
        files = sorted(
            [f for f in os.listdir(logs_dir) if f.endswith(".log")],
            reverse=True,
        )
    if not files:
        return "<html><body style='font-family:sans-serif;color:#aaa;padding:20px'>No log files found.</body></html>"
    return logs_viewer(files[0])


@app.route("/logs/lines/<filename>")
def logs_lines(filename):
    logs_dir = _logs_dir()
    safe = os.path.basename(filename)
    path = os.path.join(logs_dir, safe)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    return jsonify({"lines": lines})


@app.route("/logs/<filename>")
def logs_viewer(filename):
    logs_dir = _logs_dir()
    files = []
    if os.path.isdir(logs_dir):
        files = sorted(
            [f for f in os.listdir(logs_dir) if f.endswith(".log")],
            reverse=True,
        )
    safe = os.path.basename(filename)
    if safe not in files:
        abort(404)
    path = os.path.join(logs_dir, safe)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    return render_template("log.html", filename=safe, log_files=files,
                           lines=lines, line_count=len(lines))



@app.route("/api/player_groups")
def api_player_groups():
    import player_db
    with player_db._lock:
        con = player_db._conn()
        try:
            rows = con.execute("SELECT DISTINCT group_name FROM players WHERE group_name != '' ORDER BY group_name COLLATE NOCASE").fetchall()
            return jsonify([r["group_name"] for r in rows])
        finally:
            con.close()


@app.route("/api/use_skill", methods=["POST"])
def api_use_skill():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json(silent=True) or {}
    skill = data.get("skill", "")
    if not skill:
        return jsonify({"error": "skill is required"}), 400
    from tasks.skills_task import SKILL_IDS
    if skill == "news_editor":
        params = {
            "_action_kind": "use_news_editor",
            "skill_id": SKILL_IDS["news_editor"],
            "target": data.get("target", "").strip(),
            "title": data.get("title", "").strip(),
            "event": data.get("event", "").strip(),
            "skill_name": "News Editor",
        }
    else:
        skill_id = SKILL_IDS.get(skill, "")
        if not skill_id:
            return jsonify({"error": f"Unknown skill: {skill}"}), 400
        params = {
            "skill_id": skill_id,
            "target": data.get("target", "").strip(),
            "skill_name": data.get("skill_name", skill),
        }
        if skill == "all_seeing_eye":
            params["update_respect"] = True
    bot.request_use_skill(params)
    return jsonify({"ok": True})


@app.route("/api/respect_targets")
def api_respect_targets():
    """Player Hub's respect target list for the Skills tab's Auto Respect Check."""
    import sync_client
    if not sync_client.hub_managed():
        return jsonify({"hub": False, "targets": []})
    try:
        return jsonify({"hub": True, "targets": sync_client.respect_list()})
    except Exception as e:
        return jsonify({"hub": True, "targets": [], "error": f"Could not reach Player Hub: {e}"})


@app.route("/api/scheduler")
def api_scheduler():
    return jsonify({"tasks": bot.get_scheduler_snapshot()})



@app.route("/api/available_earns")
def api_available_earns():
    import json as _json
    path = paths.earn_catalog_path()
    try:
        with open(path, encoding="utf-8") as f:
            return jsonify(_json.load(f))
    except Exception:
        return jsonify([])


@app.route("/api/earn_planner")
def api_earn_planner():
    import earn_planner as _ep
    _ep.sync_character(_current_character())
    c = cfg.load()
    planner = c.get("earn_planner", {})
    limits = planner.get("limits", {})
    active = c.get("earns", {}).get("earn_type", "")
    view = _ep.planner_view(limits, active, history=_ep.load_counts(c=c),
                            done=planner.get("done", {}),
                            waiting=bool(planner.get("waiting_for_earns")))
    view["character"] = planner.get("character", "")
    view["default_earn"] = planner.get("default_earn", "")
    view["earns_enabled"] = bool(c.get("earns", {}).get("enabled", False))
    view["history_enabled"] = bool(c.get("character_history", {}).get("enabled", False))
    view["history_interval"] = int(c.get("character_history", {}).get("refresh_interval_minutes", 30))
    return jsonify(view)


@app.route("/players")
def players_page():
    return render_template("players.html")


# ── Action history ───────────────────────────────────────────────────────────

_ACTION_FILTER_KEYS = ("character", "category", "kind", "result", "city", "q", "range", "since", "until")


def _action_filters() -> dict:
    return {k: request.args.get(k, "") for k in _ACTION_FILTER_KEYS}


def _current_character() -> str:
    return (bot.state.own_name if bot.state else "") or ""


@app.route("/actions")
def actions_page():
    # The action history now lives under the Activity Log section.
    return redirect("/")


@app.route("/api/actions/table")
def api_actions_table():
    """All-actions DataTable (server mode). The character and date range scope
    it; column filters, sort and search follow the table_query contract."""
    f = {k: request.args.get(k, "") for k in ("character", "range", "since", "until")}
    return jsonify(action_log.table(f, request.args))


@app.route("/api/actions/summary")
def api_actions_summary():
    data = action_log.summary(_action_filters())
    # Earn name -> the game's earn category (Secret, Crime, ...) so Bot History
    # can group earns like the character history Earn History table.
    groups = {}
    try:
        import executor
        import earn_planner
        for e in executor._load_earn_catalog():
            cat_ = e.get("category") or ""
            if not cat_:
                continue
            if e.get("label"):
                groups[e["label"]] = cat_
            sv = e.get("schedule_value")
            if sv and earn_planner.HISTORY_NAME.get(sv):
                groups[earn_planner.HISTORY_NAME[sv]] = cat_
    except Exception:
        pass
    data["earn_groups"] = groups
    return jsonify(data)


@app.route("/api/actions/characters")
def api_actions_characters():
    current = _current_character()
    chars = action_log.characters()
    died = {}
    try:
        import player_db
        with player_db._conn() as con:
            for r in con.execute("SELECT username, died_at FROM players WHERE died_at != ''"):
                died[r[0].lower()] = r[1]
    except Exception:
        pass
    for c in chars:
        c["current"] = c["name"] == current
        c["died_at"] = died.get(c["name"].lower(), "")
        if c["current"]:
            c["status"] = "current"
        elif c["died_at"]:
            c["status"] = "dead"
        elif c.get("status") == "active":
            c["status"] = "inactive"
        try:
            c["has_history"] = ch.has_saved(c["name"])
        except Exception:
            c["has_history"] = False
    return jsonify({"current": current, "characters": chars})


@app.route("/api/actions/logs")
def api_actions_logs():
    import action_log_import
    st = bot.state
    now = st._estimated_server_time() if st else None
    from datetime import datetime
    game_date = (now or datetime.now()).strftime("%Y-%m-%d")
    return jsonify({"logs": action_log_import.list_logs(), "current": _current_character(),
                    "game_date": game_date})


@app.route("/api/actions/import", methods=["POST"])
def api_actions_import():
    import action_log_import
    data = request.get_json(silent=True) or {}
    files = [f for f in (data.get("files") or []) if isinstance(f, str)]
    if not files:
        return jsonify({"error": "Select at least one log file."}), 400
    try:
        result = action_log_import.run_import(files, data.get("character", ""),
                                              dry_run=bool(data.get("dry_run")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(result)


@app.route("/war")
def war_page():
    wm = cfg.load().get("war_mode", {})
    sc = cfg.load().get("sync", {})
    if wm.get("mode") == "server" and sc.get("server_url"):
        return redirect(sc["server_url"].rstrip("/") + "/war")
    return render_template("war.html")


@app.route("/api/war/lists")
def api_war_lists():
    import war_mode
    st = war_mode.get_state()
    st["enabled"] = cfg.load().get("war_mode", {}).get("enabled", False)
    st["interval"] = cfg.load().get("war_mode", {}).get("monitor_interval_minutes", 5)
    st["running"] = bot.is_running()
    return jsonify(st)


@app.route("/api/war/add", methods=["POST"])
def api_war_add():
    import war_mode
    d = request.get_json(force=True) or {}
    name = d.get("name", "")
    ok, msg = war_mode.add_name(name, d.get("side", ""))
    if ok and bot.is_running():
        bot.request_ws_monitor(name.strip())  # immediate WS check for the new name
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/war/remove", methods=["POST"])
def api_war_remove():
    import war_mode
    d = request.get_json(force=True) or {}
    war_mode.remove_name(d.get("name", ""), d.get("side", ""))
    return jsonify({"ok": True})


@app.route("/api/war/set_whack_type", methods=["POST"])
def api_war_set_whack_type():
    import war_mode
    d = request.get_json(force=True) or {}
    war_mode.set_whack_type(d.get("name", ""), d.get("side", ""), d.get("whack_type", "Normal"))
    return jsonify({"ok": True})


@app.route("/api/war/set_whack_time", methods=["POST"])
def api_war_set_whack_time():
    import war_mode
    d = request.get_json(force=True) or {}
    war_mode.set_whack_time(d.get("name", ""), d.get("side", ""), d.get("time", ""))
    return jsonify({"ok": True})


@app.route("/api/war/set_interval", methods=["POST"])
def api_war_set_interval():
    d = request.get_json(force=True) or {}
    _ALLOWED_INTERVALS = {1, 2, 5, 10, 30, 60}
    minutes = int(d.get("minutes", 5) or 5)
    if minutes not in _ALLOWED_INTERVALS:
        minutes = min(_ALLOWED_INTERVALS, key=lambda x: abs(x - minutes))
    c = cfg.load()
    c.setdefault("war_mode", {})["monitor_interval_minutes"] = minutes
    cfg.save(c)
    return jsonify({"ok": True, "minutes": minutes})


@app.route("/api/war/test_webhook", methods=["POST"])
def api_war_test_webhook():
    import war_mode
    d = request.get_json(force=True) or {}
    url = (d.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "message": "No webhook URL provided."}), 400
    try:
        war_mode.send_discord_test(url)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 400


@app.route("/api/war/check", methods=["POST"])
def api_war_check():
    if not bot.is_running():
        return jsonify({"ok": False, "message": "Bot must be running to check."}), 400
    d = request.get_json(silent=True) or {}
    bot.request_ws_monitor((d.get("name") or "").strip() or None)
    return jsonify({"ok": True})


@app.route("/api/war/clear_events", methods=["POST"])
def api_war_clear_events():
    import war_mode
    war_mode.clear_events()
    return jsonify({"ok": True})


@app.route("/api/players")
def api_players():
    import player_db as _db
    import sync_client
    return jsonify({
        "players": _db.get_all_players(),
        "groups": _db.get_groups(),
        "hub_managed": sync_client.hub_managed(),
        "last_updated": _db.get_last_updated(),
        "active_count": _db.get_active_count(),
    })


@app.route("/api/player_image/<username>")
def api_player_image(username):
    import player_images as _pi
    path = _pi.path_for_username(username)
    if not path:
        abort(404)
    return send_file(path)


@app.route("/api/players/top_jobs")
def api_top_jobs():
    import player_db as _db
    from datetime import datetime, timezone
    TOP_JOBS = [
        "Hospital Director", "Fire Chief", "Bank Manager",
        "Funeral Director", "Chief Engineer", "Commissioner-General",
    ]
    now_utc = datetime.now(timezone.utc)
    all_p = _db.get_all_players()
    _RANK_JOBS = {"Commissioner-General"}
    holders = [p for p in all_p
               if (p.get("occupation") in TOP_JOBS or p.get("rank") in _RANK_JOBS)
               and p.get("active", 1)]
    result = []
    for p in holders:
        matched_job = p.get("rank") if p.get("rank") in _RANK_JOBS else p.get("occupation")
        history = _db.get_career_history(p["username"])
        duration_secs = None
        for entry in history:
            if entry.get("occupation") == p["occupation"] and entry.get("homecity") == p.get("homecity"):
                ts = entry.get("ts", "")
                if ts:
                    try:
                        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                        duration_secs = max(0, int((now_utc - dt).total_seconds()))
                    except Exception:
                        pass
                break
        result.append({
            "username": p["username"],
            "occupation": matched_job,
            "homecity": p.get("homecity", ""),
            "rank": p.get("rank", ""),
            "duration_secs": duration_secs,
        })
    return jsonify({"holders": result, "jobs": TOP_JOBS})


_CAREER_GROUPS = {
    "Hospital":     ["Nurse", "Doctor", "Surgeon", "Hospital Director"],
    "Fire":         ["Fire Fighter", "Fire Chief"],
    "Bank":         ["Bank Teller", "Loan Officer", "Bank Manager"],
    "Funeral":      ["Mortician Assistant", "Undertaker", "Mortician", "Funeral Director"],
    "Construction": ["Mechanic", "Technician", "Engineer", "Chief Engineer"],
    "Customs":      ["Inspector", "Supervisor", "Superintendent", "Commissioner-General"],
}
_OCC_TO_CATEGORY = {}
for _cat, _ranks in _CAREER_GROUPS.items():
    for _r in _ranks:
        _OCC_TO_CATEGORY[_r] = _cat


@app.route("/api/players/career_group")
def api_career_group():
    import player_db as _db
    occupation = request.args.get("occupation", "")
    city = request.args.get("city", "")
    category = _OCC_TO_CATEGORY.get(occupation)
    if not category or not city:
        return jsonify({"players": []})
    ranks_in_cat = _CAREER_GROUPS[category]
    rank_set = set(ranks_in_cat)
    all_p = _db.get_all_players()
    players = []
    for p in all_p:
        if not p.get("active", 1):
            continue
        if p.get("homecity") != city:
            continue
        p_occ = p.get("occupation", "")
        p_rank = p.get("rank", "")
        matched = p_occ if p_occ in rank_set else (p_rank if p_rank in rank_set else None)
        if not matched or matched == occupation:
            continue
        players.append({"username": p["username"], "occupation": matched})
    rank_order = {r: i for i, r in enumerate(ranks_in_cat)}
    players.sort(key=lambda x: (rank_order.get(x["occupation"], 99), x["username"]))
    return jsonify({"players": players})


@app.route("/api/players/<username>/history")
def api_player_history(username):
    import player_db as _db
    return jsonify({"history": _db.get_career_history(username)})


@app.route("/players/refresh", methods=["POST"])
def players_refresh():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running to refresh player list."}), 400
    count = pl.refresh()
    store = pl.load()
    return jsonify({"active_count": count, "last_updated": store.get("last_updated")})


@app.route("/api/case_work/check_target")
def api_case_work_check_target():
    """Friendly / Opps status of a player and which case work and payback
    settings would act on them."""
    import case_targets
    return jsonify(case_targets.explain(request.args.get("name", ""), cfg.load()))


# ── Bank history (Income > Banking > History / Bank Work) ────────────────────

def _bank_character() -> str:
    """?character=, else the logged-in character, else the newest one saved."""
    import bank_history
    ch_ = (request.args.get("character") or "").strip()
    if ch_:
        return ch_
    if bot.state and bot.state.own_name:
        return bot.state.own_name
    chars = bank_history.characters()
    return chars[0]["character"] if chars else ""


def _bank_filters() -> dict:
    f = {k: request.args.get(k, "") for k in ("range", "since", "until")}
    f["character"] = _bank_character()
    return f


@app.route("/api/bank/characters")
def api_bank_characters():
    import bank_history
    return jsonify({"characters": bank_history.characters(), "current": _bank_character(),
                    "staff": bool(bot.state and bank_history.is_bank_staff(bot.state)),
                    "running": bot.is_running()})


@app.route("/api/bank/summary")
def api_bank_summary():
    import bank_history
    data = bank_history.summary(_bank_filters())
    data["running"] = bot.is_running()
    data["kind_labels"] = bank_history.KIND_LABELS
    return jsonify(data)


@app.route("/api/bank/table")
def api_bank_table():
    import bank_history
    return jsonify(bank_history.table(_bank_filters(), request.args))


@app.route("/api/bank/export.csv")
def api_bank_export():
    import csv
    import io
    import bank_history
    f = _bank_filters()
    buf = io.StringIO()
    cols = ["server_time", "kind", "text", "counterparty", "amount", "balance", "bank", "account"]
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in bank_history.export_rows(f):
        w.writerow(r)
    from flask import Response
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f["character"] or "bank") + "_bank_history.csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.route("/api/bank/sync", methods=["POST"])
def api_bank_sync():
    import bank_history
    bank_history.request_sync()
    return jsonify({"ok": True, "running": bot.is_running()})


@app.route("/api/bank/work")
def api_bank_work():
    import bank_history
    data = bank_history.bankwork(_bank_character())
    data["running"] = bot.is_running()
    data["staff"] = bool(bot.state and bank_history.is_bank_staff(bot.state))
    return jsonify(data)


@app.route("/api/bank/work/refresh", methods=["POST"])
def api_bank_work_refresh():
    import bank_history
    bank_history.request_bankwork()
    return jsonify({"ok": True, "running": bot.is_running()})


@app.route("/api/bank/work/details", methods=["POST"])
def api_bank_work_details():
    import bank_history
    did = str((request.get_json(silent=True) or {}).get("id", ""))
    if not did.isdigit():
        return jsonify({"ok": False, "error": "bad id"}), 400
    bank_history.request_details(did)
    return jsonify({"ok": True, "running": bot.is_running()})


@app.route("/api/bank/work/client")
def api_bank_work_client():
    import bank_history
    return jsonify({"rows": bank_history.client_tx(_bank_character(), request.args.get("holder", ""))})


@app.route("/api/lawyer/clients")
def api_lawyer_clients():
    """Last client list read from the game, with open case counts per client."""
    import lawyer_clients
    data = lawyer_clients.load()
    counts = {}
    for cs in (bot.state.lawyer_case_details if bot.state else []) or []:
        k = (cs.get("suspect") or "").strip().lower()
        if k:
            counts[k] = counts.get(k, 0) + 1
    clients = [dict(cl, cases=counts.get(cl["name"].lower(), 0)) for cl in data.get("clients", [])]
    return jsonify({"clients": clients, "updated_at": data.get("updated_at") or 0,
                    "running": bot.is_running()})


@app.route("/api/lawyer/clients/refresh", methods=["POST"])
def api_lawyer_clients_refresh():
    import lawyer_clients
    lawyer_clients.request_refresh()
    return jsonify({"ok": True, "running": bot.is_running()})


@app.route("/players/set_field", methods=["POST"])
def players_set_field():
    locked = _hub_locked_response()
    if locked:
        return locked
    import player_db as _db
    data = request.get_json()
    _db.set_player_field(data["username"], data["field"], data.get("value", ""))
    return jsonify({"ok": True})


@app.route("/promo/bar_threads")
def promo_bar_threads():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running to fetch bar threads."}), 400
    try:
        result = bot.request_bar_threads(timeout=15.0)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _hub_locked_response():
    """With Player Hub configured the bot mirrors the hub: groups and player
    assignments are edited on the hub, so refuse local edits."""
    import sync_client
    if sync_client.hub_managed():
        return jsonify({"ok": False, "error": "Managed on Player Hub — edit it in the hub."}), 403
    return None


@app.route("/players/groups/create", methods=["POST"])
def players_groups_create():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json()
    ok = pl.create_group(data.get("name", "").strip(), data.get("color", "#888888"), data.get("group_type", "neutral"))
    return jsonify({"ok": ok, "error": "Name already exists." if not ok else None})


@app.route("/players/groups/delete", methods=["POST"])
def players_groups_delete():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json()
    pl.delete_group(data.get("name", ""))
    return jsonify({"ok": True})


@app.route("/players/groups/update_color", methods=["POST"])
def players_groups_update_color():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json(silent=True) or {}
    pl.update_group_color(data.get("name", ""), data.get("color", "#3498db"))
    return jsonify({"ok": True})


@app.route("/players/groups/update_type", methods=["POST"])
def players_groups_update_type():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json()
    import player_db as _db
    _db.update_group_type(data.get("name", ""), data.get("group_type", "neutral"))
    return jsonify({"ok": True})


@app.route("/players/groups/rename", methods=["POST"])
def players_groups_rename():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json(silent=True) or {}
    import player_db as _db
    old_name = data.get("old_name", "")
    new_name = data.get("new_name", "").strip()
    if not old_name or not new_name:
        return jsonify({"ok": False, "error": "Name cannot be empty."})
    ok = _db.rename_group(old_name, new_name)
    return jsonify({"ok": ok, "error": "Name already exists." if not ok else None})


@app.route("/api/players/group/<group_name>")
def api_players_by_group(group_name):
    import player_db as _db
    return jsonify({"players": _db.get_players_by_group(group_name)})


@app.route("/players/set_group", methods=["POST"])
def players_set_group():
    locked = _hub_locked_response()
    if locked:
        return locked
    data = request.get_json()
    pl.set_player_group(data["username"], data.get("group", ""))
    return jsonify({"ok": True})


@app.route("/tasks/travel_destinations")
def tasks_travel_destinations():
    method = request.args.get("method", "airport")
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    try:
        opts = bot.request_travel_dests(method, timeout=15.0)
        return jsonify({"destinations": opts})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/tasks/travel", methods=["POST"])
def tasks_travel():
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json()
    target = data.get("target_city", "").strip()
    method = data.get("method", "airport")
    if not target:
        return jsonify({"error": "target_city is required."}), 400
    bot.request_travel(target, method)
    return jsonify({"ok": True})


@app.route("/tasks/airport", methods=["GET"])
def tasks_airport_status():
    return jsonify({"task": bot.get_airport_task()})


@app.route("/tasks/airport", methods=["POST"])
def tasks_airport():
    """City > Airport tab: start a trip (own vehicle or flight), optionally
    retrying every 10 minutes while the airport is unavailable."""
    if not bot.is_running():
        return jsonify({"error": "Bot must be running."}), 400
    data = request.get_json() or {}
    target = (data.get("target_city") or "").strip()
    method = data.get("method", "airport")
    if method not in ("airport", "own_vehicle"):
        return jsonify({"error": "Unknown travel method."}), 400
    if not target:
        return jsonify({"error": "Select a destination."}), 400
    retry = bool(data.get("retry")) and method == "airport"
    bot.request_airport_task(target, method, retry)
    return jsonify({"ok": True, "task": bot.get_airport_task()})


@app.route("/tasks/airport/cancel", methods=["POST"])
def tasks_airport_cancel():
    bot.cancel_airport_task()
    return jsonify({"ok": True, "task": bot.get_airport_task()})


@app.route("/restart", methods=["POST"])
def restart():
    _restart_process(f"Restart {_who()}", bot.is_running())
    return jsonify({"ok": True})


def _restart_process(reason: str, start_bot: bool):
    """Stop the bot and relaunch this process in a background thread.
    start_bot: the relaunched process starts the bot again (pass whether it
    was running before, so a stopped bot stays stopped)."""
    import threading as _threading

    def _do_restart():
        import time as _time
        bot.stop(reason)
        # Wait for the bot thread to close Chrome — a lingering browser keeps
        # .browser_profile locked and the restarted bot can't launch.
        if not bot.wait_stopped(60):
            print("[restart] Bot thread did not stop within 60s — restarting anyway.")
        _time.sleep(0.5)
        # --noui: the open tab reloads itself once the server is back.
        # --start-bot: the bot was running, so the restarted one starts it again.
        argv = ([sys.executable] + [a for a in sys.argv if a not in ("--noui", "--start-bot")]
                + ["--noui"] + (["--start-bot"] if start_bot else []))
        if sys.platform == "win32":
            import subprocess as _sp
            _sp.Popen(argv)
            os._exit(0)
        else:
            # Werkzeug marks its listening socket inheritable; left open across
            # exec it keeps the port bound and the new server can't start.
            server_fd = os.environ.pop("WERKZEUG_SERVER_FD", None)
            if server_fd:
                try:
                    os.set_inheritable(int(server_fd), False)
                except OSError:
                    pass
            os.execv(sys.executable, argv)
    _threading.Thread(target=_do_restart, daemon=True).start()


@app.route("/check_update")
def check_update():
    if not _is_git_repo():
        return jsonify({"error": "Not a git repository."}), 400
    rc, out = _git_run("fetch", "origin")
    if rc != 0:
        return jsonify({"error": f"git fetch failed: {out}"}), 500
    rc, behind = _git_run("rev-list", "--count", "HEAD..origin/main")
    if rc != 0:
        return jsonify({"error": "Could not compare versions."}), 500
    count = int(behind.strip() or "0")
    if count == 0:
        return jsonify({"up_to_date": True, "commits_behind": 0})
    rc, log = _git_run("log", "--oneline", "HEAD..origin/main")
    return jsonify({"up_to_date": False, "commits_behind": count, "log": log})


@app.route("/apply_update", methods=["POST"])
def apply_update():
    if not _is_git_repo():
        return jsonify({"error": "Not a git repository."}), 400
    # Stop the bot first so nothing runs mid-update (and pip can replace
    # files a running browser would hold open). After a good update the
    # process restarts, starting the bot again only if it was running.
    was_running = bot.is_running()
    if was_running:
        bot.stop(f"Update {_who()}")
        if not bot.wait_stopped(60):
            print("[update] Bot thread did not stop within 60s — updating anyway.")

    def _fail(msg):
        # Nothing changed on disk that the old code can't run with: put the
        # bot back the way it was.
        if was_running and not bot.is_running():
            try:
                bot.start()
            except Exception as e:
                print(f"[update] Could not start the bot again: {e}")
        return jsonify({"error": msg, "restarted_bot": was_running}), 500

    # Older versions wrote the tracked available_earns.json at runtime; once
    # its contents live in earn_catalog.json, restore the seed so the dirty
    # file doesn't block the pull.
    if os.path.exists(paths.earn_catalog_path()):
        _git_run("checkout", "--", "available_earns.json")
    _, old_head = _git_run("rev-parse", "HEAD")
    rc, out = _git_run("pull", "--ff-only", "origin", "main")
    if rc != 0:
        return _fail(f"git pull failed: {out}")
    rc, changed = _git_run("diff", "--name-only", old_head, "HEAD")
    if rc != 0 or "requirements.txt" in changed.splitlines():
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
            capture_output=True, text=True, cwd=paths.resource_dir(), **_NO_WINDOW,
        )
        pip_out = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            return _fail(f"Update pulled, but installing dependencies failed:\n{pip_out[-2000:]}")
        out += "\n\nDependencies updated."
    _restart_process(f"Update {_who()}", was_running)
    return jsonify({"ok": True, "output": out, "was_running": was_running})


def load_plugins():
    """Import every .py file in <data dir>/plugins (gitignored, so it never
    ships with the bot). Lets one install add its own routes or features
    without changing the code everyone runs. A broken plugin is logged and
    skipped, never stops the bot."""
    import importlib.util
    import plugin_sync
    folder = plugin_sync.folder()
    if not os.path.isdir(folder):
        return []
    loaded = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".py") or name.startswith("_"):
            continue
        mod_name = f"plugin_{name[:-3]}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, os.path.join(folder, name))
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            loaded.append(name)
            plugin_sync.note_loaded(name[:-3], os.path.join(folder, name))
            print(f"[plugins] loaded {name}")
        except Exception as e:
            sys.modules.pop(mod_name, None)
            plugin_sync.note_error(name[:-3], f"Failed to load: {e}")
            print(f"[plugins] {name} failed to load: {e}")
    return loaded


def _start_after_restart():
    try:
        if not bot.is_running() and _cfg_credentials_ok():
            bot.start()
    except Exception as e:
        print(f"[restart] Could not start the bot again: {e}")


def _cfg_credentials_ok() -> bool:
    try:
        return cfg.credentials_present()
    except Exception:
        return True


def run():
    import config as _cfg
    port = int(_cfg.get_env_var("UI_PORT", "8080"))
    load_plugins()
    remote_control.start()
    import crash_share
    crash_share.start()
    if "--start-bot" in sys.argv:
        # Restarted (e.g. after an update) while the bot was running: start it again.
        import threading as _threading
        _threading.Timer(2.0, _start_after_restart).start()
    app.run(host="0.0.0.0", port=port, debug=False)

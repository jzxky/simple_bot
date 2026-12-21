"""
hub_state.py — The bot's game status, as shown on Player Hub's Remote page.

snapshot() picks the values the owner chose for the hub (card and details;
see the "Bot status on the hub's Remote page" doc). Times are sent as
seconds left at the moment of sending, so the hub can count down without
knowing the game's clock. Game credentials are not part of GameState and
never appear here.
"""

import time


def _secs_until(end, now_server) -> "int | None":
    if end is None or now_server is None:
        return None
    return max(0, int((end - now_server).total_seconds()))


def _epoch_left(t) -> "int | None":
    return None if t is None else max(0, int(t - time.time()))


def snapshot() -> dict:
    import bot
    s = bot.state
    now = s._estimated_server_time()
    running = bot.is_running()

    def timer(name):
        t = (s.timers or {}).get(name) or {}
        if t.get("ready"):
            return 0
        return _secs_until(t.get("end"), now)

    action_left = 0 if s.action_available() else _secs_until(s.action_timer_end, now)
    card = {
        "name": s.own_name, "rank": s.rank, "next_rank": s.next_rank, "rank_progress": s.rank_progress,
        "occupation": s.occupation, "home_city": s.home_city, "city": s.current_city,
        "dead": _dead(), "energy": s.energy,
        "in_hospital": bool(s.in_hospital), "hospital_left": _epoch_left(s.hospital_release_at),
        "clean_money": s.clean_money, "dirty_money": s.dirty_money,
        "action_left": action_left,
        "agg_pro": bool(s.agg_pro_active), "agg_pro_left": timer("aggpro") if s.agg_pro_active else None,
        "in_jail": bool(s.in_jail), "jail_left": s.jail_release_secs if s.in_jail else None,
        "running": running, "paused": bool(running and bot.is_paused()),
        "task": s.current_task, "error": s.last_error,
        "selected": _selected(),
    }
    details = {
        "health": s.health, "vehicle_health": s.vehicle_health, "bank": s.bank_balance,
        "earns_24h": s.earns_24h, "consumables_24h": s.consumables_24h,
        "consumables": dict(s.consumables or {}), "jail_consumables": dict(s.jail_consumables or {}),
        "timers": {n: timer(n) for n in sorted(s.timers or {})},
        "flight_left": _epoch_left(s.flight_departs_at),
        "jail_rank": s.jail_rank, "cs_owed": s.cs_sentence,
        "timer_held": bool(s.hold_action_timer), "auto_jail_hold": bool(s.auto_jail_hold),
        "logged_in": bool(s.logged_in),
        "agg_tab": s.agg_tab_crime if s.agg_tab_active else "",
        "snipe": bool(s.snipe_active), "drug_store_tab": bool(s.drug_store_tab_active),
        "agg_fails_30m": s.agg_fail_count(),
        "server_time": now.strftime("%H:%M:%S") if now else "",
        "page": (s.current_url or "").split("?")[0].rsplit("/", 1)[-1],
        "online": len(s.online_players or ()), "same_city": len(s.local_players or ()),
        "skills": sorted(s.available_skills or ()),
        "lawyer_cases": {c: len(v) if isinstance(v, (list, tuple, set, dict)) else v
                         for c, v in (s.lawyer_cases_by_city or {}).items()},
    }
    return {"card": card, "details": details}


def _label(options, value) -> str:
    for v, l in options:
        if v == value:
            return l
    return str(value or "")


def _selected() -> dict:
    """The earn, aggravated crimes and actions picked in the bot's settings,
    as the names its own pickers show ("Off" when that part is turned off)."""
    try:
        import config
        import earn_planner
        import panel_schema as ps
        c = config.load()
    except Exception:
        return {}
    earns, planner = c.get("earns") or {}, c.get("earn_planner") or {}
    labels = earn_planner._catalog_labels()

    def earn_name(v):
        if not v:
            return ""
        if v in labels:
            return labels[v]
        for e in earn_planner._load_catalog():
            if ps._earn_value(e) == v:
                return e.get("label") or v
        return str(v)

    def part(on, name, alt=()):
        # alt: (kind, name) pairs, e.g. ("Away", "Pickpocket"), shown as tags.
        return {"on": bool(on), "name": name if on else "Off", "alt": [list(x) for x in alt if on and x[1]]}

    if planner.get("enabled"):
        earn = part(earns.get("enabled", True), "Earn planner",
                    [("Default", earn_name(planner.get("default_earn")))])
    else:
        manual = (earns.get("earn_mode") or "auto") == "manual"
        earn = part(earns.get("enabled", True), earn_name(earns.get("earn_type")) or "None",
                    [("Mode", "Manual" if manual else "")])

    aggs = c.get("aggravated_crimes") or {}
    home = (aggs.get("primary") or {}).get("crime") or ""
    away = (aggs.get("away_crime") or {}).get("crime") or ""
    agg_alt = []
    if home == "hack" and away:
        kind = "Away + no targets" if aggs.get("fallback_to_away") else "Away"
        agg_alt.append((kind, _label(ps.AWAY_CRIMES, away)))
    agg = part(aggs.get("enabled", True), _label(ps.AGG_CRIMES, home) or "None", agg_alt)

    act = c.get("action") or {}
    atype, sub = act.get("type") or "", act.get("sub_option") or ""
    name = _label(ps.ACTIONS, atype) or "None"
    sub_label = _label(ps.ACTION_SUBS.get(atype, []), sub) if sub else ""
    if sub_label:
        name += f" · {sub_label}"
    away_type = (c.get("away_action") or {}).get("type") or ""
    fb = act.get("fallback_action") or ""
    act_alt = [("Away", _label(ps.AWAY_ACTIONS, away_type) if away_type else ""),
               ("Fallback", _label(ps.FALLBACK_ACTIONS, fb) if fb and atype in ps.FALLBACK_FOR else "")]
    action = part(act.get("enabled", True), name, act_alt)
    return {"earn": earn, "agg": agg, "action": action}


def _dead() -> bool:
    """A tab was redirected to dead.asp since the bot was last resumed."""
    try:
        import browser
        return bool(browser.dead_page_seen())
    except Exception:
        return False

"""
Case work target filter: who a PvP case work job (surgery, apartment, vault,
vehicle repair...) may be done for.

Modes (the Target dropdown on Earns > Case Work):
  all       — anyone
  friendly  — only players on the Friendly list
  opps      — only players on the Opps list
  none      — no-one (task off; legacy, only shown when already saved)

A player is Friendly when they are on War Mode's Friendlies list or in a
Friendly-type player group; Opps when they are on War Mode's Opps list or in an
Enemy-type player group. Names compare case-insensitively.
"""

import logging

log = logging.getLogger(__name__)

MODES = ("all", "friendly", "opps", "none")

# Old saved values from before the rename (Whitelist / Not Blacklist / Not Opps).
_LEGACY = {"whitelist": "friendly", "whitelist_only": "friendly",
           "not_blacklist": "all", "not_opps": "all"}


def normalize(mode) -> str:
    mode = _LEGACY.get(mode, mode)
    return mode if mode in MODES else "all"


def _war_side(name: str) -> "str | None":
    try:
        import war_mode
        low = name.lower()
        for side, n in war_mode.all_names():
            if (n or "").lower() == low:
                return side
    except Exception as e:
        log.warning("case_targets: war lists unreadable: %s", e)
    return None


def _group_type(name: str) -> str:
    try:
        import player_db
        con = player_db._conn()
        try:
            row = con.execute(
                "SELECT g.type FROM players p JOIN groups g ON g.name = p.group_name "
                "WHERE p.username = ? COLLATE NOCASE", (name,)
            ).fetchone()
            return (row[0] if row else "") or ""
        finally:
            con.close()
    except Exception as e:
        log.warning("case_targets: player groups unreadable: %s", e)
        return ""


def relation(name: str) -> "str | None":
    """'friendly', 'opps' or None for a player name."""
    name = (name or "").strip()
    if not name:
        return None
    side = _war_side(name)
    if side == "friendlies":
        return "friendly"
    if side == "opps":
        return "opps"
    gtype = _group_type(name)
    if gtype == "friendly":
        return "friendly"
    if gtype == "enemy":
        return "opps"
    return None


def relations_map() -> dict:
    """{lowercase name: 'friendly' | 'opps'} for every player with a relation,
    worked out the same way as relation() but in one pass (war lists win over
    group types)."""
    out = {}
    try:
        import player_db
        con = player_db._conn()
        try:
            rows = con.execute(
                "SELECT p.username, g.type FROM players p JOIN groups g ON g.name = p.group_name "
                "WHERE g.type IN ('friendly', 'enemy')"
            ).fetchall()
        finally:
            con.close()
        for username, gtype in rows:
            out[(username or "").lower()] = "friendly" if gtype == "friendly" else "opps"
    except Exception as e:
        log.warning("case_targets: player groups unreadable: %s", e)
    try:
        import war_mode
        for side, n in war_mode.all_names():
            if not n:
                continue
            if side == "friendlies":
                out[n.lower()] = "friendly"
            elif side == "opps":
                out[n.lower()] = "opps"
    except Exception as e:
        log.warning("case_targets: war lists unreadable: %s", e)
    return out


def allowed(name: str, mode) -> bool:
    mode = normalize(mode)
    if mode == "all":
        return True
    if mode == "none":
        return False
    rel = relation(name)
    if mode == "friendly":
        return rel == "friendly"
    return rel == "opps"


_TASK_LABELS = {
    "bionics": "Fit Bionics", "sex_change": "Sex Change", "flu": "Treat Flu",
    "recover": "Recover", "construct_apartment": "Construct Apartment",
    "repair_vehicle": "Repair Vehicle", "construct_vault": "Construct Vault",
}
_MODE_LABELS = {"all": "All", "friendly": "Friendly", "opps": "Opps", "none": "None"}
_PAYBACK_LABELS = {"everyone": "Everyone", "friendly": "Friendly",
                   "not_opps": "Not Opps", "nobody": "Nobody"}


def explain(name: str, cfg: dict) -> dict:
    """Why a player counts as Friendly / Opps / neither, and what the current
    case work and payback settings would do with them (Case Work tab's
    Check target box)."""
    name = (name or "").strip()
    out = {"name": name, "in_db": False, "relation": None, "reasons": [],
           "case_work": [], "payback": []}
    if not name:
        return out
    group = ""
    try:
        import player_db
        known = {u.lower(): u for u in player_db.get_usernames()}
        if name.lower() in known:
            out["name"] = name = known[name.lower()]
            out["in_db"] = True
            group = player_db.get_player_group(name)
    except Exception as e:
        log.warning("case_targets: player lookup failed: %s", e)

    side = _war_side(name)
    if side:
        out["reasons"].append("On the War Mode " + ("Friendlies" if side == "friendlies" else "Opps") + " list")
    if group:
        out["reasons"].append(f"In group '{group}' ({(_group_type(name) or 'neutral').capitalize()})")
    rel = out["relation"] = relation(name)

    cw = cfg.get("case_work", {})
    for career in ("hospital", "engineering"):
        for t in cw.get(career, {}).get("tasks", []) or []:
            if not isinstance(t, dict) or "target" not in t:
                continue
            mode = normalize(t.get("target"))
            out["case_work"].append({
                "task": _TASK_LABELS.get(t.get("type"), t.get("type")),
                "setting": _MODE_LABELS.get(mode, mode),
                "allowed": allowed(name, mode),
            })

    legacy = {"whitelist_only": "friendly", "not_blacklist": "not_opps"}
    torch = cfg.get("aggravated_crimes", {}).get("torch", {})
    for label, mode in (("Payback", cfg.get("payback_mode", "everyone")),
                        ("Torch Payback Public", torch.get("torch_payback_public", "everyone")),
                        ("Torch Payback Private", torch.get("torch_payback_private", "everyone"))):
        mode = legacy.get(mode, mode)
        ok = (mode == "everyone" or (mode == "friendly" and rel == "friendly")
              or (mode == "not_opps" and rel != "opps"))
        out["payback"].append({"task": label, "setting": _PAYBACK_LABELS.get(mode, mode), "allowed": ok})
    return out

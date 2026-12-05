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

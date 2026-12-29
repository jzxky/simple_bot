"""
Central domain configuration. Call set_domain() at bot startup before
any handlers run. All modules import BASE_URL from here.
"""

# The game answers on both domains. .com is behind Cloudflare; .net isn't,
# but was blocked for the bot in December 2026, so .com is the default.
DOMAINS = ("mafiamatrix.com", "mafiamatrix.net")
DEFAULT_DOMAIN = DOMAINS[0]

BASE_URL = "https://" + DEFAULT_DOMAIN


def set_domain(domain: str):
    global BASE_URL
    BASE_URL = f"https://{domain}"


def domain_from_config(c: dict) -> str:
    """The game domain chosen in Settings > Bot (misc.domain), .com by default."""
    d = str((c or {}).get("misc", {}).get("domain") or "").strip().lower()
    return d if d in DOMAINS else DEFAULT_DOMAIN

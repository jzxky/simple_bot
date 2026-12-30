"""
Parse travel destinations and whether each city is open or closed.

Two pages list destinations:
  - /travel/travel.asp (own vehicle): one <div class="city-container"> per city,
    holding a <div class="city-travel-container" id="<City>"> with a line like
        <p>This city has a lockdown status of <font color="red">Closed</font></p>
    and a way to depart. Since late Dec 2026 (checked live 2026-12-30) that is
    a POST form:
        <form action="depart.asp" method="post">
          <input type="hidden" name="vehicletravel" value="<City>">
          <a href="travel.asp" onclick="this.parentNode.submit(); ...">Travel</a>
        </form>
    Older pages used a GET depart.asp?destination=... link; both are parsed.
    A closed (locked-down) city still has a way to depart — entering it
    violates the lockdown — so the status line is what decides open/closed.
    The page also has a mobile list
    (#mm-travel-mobile) where a locked city's row has class "mm-locked" and a
    "LOCKDOWN" badge; it's used as a fallback when the status line is missing.
    It submits its own hidden form (#mm-travel-form, vehicletravel=<City>).
  - /travel/airport.asp (flights): <select name="destination"> with one <option>
    per city, labelled "<City> (Open)" (checked live 2026-12-01) and carrying
    data-costs / data-minutes. A disabled option or "closed"/"lockdown" in the
    label is treated as closed. Above it, a bookings table (Ticket Number /
    Destination / Name) lists the seats on the next flight; empty seats read
    "Available for booking". Once you hold a seat, your row shows
    "#<ticket> | <City> | <name>" and a "Cancel Booking" submit
    (name="action") appears in the bookings form, which comes BEFORE the
    booking form's "Book" submit (also name="action").
"""

import re

from bs4 import BeautifulSoup

_DEPART_RE = re.compile(r"depart\.asp\?destination=", re.I)
_DEPART_FORM_RE = re.compile(r"depart\.asp", re.I)
_CLOSED_RE = re.compile(r"\b(closed|lockdown)\b", re.I)
_LOCKDOWN_RE = re.compile(r"lockdown status of\s*(\w+)", re.I)


def _has_closed_marker(tag) -> bool:
    """True if the tag or any descendant carries a 'closed'/'locked' class."""
    for el in [tag, *tag.find_all(True)]:
        classes = el.get("class") or []
        if isinstance(classes, str):
            classes = [classes]
        if any("closed" in c.lower() or "locked" in c.lower() for c in classes):
            return True
    return False


def _lockdown_status(container) -> str:
    """'Open' / 'Closed' from the "lockdown status of ..." line, or ''."""
    m = _LOCKDOWN_RE.search(container.get_text(" ", strip=True))
    return m.group(1) if m else ""


def _mobile_locked(soup) -> "dict[str, bool]":
    """City (lower-cased) -> locked, from the #mm-travel-mobile radio list."""
    locked = {}
    mobile = soup.find(id="mm-travel-mobile")
    if not mobile:
        return locked
    for row in mobile.find_all("label", class_="mm-travel-row"):
        radio = row.find("input", attrs={"name": "mm-travel-dest"})
        if not radio or not radio.get("value"):
            continue
        classes = row.get("class") or []
        locked[radio["value"].strip().lower()] = (
            "mm-locked" in classes
            or row.find(class_="mm-travel-lockdown-badge") is not None
        )
    return locked


def parse_vehicle_destinations(html: str) -> "list[dict]":
    """Destinations on travel.asp.

    Returns [{"name", "open", "status", "href", "post", "can_depart",
    "reason"}]; status is the lockdown status text ("Open"/"Closed", "" if not
    shown), href the old GET depart link ("" when absent), post the
    vehicletravel value of the POST depart form ("" when absent), can_depart
    whether either is there, reason explains why a city is closed.
    Depart with submit_vehicle_depart().
    """
    soup = BeautifulSoup(html or "", "html.parser")
    mobile = _mobile_locked(soup)
    results = []
    for div in soup.find_all("div", class_="city-container"):
        inner = div.find("div", class_="city-travel-container")
        if not inner:
            continue
        name = (inner.get("id") or "").strip()
        if not name:
            continue
        link = inner.find("a", href=_DEPART_RE)
        href = link["href"] if link else ""
        post = ""
        for form in inner.find_all("form", action=_DEPART_FORM_RE):
            field = form.find("input", attrs={"name": "vehicletravel"})
            if field and (field.get("value") or "").strip():
                post = field["value"].strip()
                break
        if not post and not href and name.lower() in mobile and soup.find(id="mm-travel-form"):
            post = name
        can_depart = bool(href or post)
        status = _lockdown_status(inner)
        if status:
            reason = "" if status.lower() == "open" else f"lockdown status {status}"
        elif mobile.get(name.lower()):
            reason = "lockdown"
        elif not can_depart:
            reason = "no depart link"
        else:
            reason = ""
        results.append({"name": name, "open": not reason, "status": status,
                         "href": href, "post": post, "can_depart": can_depart,
                         "reason": reason})
    return results


# Submits travel.asp's own depart form for a city (the game rejects POSTs
# that weren't sent from the loaded page, so the form in the page is used).
_SUBMIT_DEPART_JS = """(city) => {
    const want = city.toLowerCase();
    for (const f of document.querySelectorAll('form')) {
        if (!/depart\\.asp/i.test(f.getAttribute('action') || '')) continue;
        const i = f.querySelector('input[name="vehicletravel"]');
        if (i && (i.value || '').trim().toLowerCase() === want) { f.submit(); return true; }
    }
    const mf = document.getElementById('mm-travel-form');
    const mi = mf && mf.querySelector('input[name="vehicletravel"]');
    if (mi) { mi.value = city; mf.submit(); return true; }
    return false;
}"""


def submit_vehicle_depart(page, dest: dict, base_url: str) -> bool:
    """Depart by own vehicle to a parse_vehicle_destinations() entry, on a
    page that is showing travel.asp. Submits the POST form (current game) or
    follows the old GET link. Returns False when there was nothing to submit."""
    if dest.get("post"):
        with page.expect_navigation(wait_until="domcontentloaded"):
            ok = page.evaluate(_SUBMIT_DEPART_JS, dest["post"])
            if not ok:
                raise RuntimeError(f"depart form for {dest['post']} not found on travel.asp")
        return True
    href = dest.get("href") or ""
    if not href:
        return False
    if href.startswith("http"):
        url = href
    elif href.startswith("/"):
        url = base_url + href
    else:
        url = base_url + "/travel/" + href
    page.goto(url, wait_until="domcontentloaded")
    return True


def parse_airport_destinations(html: str) -> "list[dict]":
    """Destinations in the airport.asp dropdown.

    Returns [{"name", "label", "open", "reason", "costs", "minutes"}].
    """
    soup = BeautifulSoup(html or "", "html.parser")
    sel = soup.find("select", attrs={"name": "destination"})
    if not sel:
        return []
    results = []
    for o in sel.find_all("option"):
        value = o.get("value", "")
        if not value or value == "0":
            continue
        label = o.get_text(strip=True)
        reason = ""
        if o.has_attr("disabled"):
            reason = "disabled in dropdown"
        elif _CLOSED_RE.search(label):
            reason = label
        elif _has_closed_marker(o):
            reason = "marked closed"
        results.append({
            "name": value,
            "label": label,
            "open": not reason,
            "reason": reason,
            "costs": o.get("data-costs", ""),
            "minutes": o.get("data-minutes", ""),
        })
    return results


_TICKET_RE = re.compile(r"^#\s*(\d+)$")


def parse_airport_bookings(html: str) -> "list[dict]":
    """Booked seats on the next flight, from the airport.asp bookings table.

    Returns [{"ticket", "destination", "name"}] for taken seats only.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    table = next((t for t in soup.find_all("table")
                  if "ticket number" in t.get_text(" ", strip=True).lower()), None)
    if not table:
        return []
    seats = []
    for tr in table.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue
        m = _TICKET_RE.match(cells[0])
        if not m:
            continue
        seats.append({"ticket": m.group(1), "destination": cells[1], "name": cells[2]})
    return seats


def airport_has_cancel_booking(html: str) -> bool:
    """True when airport.asp shows the "Cancel Booking" button (you hold a seat)."""
    soup = BeautifulSoup(html or "", "html.parser")
    return any((i.get("value") or "").strip().lower() == "cancel booking"
               for i in soup.find_all("input"))


def own_airport_booking(html: str, own_name: str) -> "dict | None":
    """The character's own seat on the next flight, or None.

    Matched by name in the bookings table. If the name is unknown but the
    Cancel Booking button is showing, a seat is held; destination is then
    unknown ("").
    """
    name = (own_name or "").strip().lower()
    if name:
        for seat in parse_airport_bookings(html):
            if seat["name"].strip().lower() == name:
                return seat
    if airport_has_cancel_booking(html):
        return {"ticket": "", "destination": "", "name": own_name or ""}
    return None


def airport_booking_result(html: str) -> "tuple[bool | None, str]":
    """Outcome of pressing Book: (True, msg) on "You have now booked a seat
    to <City>!", (False, msg) on a #fail message, (None, "") if neither."""
    soup = BeautifulSoup(html or "", "html.parser")
    for div in soup.find_all("div", id="success"):
        text = div.get_text(" ", strip=True)
        if "booked a seat" in text.lower():
            return True, text
    fail = soup.find("div", id="fail")
    if fail:
        return False, fail.get_text(" ", strip=True)
    return None, ""


def find_destination(dests: "list[dict]", city: str) -> "dict | None":
    """Case-insensitive lookup of a city in a parsed destination list."""
    city = (city or "").lower()
    return next((d for d in dests if d["name"].lower() == city), None)

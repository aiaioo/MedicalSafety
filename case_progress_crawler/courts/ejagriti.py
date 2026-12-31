"""Consumer commissions (national, state and district) listed on the e-Jagriti portal.

The cause-list page https://e-jagriti.gov.in/cause-list fills its "Commission" and
"CauseList For" drop-downs from a JSON API. Choosing a state there calls
getCommissionDetailsByStateId, which returns that state's state commission, circuit
benches and district commissions (one per district, plus numbered "additional" benches,
e.g. "Bangalore 2nd Additional"). The date of hearing on the page is not needed for this.

Which states are followed is data, not code: states.json (see states()).
"""

import json
import os
import re
from pathlib import Path

from . import log, make_session

API_URL = "https://e-jagriti.gov.in/services/master/master/v2/getCommissionDetailsByStateId"
USER_AGENT = "Mozilla/5.0 (compatible; case-progress-crawler)"
# The portal answers 403 to a request for its data that has no Referer (since 30 December 2026).
REFERER = "https://e-jagriti.gov.in/"
TIMEOUT = 60
# Seconds each job waits between requests. The portal was tried at 1 to 5 requests a second (cause lists, December 2026)
# with no errors or slowing; at 0.25 the daily crawl and a backfill running side by side stay under 5 together.
REQUEST_DELAY = float(os.environ.get("EJAGRITI_DELAY", "0.25"))

NATIONAL_COMMISSION = 1  # commissionTypeId
STATE_COMMISSION = 2
DISTRICT_COMMISSION = 3

STATES_FILE = Path(__file__).resolve().parent.parent / "states.json"
NATIONAL_STATE_ID = 0  # the portal lists the National Commission (NCDRC) under state id 0
NATIONAL_NAME = "National Consumer Disputes Redressal Commission"
STATE_NAME = "{state} State Consumer Disputes Redressal Commission"


def states():
    """The states followed, as states.json lists them. It is read afresh each time, so a state added to it is seen
    without restarting anything."""
    return json.loads(STATES_FILE.read_text(encoding="utf-8"))["states"]


def new_session():
    """A requests session for the portal's services."""
    session = make_session(USER_AGENT)
    session.headers["Referer"] = REFERER
    return session


def fetch_commissions(state_id):
    """All commissions of a state, as the portal returns them."""
    session = new_session()
    try:
        resp = session.get(API_URL, params={"stateId": state_id}, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()["data"]
    finally:
        session.close()


def district_city(name):
    """The city of a district commission or circuit bench, from its name: "SOUTH II" -> "South II", "CIRCUIT BENCH
    MADURAI", "BENCH JODHPUR", "SRINAGAR BENCH", "Additional DCF, Nagpur", "Krishna at Vijaywada", "Hyderabad-III" and
    "CHANDIGARH DISTRICT COMMISSION" -> the place alone."""
    city = re.sub(r"\b(Ii|Iii|Iv)\b", lambda m: m[0].upper(), " ".join(name.split()).title())  # "South II", not "South Ii"
    return re.sub(r"^(?:(?:(?:Circuit|Regional) )?Bench |Additional Dcf, |.+ At )|(?:-(?:I|II|III|IV)| Bench| District Commission)$", "", city)


def spelled(state, place):
    """A place as states.json's `spellings` for its state has it, where the portal's spelling is wrong."""
    return state.get("spellings", {}).get(place, place)


def bench_name(state, portal_name):
    """The full name of a circuit or regional bench of a State Commission, e.g. "CIRCUIT BENCH KALBURGI" of Karnataka
    -> "... (Kalaburagi Circuit Bench)"."""
    place = spelled(state, district_city(portal_name))
    kind = "Circuit Bench" if portal_name.upper().startswith("CIRCUIT BENCH") else "Bench"
    return f"{STATE_NAME.format(state=state['state'])} ({place} {kind})"


def state_courts(state):
    """Consumer courts of a state (an entry of states.json): the State Commission, its circuit benches (which list cases
    of their own) and every district commission. The State Commission is in the state's `capital`, as is any district
    commission whose name matches its `capital_pattern` ("Bangalore": Bangalore Urban, Bengaluru Rural, Bengaluru South
    and the additional benches); a circuit bench is in the city it is named after, and any other district commission
    in the city named after its district. The state commission and benches also get `portal_name`, what the portal
    calls the commission of a case filed there, and `full_name`, what the viewer shows for it."""
    courts = []
    for c in fetch_commissions(state["state_id"]):
        is_state = c["commissionTypeId"] == STATE_COMMISSION and not c["circuitAdditionBenchStatus"]
        is_bench = c["commissionTypeId"] == STATE_COMMISSION and bool(c["circuitAdditionBenchStatus"])
        if not (is_state or is_bench or c["commissionTypeId"] == DISTRICT_COMMISSION):
            continue
        name = " ".join(c["commissionNameEn"].split())
        in_capital = is_state or bool(state.get("capital_pattern") and re.search(rf"\b(?:{state['capital_pattern']})\b", name, re.IGNORECASE))
        full = STATE_NAME.format(state=state["state"]) if is_state else bench_name(state, name) if is_bench else None
        courts.append({
            "id": f"ejagriti-{c['commissionId']}",
            "name": f"{state['state']} State Commission" if is_state else name,
            "kind": "consumer state commission" if is_state else "consumer circuit bench" if is_bench else "consumer district commission",
            "city": state["capital"] if in_capital else spelled(state, district_city(name)),
            "state": state["state"],
            "source": API_URL + f"?stateId={state['state_id']}",
            "ejagriti_commission_id": c["commissionId"],
            "ejagriti_case_prefix": c["casePrefixText"],
            **({"portal_name": name, "full_name": full} if full else {}),
        })
    if not courts:
        log(f"ERROR: no {state['state']} consumer courts found; has the API changed?")
    return courts


def national_courts(seat):
    """The National Consumer Disputes Redressal Commission (NCDRC), listed with the state it sits in (`seat`, an entry
    of states.json)."""
    courts = []
    for c in fetch_commissions(NATIONAL_STATE_ID):
        if c["commissionTypeId"] != NATIONAL_COMMISSION:
            continue
        courts.append({
            "id": f"ejagriti-{c['commissionId']}",
            "name": f"{NATIONAL_NAME} (NCDRC)",
            "kind": "consumer national commission",
            "city": seat["capital"],
            "state": seat["state"],
            "source": API_URL + f"?stateId={NATIONAL_STATE_ID}",
            "ejagriti_commission_id": c["commissionId"],
            "ejagriti_case_prefix": c["casePrefixText"],
            "portal_name": "NCDRC",
            "full_name": NATIONAL_NAME,
        })
    if not courts:
        log("ERROR: no National Commission found; has the API changed?")
    return courts


def consumer_courts():
    """Every consumer court the crawler follows: those of the states in states.json, the National Commission with the
    state it sits in."""
    courts = []
    for state in states():
        courts += state_courts(state)
        if state.get("national_commission"):
            courts += national_courts(state)
    return courts


API_BASE = "https://e-jagriti.gov.in/services"


NO_CAUSELIST_MESSAGE = "CL Data not found"  # the portal's HTTP 400 for a day with no list published


def _get(session, path, **params):
    resp = session.get(f"{API_BASE}/{path}", params=params, timeout=TIMEOUT)
    if resp.status_code == 400 and NO_CAUSELIST_MESSAGE in resp.text:
        return {"data": None}
    resp.raise_for_status()
    return resp.json()


def fetch_causelist(session, commission_id, day):
    """The cause lists of all the court numbers of one commission for `day` (a date) -- the
    portal's "All" choice, which leaves courtId out of the request -- or None when none has
    been published. Returns the portal's rows (one per court number, with a "courtId") with
    each row's "clData" (a JSON string holding the listed cases) decoded into a "cases" list."""
    body = _get(session, "courtmaster/courtRoom/v1/getAllEjclData",
                commissionId=commission_id, clDate=day.isoformat())
    rows = body.get("data") or []
    out = []
    for row in rows:
        row = dict(row)
        row["cases"] = json.loads(row.pop("clData") or "[]")
        out.append(row)
    return out or None

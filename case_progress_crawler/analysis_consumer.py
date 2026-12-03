#!/usr/bin/env python3
"""Analyse the consumer cause lists downloaded by courts/consumer.py.

Stores the same four tables as analysis.py does for the KMC, plus advocates, for the court "consumer" (via progress_storage.py;
rebuilt from scratch on every run), so viewer.py can show them with `--court consumer`:
  enquiries        - everything, one object per case
  status           - one row per case: case_key, enquiry_id (the case number), status, date the status first appeared,
                     and the label (medical / not_medical / unclear, with the reason) that case_details.py gave the case
                     once its details were downloaded -- empty if they have not been (the viewer hides not_medical)
  parties          - one row per party: complainants and respondents (party_type as in analysis.py)
  timeline         - one row per case per cause-list date

Differences from the KMC data, because a cause list is only a schedule:
  * status is "listed" -- the case is on a cause list -- never open/disposed/dismissed, which the
    lists do not say. status_since is the date it first appeared.
  * each timeline row is a listing: its purpose is the stage printed on the list ("FOR DIRECTIONS",
    "FOR PRONOUNCEMENT OF ORDER", ...) with the court number and bench. There is no outcome text and no
    next date; the viewer then shows the next date the case was listed on. "held" means the date has passed.
  * the portal's per-case "dateOfHearing" field is kept in raw_text only; its meaning is not established.
  * advocates (named on the cause lists, and in each case's status once its details are downloaded) are
    stored in the advocates table, one row per case, side and advocate field as printed; viewer.py cleans the names.

Where a cause list was revised only the latest revision is used.

The work is done a batch at a time, so that its memory does not grow with the number of states: a state's cases are read, built
and written one commission's cause lists at a time (a State Commission with its circuit benches, whose cases move between
them, is one batch), each batch freed before the next is read. A state's tables are still replaced in one transaction.

Usage:  python analysis_consumer.py
"""

import re
import sys
from datetime import date

import progress_storage as storage
from analysis import party_type
from courts.ejagriti_case import transfers

COURT = "consumer"  # the analysed court of the first state, Karnataka; another state's is court_id(state)
DEFAULT_STATE = "Karnataka"

CASE_NO_RE = re.compile(r"(?P<prefix>.+)/(?P<serial>\d+)/(?P<year>\d{4})$")  # <prefix>/<serial>/<year>, the usual form
SHORT_YEAR_RE = re.compile(r"(?P<prefix>.+/[A-Za-z]+)/(?P<year>\d{2})/(?P<serial>\d+)$")  # <prefix>/<yy>/<serial>, the other way round
FIRST_YEAR = 1986  # the Consumer Protection Act: no case is older
BENCH_NUMBER_RE = re.compile(r"SC/CB\d+/(?P<state>\d+)/(?:RBT/)?(?P<rest>.+)")  # a case of a State Commission's circuit bench
TIME_RE = re.compile(r"\bAT\s+(\d{1,2}):(\d{2})\s*([AP])\.?\s*M", re.IGNORECASE)
# (tag, regex) for the stage printed on the list
STAGE_TAGS = [("admission", r"admission"), ("directions", r"direction"), ("order", r"pronouncement|\border\b"),
              ("arguments", r"argument"), ("evidence", r"evidence"), ("hearing", r"hearing")]

warnings = []


def warn(msg):
    warnings.append(msg)


def standard_number(number, this_year=None):
    """A case number as <prefix>/<serial>/<year>, or None if it cannot be read as one. Some cause lists write a case
    the other way round with a two-digit year -- SC/32/CC/15/81 is SC/32/CC/81/2015 -- often for a case that other
    lists give in the usual form, so both must come to the same number. A four-digit ending that is no possible year
    is a serial number of the short form: DC/555/CC/24/1030 is serial 1030 of 2024."""
    this_year = this_year or date.today().year
    m = CASE_NO_RE.fullmatch(number)
    if m and FIRST_YEAR <= int(m["year"]) <= this_year:
        return number
    m = SHORT_YEAR_RE.fullmatch(number)
    if m and 2000 + int(m["year"]) <= this_year:
        return f"{m['prefix']}/{int(m['serial'])}/{2000 + int(m['year'])}"
    return None


def number_before_transfer(number):
    """The State Commission number a circuit bench's case would have had before it was sent there -- SC/CB1/29/RBT/A/5/2023
    and SC/CB2/29/A/5/2023 both come from SC/29/A/5/2023 -- or None for any other number. A bench also numbers cases of
    its own the same way, so only the parties say whether it is the same case (courts/ejagriti_case.py transfers)."""
    m = BENCH_NUMBER_RE.fullmatch(number)
    return f"SC/{m['state']}/{m['rest']}" if m else None


def case_key(case_number):
    """Unique key: PREFIX_serial_year, e.g. DC/525/CC/763/2026 -> DC-525-CC_763_2026 (viewer.py splits on "_")."""
    m = CASE_NO_RE.fullmatch(case_number)
    if not m:
        raise ValueError(f"unrecognised case number: {case_number}")
    return f"{m['prefix'].replace('/', '-')}_{int(m['serial'])}_{m['year']}"


def source_name(cause_list):
    """How a cause list is named in the raw text of a hearing: <commission>/<date>[_<version>].json, as its file was."""
    suffix = "" if cause_list["version"] == 1 else f"_{cause_list['version']}"
    return f"{cause_list['commission_id']}/{cause_list['date']}{suffix}.json"


def read_labels(case_keys):
    """{case key: (label, reason)} from the classification of each of these cases whose details were downloaded."""
    return {k: (d["label"], d["reason"]) for k, d in storage.load_case_documents("classification.json", case_keys=case_keys).items()
            if "label" in d and "reason" in d}


def detail_advocates(status):
    """{"complainant": [...], "respondent": [...]} from a case's downloaded status (None if not downloaded)."""
    status = status or {}
    return {role: [a.strip() for a in status.get(f"{role}Advocate") or [] if isinstance(a, str) and a.strip()]
            for role in ("complainant", "respondent")}


def list_time(stage):
    m = TIME_RE.search(stage or "")
    if not m:
        return ""
    hour, minute, ampm = int(m[1]) % 12, m[2], m[3].upper()
    return f"{hour + (12 if ampm == 'P' else 0):02d}:{minute}"


def stage_tags(stage):
    return [tag for tag, pat in STAGE_TAGS if re.search(pat, stage or "", re.I)]


def names(items, field):
    return [i[field].strip() for i in items or [] if i.get(field) and i[field].strip()]


def ist_date(value):
    """YYYY-MM-DD of a portal date; a UTC timestamp like 2026-11-04T18:30:00.000Z is 5:30 ahead (2026-11-05, India)."""
    value = value or ""
    if "T" not in value:
        return value
    from datetime import datetime, timedelta
    return (datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S") + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")


def court_id(state):
    """The analysed court of a state's consumer commissions: "consumer" for Karnataka (as it always was), else "consumer-<state>"."""
    return COURT if state == DEFAULT_STATE else f"{COURT}-{re.sub(r'[^a-z0-9]+', '-', state.lower()).strip('-')}"


def commission_states():
    """{e-Jagriti commission id: state} from the stored court list."""
    return {c["ejagriti_commission_id"]: c.get("state") or DEFAULT_STATE
            for c in storage.load_courts().values() if c.get("ejagriti_commission_id")}


def commission_groups():
    """{state: [[commission id as stored, ...], ...]}: the commissions that have cause lists, in the batches they are analysed in.
    A State Commission and its circuit benches are one batch (a case sent to a bench goes on under a new number, found by
    comparing the two); every other commission is a batch of its own, as its case numbers are its own. A commission the
    court list does not know belongs to the first state, as in collect(). The batches of a state are in the order of the
    case keys they start with (a commission's case prefix, "DC/551/" -> "DC-551-"), which is the order a state's cases were
    written in when they were all sorted by key at once."""
    listed = storage.cause_list_commissions()
    known = {str(c["ejagriti_commission_id"]): c for c in storage.load_courts().values() if c.get("ejagriti_commission_id")}
    groups, state_level = {}, {}
    for cid in listed:
        court = known.get(cid)
        state = (court or {}).get("state") or DEFAULT_STATE
        prefix = ((court or {}).get("ejagriti_case_prefix") or "").replace("/", "-")
        if court and court.get("kind") in ("consumer state commission", "consumer circuit bench"):
            level = state_level.setdefault(state, [prefix, []])
            level[0] = min(level[0], prefix)
            level[1].append(cid)
        else:
            groups.setdefault(state, []).append((prefix, [cid]))
    for state, level in state_level.items():
        groups.setdefault(state, []).append(tuple(level))
    return {state: [ids for _, ids in sorted(batches)] for state, batches in groups.items()}


def collect(commission_ids=None):
    """{state: {case number: case}} from the cause lists (of these commissions only, if given), a list belonging to its
    commission's state."""
    states = commission_states()
    by_state = {}
    for cause_list in storage.iter_latest_cause_lists(commission_ids=commission_ids):
        doc, source = cause_list["doc"], source_name(cause_list)
        cases = by_state.setdefault(states.get(doc.get("ejagriti_commission_id"), DEFAULT_STATE), {})
        for row in doc["causelists"]:
            for c in row["cases"]:
                listed = " ".join((c.get("caseNumber") or "").split())
                number = standard_number(listed)
                if not number:
                    warn(f"{source}: unrecognised case number: {listed}")
                    continue
                key = case_key(number)
                case = cases.setdefault(number, {
                    "enquiry_id": number, "case_key": key, "case_type": c.get("caseTypeName") or "",
                    "commission": doc["commission"], "complainants": [], "respondents": [],
                    "advocates": {"complainant": [], "respondent": []}, "hearings": {}})
                list_date = ist_date(row.get("clDate") or doc["date"])
                # parties and advocates as of the latest list; the first-seen order is kept
                for field, listed in (("complainants", names(c.get("complainantList"), "complainant_name")),
                                      ("respondents", names(c.get("respondantList"), "respondant_name"))):
                    if list_date >= case.get("as_of", ""):
                        case[field] = listed
                for role, listed in (("complainant", names(c.get("complainantAdvocateList"), "advocate_name")),
                                     ("respondent", names(c.get("respondantAdvocateList"), "advocate_name"))):
                    case["advocates"][role] += [a for a in listed if a not in case["advocates"][role]]
                case["as_of"] = max(case.get("as_of", ""), list_date)
                stage = c.get("causelistTypeName") or ""
                bench = ", ".join(names(c.get("judgeName"), "judge_name"))
                court_no = c.get("courtRoomName") or ""
                raw = "\n".join(filter(None, [
                    f"[{source}]", f"case: {listed} ({c.get('caseTypeName') or ''})", f"court: {court_no}",
                    f"stage: {stage}", f"before: {bench}",
                    f"complainant: {'; '.join(names(c.get('complainantList'), 'complainant_name'))}",
                    f"respondent: {'; '.join(names(c.get('respondantList'), 'respondant_name'))}",
                    f"advocates: {'; '.join(names(c.get('complainantAdvocateList'), 'advocate_name'))}"
                    f" / {'; '.join(names(c.get('respondantAdvocateList'), 'advocate_name'))}",
                    f"date of hearing recorded on the list: {c.get('dateOfHearing') or ''}"]))
                case["hearings"].setdefault(list_date, {
                    "date": list_date, "stage": stage, "court": court_no, "bench": bench,
                    "time": list_time(stage), "sources": [source], "raw": raw})
    for cases in by_state.values():
        for moved, old in transfers(cases).items():
            merge_transferred(cases[old], cases.pop(moved))
    return by_state


def merge_transferred(case, moved):
    """Add to a case what the circuit bench it was sent to has listed of it, under its new number: its hearings (the
    bench's, on a day both listed), its advocates, and the parties if the bench's list is the later one."""
    case["hearings"].update(moved["hearings"])
    for role, listed in moved["advocates"].items():
        case["advocates"][role] += [a for a in listed if a not in case["advocates"][role]]
    if moved.get("as_of", "") >= case.get("as_of", ""):
        case.update(complainants=moved["complainants"], respondents=moved["respondents"], as_of=moved["as_of"])


def build(cases, today=None):
    today = today or date.today().isoformat()
    result = {}
    for number, c in sorted(cases.items(), key=lambda kv: kv[1]["case_key"]):
        hearings = []
        for d, h in sorted(c["hearings"].items()):
            purpose = h["stage"] + (f" -- court {h['court']}" if h["court"] else "") + (f", before {h['bench']}" if h["bench"] else "")
            tags = stage_tags(h["stage"])
            hearings.append({
                "date": d, "list": None, "list_title": h["stage"], "time": h["time"] or None,
                "time_source": "list heading" if h["time"] else None, "sources": h["sources"],
                "outcome": "", "next_date": None, "postponed_from": None, "next_stage": "",
                "raw": [h["raw"]], "next_stage_tags": [], "next_stage_details": {},
                "purpose": {"scheduled_on": d, "text": purpose, "tags": tags, "details": {}},
                "held": d < today})
        first, last = hearings[0]["date"], hearings[-1]["date"]
        result[number] = {"enquiry_id": number, "case_key": c["case_key"], "case_type": c["case_type"],
                          "commission": c["commission"], "complainants": c["complainants"], "respondents": c["respondents"],
                          "advocates": c["advocates"], "as_of": c["as_of"], "status": "listed", "status_since": first,
                          "first_seen": first, "last_seen": last, "hearings": hearings}
    return result


def analysis_rows(result):
    """(enquiries, rows) of one batch of built cases, as storage.replace_analysis_batches takes them."""
    party_rows = []
    for eid, r in result.items():
        for role, listed in (("complainant", r["complainants"]), ("respondent", r["respondents"])):
            for name in listed:
                party_rows.append([eid, name, party_type(name, role), role, r["as_of"], r["case_key"]])
    advocate_rows = []
    case_keys = [r["case_key"] for r in result.values()]
    statuses = storage.load_status_advocates(case_keys)
    for eid, r in result.items():
        details = detail_advocates(statuses.get(r["case_key"]))
        for role in ("complainant", "respondent"):
            seen = set()
            for source, listed in (("case_details", details[role]), ("cause_list", r["advocates"][role])):
                for a in listed:
                    if a not in seen:
                        seen.add(a)
                        advocate_rows.append([eid, r["case_key"], role, a, source])
    labels = read_labels(case_keys)
    status_rows = [[r["case_key"], eid, r["status"], r["status_since"], *labels.get(r["case_key"], ("", ""))] for eid, r in result.items()]
    timeline_rows = []
    for eid, r in result.items():
        for h in r["hearings"]:
            p = h["purpose"]
            timeline_rows.append([eid, h["date"], h["time"] or "", h["time_source"] or "", h["list"] or "",
                                  "yes" if h["held"] else "no", ", ".join(p["tags"]), p["text"],
                                  h["outcome"], h["next_date"] or "", h["postponed_from"] or "", "", "",
                                  "\n\n".join(h["raw"]), r["case_key"]])
    return result, {"status": status_rows, "parties": party_rows, "advocates": advocate_rows, "timeline": timeline_rows}


def main():
    for state, groups in sorted(commission_groups().items()):
        total = 0

        def batches():
            nonlocal total
            for ids in groups:
                found = collect(ids)
                if set(found) - {state}:
                    warn(f"commissions {ids} of {state} have cause lists of {sorted(set(found) - {state})}; those are not analysed here")
                result = build(found.get(state, {}))
                del found
                total += len(result)
                yield analysis_rows(result)  # the batch is written, and freed, before the next one is read

        storage.replace_analysis_batches(court_id(state), state, batches())
        print(f"{state}: {total} cases -> database ({court_id(state)})")
    for w in warnings:
        print("warning:", w, file=sys.stderr)


if __name__ == "__main__":
    main()

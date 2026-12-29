"""The voice assistant: the microphone button on the app's pages (static/voice/), which talks to Google's Gemini Live
API from the browser.

The Gemini key stays here; the browser gets a token good for one connection. The model reads the user's records through
the read-only tools below, which the browser calls with the user's own sign-in, so it sees only what the user may see,
and documents without what is blacked out on them. What the tools return is sent to Google, as is what the user says.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, g, jsonify, request

import ai_materials
import ai_web
import storage

log = logging.getLogger(__name__)
bp = Blueprint("voice", __name__, url_prefix="/api/voice")

TOKEN_URL = "https://generativelanguage.googleapis.com/v1alpha/auth_tokens"
MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview")
TOKENS_PER_HOUR = 60  # per user: one for each connection, and a long conversation reconnects
MAX_CHARS = 12_000  # of text in one tool's answer
MAX_SEARCH_PAGES = 800
MAX_SEARCH_SECONDS = 10
MAX_MATCHES = 40

_app = None  # app.py's VoiceHelpers
_issued: dict[int, list[float]] = {}
_issued_lock = threading.Lock()


class Refused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@bp.errorhandler(Refused)
def _refused(err):
    return jsonify({"error": str(err)}), err.status


def enabled() -> bool:
    """Whether the signed-in user gets the microphone button."""
    user = g.get("user")
    return bool(os.environ.get("GEMINI_API_KEY")) and user is not None and not user.is_guest and user.ai_user


@bp.before_request
def _only_voice_users():
    if not enabled():
        return jsonify({"error": "The voice assistant isn't available to this account."}), 403
    return None


def init(app, helpers) -> None:
    global _app
    _app = helpers
    app.register_blueprint(bp)
    app.context_processor(lambda: {"voice_enabled": enabled()})


@bp.route("/token", methods=["POST"])
def token():
    now = time.time()
    with _issued_lock:
        recent = [t for t in _issued.get(g.user.id, []) if now - t < 3600]
        if len(recent) >= TOKENS_PER_HOUR:
            raise Refused("The voice assistant has connected too many times in the last hour. Try again later.", 429)
        _issued[g.user.id] = recent + [now]
    at = datetime.now(timezone.utc)

    def stamp(delta):
        return (at + delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        answer = requests.post(TOKEN_URL, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=15,
                               json={"uses": 1, "expireTime": stamp(timedelta(minutes=30)),
                                     "newSessionExpireTime": stamp(timedelta(minutes=1))})
        answer.raise_for_status()
        name = answer.json()["name"]
    except (requests.RequestException, KeyError, ValueError) as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        log.warning("Could not get a Gemini token (%s, HTTP %s)", type(exc).__name__, status)
        raise Refused("Google didn't give a voice connection. Try again.", 502) from None
    return jsonify({"token": name, "model": MODEL, "user": g.user.id})


# -- what the user has ------------------------------------------------------------------------------------------------

def _material() -> tuple[list, list]:
    """(reports, documents) of the workspace picked in the title bar."""
    reports = _app.in_workspace("report", storage.list_reports(g.user.id))
    documents = _app.in_workspace("source", storage.list_documents(g.user.id))
    return reports, documents


def _of_cause(items: list, cause_id: str) -> list:
    cases = set(storage.list_case_ids_by_cause(cause_id))
    return [i for i in items if cause_id in i["cause_ids"] or cases & set(i["case_ids"])]


def library(args: dict) -> dict:
    causes, current = _app.workspace_causes()
    titles = {c["id"]: c["title"] or "Untitled cause" for c in causes}
    reports, documents = _material()

    def named(item, name):
        return {"id": item["id"], "name": name or "Untitled",
                "causes": [titles[c] for c in item["cause_ids"] if c in titles]}

    return {"current_cause": titles.get(current), "causes": list(titles.values()),
            "reports": [named(r, r["name"]) for r in reports][:200],
            "documents": [{**named(d, d["title"] or d["id"]), "description": d["description"][:200],
                           "kind": _app.normalize_type(d["type"])} for d in documents][:200]}


def _report(report_id) -> dict:
    if not isinstance(report_id, str) or storage.get_role(g.user.id, "report", report_id) is None:
        raise Refused("There is no such report.", 404)
    report = storage.get_report(report_id)
    if report is None:
        raise Refused("There is no such report.", 404)
    return report


def _marked(node: dict) -> dict:
    """The report with each snippet of a document replaced by words saying which page it was cut from."""
    if node.get("type") in ("image", "snippetRef"):
        found = _app.snippet_src.search(str((node.get("attrs") or {}).get("src", "")))
        words = {"type": "text", "text": f" [reference: document {found[1]} page {found[2]}] " if found else " [picture] "}
        return words if node["type"] == "snippetRef" else {"type": "paragraph", "content": [words]}
    if "content" in node:
        return {**node, "content": [_marked(c) for c in node["content"]]}
    return node


def _sections(report: dict) -> list[dict]:
    """ai_materials.report_sections, each with "heading": its place among the report's headings (None for what comes
    before the first), which is how the page finds it to scroll there."""
    sections = ai_materials.report_sections(_marked(report["doc"] or {}))
    number = 0
    for section in sections:
        section["heading"] = None
        if section["level"]:
            section["heading"], number = number, number + 1
    return sections


def report_outline(args: dict) -> dict:
    report = _report(args.get("report_id"))
    return {"name": report["name"], "sections": [
        {"section": i, "title": s["title"], "level": s["level"], "characters": len(s["text"])}
        for i, s in enumerate(_sections(report))]}


def read_report(args: dict) -> dict:
    report = _report(args.get("report_id"))
    sections = _sections(report)
    number = args.get("section")
    if number is None:
        title, text = "(whole report)", "\n".join(s["text"] for s in sections if s["level"] <= min(
            (x["level"] for x in sections if x["level"]), default=0))
    elif isinstance(number, (int, float)) and 0 <= int(number) < len(sections):
        title, text = sections[int(number)]["title"], sections[int(number)]["text"]
    else:
        raise Refused(f"The sections are numbered 0 to {len(sections) - 1}.")
    part = max(1, int(args.get("part") or 1))
    parts = max(1, -(-len(text) // MAX_CHARS))
    return {"name": report["name"], "section": title, "part": part, "parts": parts,
            "text": text[(part - 1) * MAX_CHARS:part * MAX_CHARS]}


def _document(doc_id) -> dict:
    if not isinstance(doc_id, str) or storage.get_role(g.user.id, "source", doc_id) is None \
            or storage.get_document_type(doc_id) is None:
        raise Refused("There is no such document.", 404)
    return {"id": doc_id, "title": storage.get_document_title(doc_id),
            "kind": _app.normalize_type(storage.get_document_type(doc_id))}


def document_info(args: dict) -> dict:
    doc = _document(args.get("doc_id"))
    return {**doc, "pages": _app.page_count(doc["id"])}


def _lines(doc_id: str, page: int, hidden: dict) -> str:
    # `hidden` is from _app.blackouts, whose page numbers are strings
    return "\n".join(run["t"] for run in _app.page_text(doc_id, page, hidden.get(str(page), ())) or [])


def read_document(args: dict) -> dict:
    doc = _document(args.get("doc_id"))
    count = _app.page_count(doc["id"])
    first = int(args.get("first_page") or 1)
    if not 1 <= first <= count:
        raise Refused(f"The document has pages 1 to {count}.")
    last = max(first, min(int(args.get("last_page") or first), count))
    hidden = _app.blackouts(doc["id"])
    pages, size = [], 0
    for number in range(first, last + 1):
        text = _lines(doc["id"], number, hidden)
        if pages and size + len(text) > MAX_CHARS:
            break
        size += len(text)
        pages.append({"page": number, "text": text[:MAX_CHARS] or "(no text on this page: a scan that hasn't been read)"})
    return {"title": doc["title"], "total_pages": count, "pages": pages}


# -- allegations, cases and the AI page's answers ---------------------------------------------------------------------

def _causes(args: dict) -> tuple[dict, list]:
    """({id: title} of the workspace's causes, the ids to look in: the current one unless all are asked for)."""
    causes, current = _app.workspace_causes()
    titles = {c["id"]: c["title"] or "Untitled cause" for c in causes}
    return titles, [current] if current in titles and not args.get("all_causes") else list(titles)


def _allegations(chosen: list) -> list:
    return [a for a in _app.in_workspace("allegation", _app.visible_allegations()) if a["cause_id"] in chosen]


def _cases(chosen: list) -> list:
    return [c for c in _app.in_workspace("case", storage.list_cases(g.user.id)) if c["cause_id"] in chosen]


def _jobs(chosen: list) -> list:
    """(cause id, row, content) of the AI page's questions, newest first."""
    jobs = [(cause, row, content) for cause in chosen for row, content in ai_web.visible_jobs(cause)]
    return sorted(jobs, key=lambda j: j[1]["created_at"], reverse=True)


def list_allegations(args: dict) -> dict:
    titles, chosen = _causes(args)
    return {"allegations": [
        {"allegation_id": a["id"], "title": a["title"] or "Untitled", "cause": titles.get(a["cause_id"]),
         "for": len(a["inculpatory"]), "against": len(a["exculpatory"])} for a in _allegations(chosen)][:200]}


def _allegation(allegation_id) -> dict:
    found = storage.get_allegation(allegation_id) if isinstance(allegation_id, str) else None
    if found is None or not (storage.get_role(g.user.id, "cause", found["cause_id"])
                             or storage.get_role(g.user.id, "allegation", allegation_id)):
        raise Refused("There is no such allegation.", 404)
    return found


def read_allegation(args: dict) -> dict:
    a = _allegation(args.get("allegation_id"))
    names = {r["id"]: r["name"] for r in storage.list_reports(g.user.id)}

    def evidence(items):
        return [{"item_id": e["id"], "text": e["text"][:2000],
                 **({"report_id": e["report_id"], "report": names[e["report_id"]]} if e["report_id"] in names else {})}
                for e in items][:60]

    return {"title": a["title"], "description": a["description"][:4000],
            "to_prove": [{"item_id": t["id"], "title": t["title"], "summary": t["summary"][:1500],
                          "evidence_item_ids": t["evidence_ids"]} for t in a["to_prove"]][:60],
            "evidence_for": evidence(a["inculpatory"]), "evidence_against": evidence(a["exculpatory"])}


def list_cases(args: dict) -> dict:
    titles, chosen = _causes(args)
    return {"cases": [{"case_id": c["id"], "name": c["name"], "court": c["court"], "case_number": c["case_number"],
                       "cause": titles.get(c["cause_id"]), "hearings": len(c["hearings"])} for c in _cases(chosen)][:200]}


def _case(case_id) -> dict:
    if not isinstance(case_id, str) or storage.get_role(g.user.id, "case", case_id) is None:
        raise Refused("There is no such case.", 404)
    found = storage.get_case(case_id)
    if found is None:
        raise Refused("There is no such case.", 404)
    return found


def read_case(args: dict) -> dict:
    case = _case(args.get("case_id"))
    tracker = _app.tracker_extras(case)
    hearings = sorted(case["hearings"], key=lambda h: h["date"], reverse=True)
    part = max(1, int(args.get("part") or 1))
    out, size = [[]], 0
    for h in hearings:  # in parts of about MAX_CHARS, latest first
        entry = {"hearing_id": h["id"], "date": h["date"], "title": h["title"], "summary": h["summary"][:2000],
                 "order_text": h["order_text"][:3000],
                 **{f"{kind}_document_ids": [d["doc_id"] for d in h[f"{kind}_docs"]
                                             if storage.get_role(g.user.id, "source", d["doc_id"])]
                    for kind in ("submitted", "received")}}
        length = len(str(entry))
        if out[-1] and size + length > MAX_CHARS:
            out.append([])
            size = 0
        out[-1].append(entry)
        size += length
    return {"name": case["name"], "court": case["court"], "case_number": case["case_number"],
            "location": case["court_location"], "our_side": case["case_role"], "summary": case["summary"][:3000],
            "parties": [{"side": p["side"], "name": p["name"]} for p in case["parties"]],
            "next_hearing": tracker["next_hearing"], "next_hearing_for": tracker["next_stage"],
            "part": part, "parts": len(out), "hearings_latest_first": out[part - 1] if part <= len(out) else []}


def list_ai_answers(args: dict) -> dict:
    titles, chosen = _causes(args)
    return {"questions_newest_first": [
        {"job_id": row["id"], "question": content["question"][:300], "state": row["state"],
         "asked": row["created_at"].date().isoformat(), "cause": titles.get(cause),
         "full_analysis": bool(content.get("full"))} for cause, row, content in _jobs(chosen)][:40]}


def _job(job_id) -> tuple:
    if isinstance(job_id, str):
        for found in _jobs(list(_causes({})[0])):
            if found[1]["id"] == job_id:
                return found
    raise Refused("There is no such question.", 404)


def _cites(citations: list) -> list:
    return [{"n": c.get("n"), "doc_id": c.get("doc_id"), "document": c.get("title"), "page": c.get("page"),
             "quote": str(c.get("quote", ""))[:300]} for c in citations]


def read_ai_answer(args: dict) -> dict:
    cause, row, content = _job(args.get("job_id"))
    out = {"question": content["question"][:2000], "state": row["state"], "cause_id": cause}
    why = ai_web.withheld(content)
    if why:
        return {**out, "withheld": why}
    answer = content.get("answer") or {}
    text = answer.get("text", "")
    findings = [{"finding_id": f["id"], "claim": f["claim"], "status": f["status"], "check": f["check"],
                 "detail": f["detail"][:1500], "sources": _cites(f["citations"])[:6]}
                for f in content.get("findings", [])] if content.get("full") else []
    part = max(1, int(args.get("part") or 1))
    pages, size = [[]], 0
    for finding in findings:
        length = len(str(finding))
        if pages[-1] and size + length > MAX_CHARS:
            pages.append([])
            size = 0
        pages[-1].append(finding)
        size += length
    parts = max(1, -(-len(text) // MAX_CHARS), len(pages))
    made = [{"report_id": r["id"], "name": r["name"]} for r in content.get("reports_made", [])]
    if content.get("report"):
        made.append({"report_id": content["report"]["id"], "name": content["report"]["name"]})
    return {**out, "part": part, "parts": parts,
            "answer": text[(part - 1) * MAX_CHARS:part * MAX_CHARS],
            "sources": _cites(answer.get("citations", [])) if part == 1 else [],
            "findings": pages[part - 1] if part <= len(pages) else [], "reports_written": made}


def search(args: dict) -> dict:
    words = [" ".join(str(w).split()).casefold() for w in (args.get("words") or []) if str(w).strip()][:10]
    if not words:
        raise Refused("Give the words to look for.")
    reports, documents = _material()
    only = args.get("id")
    if only:
        reports = [r for r in reports if r["id"] == only]
        documents = [d for d in documents if d["id"] == only]
    elif not args.get("all_causes"):
        current = _app.workspace_causes()[1]
        if current:
            reports, documents = _of_cause(reports, current), _of_cause(documents, current)
    matches, unsearched, started, pages_done = [], [], time.monotonic(), 0

    def look(text: str, where: dict) -> None:
        lines = text.split("\n")
        shown = -1  # the last line already given as part of a match
        for i, line in enumerate(lines):
            if i > shown and len(matches) < MAX_MATCHES and any(w in " ".join(line.split()).casefold() for w in words):
                matches.append({**where, "text": " ".join(lines[max(0, i - 1):i + 2])[:300]})
                shown = i + 1

    for item in reports:
        report = storage.get_report(item["id"])
        if report:
            sections = _sections(report)
            for number, section in enumerate(sections):
                # a section's text holds its subsections': look only at what is its own
                own, below = section["text"], sections[number + 1:number + 2]
                if below and section["level"] and below[0]["level"] > section["level"]:
                    own = own.split("\n" + below[0]["title"])[0]
                look(own, {"report_id": item["id"], "report": item["name"], "section": number,
                           "section_title": section["title"]})
    chosen = _causes(args if not only else {"all_causes": True})[1]
    for item in _allegations(chosen):
        if only in (None, "", item["id"]):
            look(f"{item['title']}\n{item['description']}", {"allegation_id": item["id"], "allegation": item["title"]})
            for kind, entry in [("to_prove", t) for t in item["to_prove"]] + [("for", e) for e in item["inculpatory"]] \
                    + [("against", e) for e in item["exculpatory"]]:
                look("\n".join(filter(None, (entry.get("title"), entry.get("summary"), entry.get("text")))),
                     {"allegation_id": item["id"], "allegation": item["title"], "kind": kind, "item_id": entry["id"]})
    for item in _cases(chosen):
        if only in (None, "", item["id"]):
            look(f"{item['name']}\n{item['summary']}", {"case_id": item["id"], "case": item["name"]})
            for h in item["hearings"]:
                look("\n".join((h["title"], h["summary"], h["order_text"])),
                     {"case_id": item["id"], "case": item["name"], "hearing_id": h["id"], "date": h["date"]})
    for _, row, content in _jobs(chosen):
        if only not in (None, "", row["id"]) or ai_web.withheld(content):
            continue
        where = {"job_id": row["id"], "ai_question": content["question"][:150]}
        look((content.get("answer") or {}).get("text", ""), where)
        for f in content.get("findings", []) if content.get("full") else []:
            look(f"{f['claim']}\n{f['detail']}", {**where, "finding_id": f["id"], "status": f["status"]})
    for item in documents:
        if len(matches) >= MAX_MATCHES:
            break
        count = _app.page_count(item["id"])
        hidden = _app.blackouts(item["id"])
        for number in range(1, count + 1):
            if pages_done >= MAX_SEARCH_PAGES or time.monotonic() - started > MAX_SEARCH_SECONDS:
                unsearched.append({"doc_id": item["id"], "title": item["title"], "from_page": number})
                break
            pages_done += 1
            look(_lines(item["id"], number, hidden), {"doc_id": item["id"], "document": item["title"], "page": number})
    return {"matches": matches, "more_matches_than_shown": len(matches) >= MAX_MATCHES,
            "not_searched": unsearched[:20],
            "note": "Scanned pages that haven't been read (OCR) have no text to search."}


TOOLS = {"library": library, "report_outline": report_outline, "read_report": read_report,
         "document_info": document_info, "read_document": read_document, "search": search,
         "list_allegations": list_allegations, "read_allegation": read_allegation, "list_cases": list_cases,
         "read_case": read_case, "list_ai_answers": list_ai_answers, "read_ai_answer": read_ai_answer}


@bp.route("/tool/<name>", methods=["POST"])
def tool(name):
    if name not in TOOLS:
        raise Refused("No such tool.", 404)
    args = request.get_json(silent=True)
    try:
        return jsonify(TOOLS[name](args if isinstance(args, dict) else {}))
    except (TypeError, ValueError):
        raise Refused("Those arguments aren't understood.") from None

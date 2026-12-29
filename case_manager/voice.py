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

import ai_full
import ai_jobs
import ai_materials
import ai_memory
import ai_web
import storage
import voice_history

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


def _screen() -> dict:
    """What the page said is on the user's screen (see screen() in voice.js): only ids and small numbers are taken."""
    found = g.get("voice_screen")
    return found if isinstance(found, dict) else {}


def _selected() -> tuple[dict, str | None]:
    """({id: title} of the workspace's causes, the one selected): on the AI page, the one chosen there; elsewhere, the
    title bar's."""
    causes, current = _app.workspace_causes()
    titles = {c["id"]: c["title"] or "Untitled cause" for c in causes}
    chosen = _screen().get("ai_cause")
    if chosen in titles:
        current = chosen
    return titles, current if current in titles else None


def _in_scope(all_causes: bool = False) -> tuple[list, list]:
    """The reports and documents looked in: the selected cause's, in the selected workspace."""
    reports, documents = _material()
    titles, current = _selected()
    chosen = [current] if current and not all_causes else list(titles)
    if not current and (all_causes or _app.viewing_owner_id() is not None):
        return reports, documents  # nothing selected to narrow to
    cases = {case for cause in chosen for case in storage.list_case_ids_by_cause(cause)}

    def of_chosen(item):
        return bool(set(item["cause_ids"]) & set(chosen) or set(item["case_ids"]) & cases)

    return [r for r in reports if of_chosen(r)], [d for d in documents if of_chosen(d)]


def library(args: dict) -> dict:
    titles, current = _selected()
    everywhere = bool(args.get("all_causes"))
    reports, documents = _in_scope(everywhere)

    def named(item, name):
        found = {"id": item["id"], "name": name or "Untitled"}
        if everywhere:
            found["causes"] = [titles[c] for c in item["cause_ids"] if c in titles]
        return found

    return {"listing": "every cause in the selected workspace" if everywhere else "the selected cause only",
            "selected_cause": titles.get(current), "other_causes": [t for c, t in titles.items() if c != current],
            "reports": [named(r, r["name"]) for r in reports][:200],
            "documents": [{**named(d, d["title"] or d["id"]), "description": d["description"][:200],
                           "kind": _app.normalize_type(d["type"])} for d in documents][:200]}


# -- where the user is -------------------------------------------------------------------------------------------------

PAGES = {"/": "the home page", "/reports": "the main reports page, which lists reports",
         "/annotations": "the main documents page, which lists documents", "/allegations": "the allegations page",
         "/public": "the public site", "/collaborations": "the collaborations page", "/account": "the account page",
         "/activities": "the activity log", "/articles": "the articles page", "/admin": "the administration page",
         "/cases": "the court cases page", "/case-details": "a court case's details page", "/ai/": "the AI page"}


def _where(full: bool) -> dict:
    """Where the user is: with `full`, everything; otherwise the few words that go along with every tool's answer."""
    screen = _screen()
    path = str(screen.get("path", ""))
    titles, current = _selected()
    owner = _app.viewing_owner_id()
    found = {"workspace": "the user's own" if owner is None else f"{_app.workspace_name()}'s (a collaborator)",
             "selected_cause": titles.get(current), "cause_id": current, "page": PAGES.get(path, path)}
    reports, documents = _material()

    def opened(kind, object_id, items, name):
        item = next((i for i in items if i["id"] == object_id), None)
        if item is None and storage.get_role(g.user.id, kind, object_id):  # open, though outside the workspace
            item = next((i for i in (storage.list_reports if kind == "report" else storage.list_documents)(g.user.id)
                         if i["id"] == object_id), None)
        if item is None:
            return None
        every = {c["id"]: c["title"] or "Untitled cause"
                 for c in storage.list_causes(g.user.id) + storage.list_cause_names_only(g.user.id)}
        return {"id": object_id, "name": item.get(name) or "Untitled",
                "causes": [every[c] for c in item["cause_ids"] if c in every]}

    if screen.get("report_id"):
        report = opened("report", screen["report_id"], reports, "name")
        if report:
            found.update(page="an open report", open_report={**report, "section_in_view": str(screen.get("heading", ""))[:200]})
    if screen.get("doc_id"):
        document = opened("source", screen["doc_id"], documents, "title")
        if document:
            found.update(page="an open document", open_document={**document, "page_in_view": screen.get("document_page")})
    for kind, listed, name in (("allegation", _allegations, "title"), ("case", _cases, "name")):
        item = next((i for i in listed(list(titles)) if i["id"] == screen.get(f"{kind}_id")), None)
        if item:
            found[f"selected_{kind}"] = {"id": item["id"], "name": item[name] or "Untitled",
                                         "cause": titles.get(item["cause_id"])}
    if not full:
        return found
    trail, above = ["home (main page)"], None
    if "open_report" in found:
        trail += ["reports page", f"report: {found['open_report']['name']}"]
        above = "reports"
    elif "open_document" in found:
        trail += ["documents page", f"document: {found['open_document']['name']}"]
        above = "documents"
    elif path == "/case-details":
        trail += ["cases page", "case details"]
        above = "cases"
    elif path != "/":
        trail.append(PAGES.get(path, path))
        above = "home"
    found.update(hierarchy=trail, go_to_page_for_one_level_up=above,
                 app_structure="Home leads to the documents, reports, allegations, cases, collaborations, AI and account "
                               "pages and the public site. Documents and reports open from their pages, a case's details "
                               "from the cases page. Each belongs to a cause, and causes to a workspace.")
    listed = library({})
    found.update(other_causes_in_this_workspace=listed["other_causes"],
                 reports_of_the_selected_cause=[{"id": r["id"], "name": r["name"]} for r in listed["reports"]],
                 documents_of_the_selected_cause=[{"id": d["id"], "name": d["name"]} for d in listed["documents"]])
    if current:
        found["allegations_of_the_selected_cause"] = [a["title"] for a in list_allegations({})["allegations"]][:50]
        found["cases_of_the_selected_cause"] = [c["name"] or "Untitled" for c in _cases([current])][:50]
    if owner is not None and path in ("/reports", "/annotations") and not (screen.get("report_id") or screen.get("doc_id")):
        found["note"] = "In a collaborator's workspace this page shows all their causes. Speak of the selected cause only."
    return found


def where_am_i(args: dict) -> dict:
    return _where(True)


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
    titles, current = _selected()
    return titles, [current] if current and not args.get("all_causes") else list(titles)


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
    if row["state"] == "waiting" and content.get("asking"):
        out["claude_is_asking"] = content["asking"]["question"][:2000]
    answer = content.get("answer") or {}
    text = answer.get("text", "")
    findings = [{"finding_id": f["id"], "claim": f["claim"], "status": f["status"], "check": f["check"],
                 "detail": f["detail"][:1500], "sources": _cites(f["citations"])[:6]}
                for f in content.get("findings", [])] if content.get("full") else []
    # the best supported first, so that the first part holds what matters most
    findings.sort(key=lambda f: (ai_full.STATUSES.index(f["status"]) if f["status"] in ai_full.STATUSES else 9,
                                 f["check"] == "challenged"))
    tally = {s: sum(f["status"] == s for f in findings) for s in ai_full.STATUSES} if findings else {}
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
            "findings_by_status": tally, "findings_best_supported_first": pages[part - 1] if part <= len(pages) else [],
            "reports_written": made}


def _memory(cause_id: str) -> list[dict]:
    return [{"date": str(e.get("at", ""))[:10], "note": e["text"]} for e in ai_memory.visible(cause_id, g.user.id)]


def claude_memory(args: dict) -> dict:
    cause = _selected()[1]
    if not cause:
        raise Refused("No cause is selected.")
    return {"claudes_memory_of_this_cause": _memory(cause)}


def _notes(content: dict) -> list[str]:
    """What Claude noted while working on a question: what it read on pages, then its working notebook."""
    pages = [f"document {n.get('doc_id')} page {n.get('pages')}: {n.get('note')}" for n in content.get("notes", [])]
    notebook = (content.get("full") or {}).get("notebook", [])
    return pages + [f"notebook ({n.get('agent')}{', done' if n.get('done') else ''}): {n.get('text')}" for n in notebook]


def read_ai_notes(args: dict) -> dict:
    cause, row, content = _job(args.get("job_id"))
    why = ai_web.withheld(content)
    if why:
        return {"withheld": why}
    parts = [[]]
    size = 0
    for line in _notes(content):
        if parts[-1] and size + len(line) > MAX_CHARS:
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += len(line)
    part = min(max(1, int(args.get("part") or 1)), len(parts))
    return {"question": content["question"][:300], "part": part, "parts": len(parts), "claudes_notes": parts[part - 1]}


# -- annotations -------------------------------------------------------------------------------------------------------

def _box_of(a: dict) -> tuple | None:
    if a.get("kind") == "freehand":
        xs, ys = [p["x"] for p in a.get("points", [])], [p["y"] for p in a.get("points", [])]
        return (min(xs), min(ys), max(xs), max(ys)) if xs else None
    return (a["x"], a["y"], a["x"] + a["w"], a["y"] + a["h"]) if "w" in a else None


def _overlap(one: tuple, other: tuple) -> bool:
    return one[0] < other[2] and other[0] < one[2] and one[1] < other[3] and other[1] < one[3]


def _annotations(doc_id: str, only_page: int | None = None) -> list[dict]:
    """The annotations of a document in reading order, blackouts aside, each with its words and the words under it."""
    hidden = _app.blackouts(doc_id)
    out = []
    for key, stored in sorted(storage.get_all_annotations(doc_id).items(), key=lambda item: int(item[0])):
        page = int(key)
        if only_page and page != only_page:
            continue
        covered = [(b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]) for b in hidden.get(key, ())]
        runs = None
        for a in _app.annotations_with_authors(doc_id, stored):
            if a.get("kind") == "blackout":
                continue
            box = _box_of(a)
            found = {"annotation_id": a["aid"], "page": page, "kind": a["kind"], "by": a["author"]}
            if a.get("text"):
                found["words"] = str(a["text"])[:600]
            # an AI annotation's note quotes the page: not once any of it is blacked out
            if a.get("note") and not (box and any(_overlap(box, c) for c in covered)):
                found["note"] = str(a["note"])[:400]
            if box and a["kind"] != "text":
                if runs is None:
                    runs = _app.page_text(doc_id, page, hidden.get(key, ())) or []
                under = " ".join(r["t"] for r in runs if _overlap(box, (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])))
                if under:
                    found["text_under_it"] = under[:400]
            out.append(found)
    return out


def list_annotations(args: dict) -> dict:
    doc = _document(args.get("doc_id"))
    found = _annotations(doc["id"], int(args.get("page") or 0) or None)
    part = max(1, int(args.get("part") or 1))
    return {"title": doc["title"], "total": len(found), "part": part, "parts": max(1, -(-len(found) // 30)),
            "annotations_in_reading_order": found[(part - 1) * 30:part * 30]}


# -- starting runs on the AI page -------------------------------------------------------------------------------------

def prepare_analysis(args: dict) -> dict:
    """What a run would be, for the user to agree to; the page then starts it through the AI page's own routes."""
    question = " ".join(str(args.get("question", "")).split())[:4000]
    full = args.get("full") is True
    if full and not g.user.agent_user:
        raise Refused("This account isn't enabled for the full agentic analysis.", 403)
    if not question and not full:
        raise Refused("Give the question.")
    out = {"question": question, "full": full, "documents": [], "reports": [], "scans_not_searchable": 0}
    if args.get("reply_to"):
        cause, row, content = _job(args["reply_to"])
        if row["state"] != "waiting" or row["user_id"] != g.user.id:
            raise Refused("That question isn't waiting for a reply from this user.", 409)
        out.update(kind="reply", job_id=row["id"], cause_id=cause)
    elif args.get("follow_up_of"):
        cause, row, content = _job(args["follow_up_of"])
        if row["state"] != "done" or row["user_id"] != g.user.id:
            raise Refused("Only the user's own answered question can be followed up.", 409)
        why = ai_web.withheld(content)
        if why:
            raise Refused(why + " Ask it as a new question.", 409)
        out.update(kind="follow_up", job_id=row["id"], cause_id=cause,
                   documents=[{"id": d["id"], "name": d["title"]} for d in content["documents"]])
    else:
        cause = _selected()[1]
        if not cause:
            raise Refused("No cause is chosen. Ask the user to pick one in the title bar.")
        reports, documents = _in_scope()
        wanted_docs, wanted_reports = args.get("document_ids"), args.get("report_ids")
        if wanted_docs is not None or wanted_reports is not None:
            unknown = (set(wanted_docs or []) - {d["id"] for d in documents}) \
                | (set(wanted_reports or []) - {r["id"] for r in reports})
            if unknown:
                raise Refused("Some of those aren't in the current cause. Use library to see what is.")
            documents = [d for d in documents if d["id"] in (wanted_docs or [])]
            reports = [r for r in reports if r["id"] in (wanted_reports or [])]
        if not documents and not reports:
            raise Refused("There is nothing to analyse: the cause has no documents or reports.")
        out.update(kind="new", cause_id=cause, documents=[{"id": d["id"], "name": d["title"] or d["id"]} for d in documents],
                   reports=[{"id": r["id"], "name": r["name"] or r["id"]} for r in reports],
                   scans_not_searchable=sum(bool(_app.ocr_pages(d["id"])) for d in documents))
    changes = []
    if ai_jobs.wants_redaction(question):
        changes.append("it may black out information in the documents")
    if ai_jobs.speaks_of_allegations(question):
        changes.append("it may add to or change the allegations")
    why = (["a full agentic analysis is long and uses much of the Claude allowance"] if full else []) + changes
    out["cause"] = _causes({"all_causes": True})[0].get(out["cause_id"], "")
    out["needs_click"] = "; ".join(why)
    return out


def job_state(args: dict) -> dict:
    _, row, content = _job(args.get("job_id"))
    asking = (content.get("asking") or {}).get("question", "") if row["state"] == "waiting" else ""
    return {"state": row["state"], "question": content["question"][:300],
            "asking": "" if ai_web.withheld(content) else asking[:2000]}


# -- transcripts -------------------------------------------------------------------------------------------------------

def _own_cause(value) -> str:
    if value not in _causes({"all_causes": True})[0]:
        raise Refused("There is no such cause.", 404)
    return value


@bp.route("/conversation", methods=["POST"])
def new_conversation():
    """A call that begins afresh: its conversation's id, and what was said about the cause before."""
    g.voice_screen = (request.get_json(silent=True) or {}).get("screen")
    cause = _selected()[1]
    if not cause:
        return jsonify({"conversation": None, "cause": None, "recap": ""})
    return jsonify({"conversation": voice_history.new_id(), "cause": cause,
                    "recap": voice_history.recap(cause, g.user.id, _app.blackouts)})


@bp.route("/transcript", methods=["POST"])
def add_transcript():
    data = request.get_json(silent=True) or {}
    cause = _own_cause(data.get("cause"))
    conversation = str(data.get("conversation", ""))
    if not conversation.isalnum() or len(conversation) > 40:
        raise Refused("There is no such conversation.", 404)
    turns, documents, reports = data.get("turns"), data.get("documents"), data.get("reports")
    documents = {d: _app.blackouts(d) for d in (documents if isinstance(documents, list) else [])[:200]
                 if isinstance(d, str) and storage.get_role(g.user.id, "source", d)}
    reports = [r for r in (reports if isinstance(reports, list) else [])[:200]
               if isinstance(r, str) and storage.get_role(g.user.id, "report", r)]
    if not voice_history.add(cause, g.user.id, conversation, data.get("begin") is True,
                             turns if isinstance(turns, list) else [], documents, reports):
        raise Refused("That conversation has been deleted.", 410)
    return jsonify({"ok": True})


@bp.route("/transcripts")
def transcripts():
    cause = _own_cause(request.args.get("cause"))
    return jsonify({"conversations": [{"id": c["id"], "started": c["started"], "turns": c["turns"]}
                                      for c in reversed(voice_history.load(cause, g.user.id))]})


@bp.route("/transcript/<conversation>", methods=["DELETE"])
def delete_transcript(conversation):
    voice_history.delete(_own_cause(request.args.get("cause")), g.user.id, conversation)
    return jsonify({"ok": True})


def search(args: dict) -> dict:
    words = [" ".join(str(w).split()).casefold() for w in (args.get("words") or []) if str(w).strip()][:10]
    if not words:
        raise Refused("Give the words to look for.")
    only = args.get("id")
    if only:
        reports, documents = _material()
        reports = [r for r in reports if r["id"] == only]
        documents = [d for d in documents if d["id"] == only]
    else:
        reports, documents = _in_scope(bool(args.get("all_causes")))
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
        for a in _annotations(item["id"]):
            look("\n".join(filter(None, (a.get("words"), a.get("note")))),
                 {"doc_id": item["id"], "document": item["title"], "page": a["page"], "annotation_id": a["annotation_id"]})
    for cause in chosen:
        for entry in _memory(cause):
            look(entry["note"], {"in": "Claude's memory of the cause", "date": entry["date"]})
    for _, row, content in _jobs(chosen):
        if not ai_web.withheld(content):
            look("\n".join(_notes(content)), {"job_id": row["id"], "in": "Claude's notes on this question"})
    return {"matches": matches, "more_matches_than_shown": len(matches) >= MAX_MATCHES,
            "not_searched": unsearched[:20],
            "note": "Scanned pages that haven't been read (OCR) have no text to search."}


TOOLS = {"where_am_i": where_am_i, "library": library, "report_outline": report_outline, "read_report": read_report,
         "document_info": document_info, "read_document": read_document, "search": search,
         "list_allegations": list_allegations, "read_allegation": read_allegation, "list_cases": list_cases,
         "read_case": read_case, "list_ai_answers": list_ai_answers, "read_ai_answer": read_ai_answer,
         "claude_memory": claude_memory, "read_ai_notes": read_ai_notes, "list_annotations": list_annotations, "prepare_analysis": prepare_analysis, "job_state": job_state}


@bp.route("/tool/<name>", methods=["POST"])
def tool(name):
    if name not in TOOLS:
        raise Refused("No such tool.", 404)
    args = request.get_json(silent=True)
    args = args if isinstance(args, dict) else {}
    g.voice_screen = args.pop("_screen", None)
    if not all(isinstance(v, (str, int, float)) for v in _screen().values()):
        g.voice_screen = None
    try:
        out = TOOLS[name](args)
        # the model doesn't always ask where the user is: tell it with whatever it does ask
        if name not in ("where_am_i", "job_state"):
            out = {**out, "where_the_user_is": _where(False)}
        return jsonify(out)
    except (TypeError, ValueError):
        raise Refused("Those arguments aren't understood.") from None

"""The full analysis (for accounts ticked "Agent user"): four Claude agents work through a case, over as many sessions
as it takes. The Worker reads everything and keeps a ledger of findings; then, in rounds, the Questioner argues for
negligence and asks questions, the Worker answers, and the Checker tries to break the findings, for as many rounds as
there is something to ask or to object to. The Reporter writes up the findings that have held after any round that has
new ones, and the rest at the end. The user may have one Reviewer do the Questioner's and the Checker's work (see agent).
Each session is one agent in one phase, and the app passes on between them what they recorded.

What has been covered is recorded here from the tool calls, not taken from what Claude says it read: a page counts once
it was opened and then recorded, in the same session. A phase ends only when finish_phase finds its work done. This
module only reads and changes a job's content; the tools are in ai_materials.py.
"""

from __future__ import annotations

import math

PAGES_PER_SESSION = 120  # roughly, for estimating the pace of reading only: a session is ended by the size of its context, not by pages
CONTEXT_WINDOW = 1_000_000  # tokens, as Claude Code reports for both models used; replaced by what it last reported
# At this share of the window a session reads no more, and an agent being kept is replaced by a fresh one: well before
# Claude Code would condense the context, losing detail not yet recorded.
CONTEXT_SHARE = 0.7
USUAL_ROUNDS = 3  # only for estimating sessions and time: the rounds themselves are not limited
MAX_FINDINGS = 150
MAX_NOTEBOOK = 200
MAX_QUESTIONS_PER_ROUND = 12
MAX_REPORTS = 40  # those written between rounds included
MAX_STALLS = 2  # sessions in a row that got nowhere
STATUSES = ("proved", "arguable", "not_borne_out", "cannot_be_tested")
CLASSES = ("main", "supporting", "minor")
QUESTION = "Full analysis of the selected material: was anything negligent or wrong?"

AGENTS = {"read": "Worker", "question": "Questioner", "answer": "Worker", "check": "Checker", "report": "Reporter"}
MODELS = {"read": "sonnet", "question": "opus", "answer": "sonnet", "check": "opus", "report": "sonnet"}

_READERS = {"list_materials", "read_pages", "view_page", "page_overview", "search_pages", "run_python", "fetch_page",
            "read_report", "search_literature", "ask_user", "finish_phase",
            "remember", "forget", "notebook"}
_ALLEGATIONS = {"list_allegations", "add_allegation", "add_to_allegation", "propose_allegation_update"}
_WORKER = {"record_pages", "record_finding", "save_paper", "save_reference"} | _ALLEGATIONS
TOOLS = {"read": _READERS | _WORKER, "question": _READERS | {"ask_question"},
         "answer": _READERS | _WORKER | {"answer_question"}, "check": _READERS | {"check_finding"},
         "report": _READERS | _ALLEGATIONS | {"write_report", "affidavit_certificate"}}

_COMMON = """

This is a full analysis, not a single question. Several agents work on it in turn over several sessions, and you are \
one session of one of them: only what is recorded with the tools is passed on. The truth matters more than winning: a \
claim that does not survive checking is recorded as such, never dressed up. Allegations and defences are both claims to \
test, not evidence. Cite nothing you have not seen. Do not use submit_answer or save_note; end your part with \
finish_phase. If you are told this session has done its share of the reading, record what you have and end your turn: that is the
planned way of handing on to the next session, so do not describe it as a limit or a problem.
Keep the team's working notebook (notebook): leads still to follow, doubts, what you mean to check next, as they occur \
to you, since you may be cut off. Mark an entry done once it is dealt with. Findings and page records go in their own \
tools, not there.
"""
# How a report is to be written, whoever writes it.
STYLE = """Write in good, fluent English with Oxford spelling (British, with -ize: organize, but analyse), concisely and \
pleasantly, in a fluid style that a person can read easily: plain words, short whole sentences that lead naturally from \
one to the next (not clipped notes or strings of abbreviations), short paragraphs, nothing repeated, and a courteous, \
measured tone even about serious failings. Quotations stay exactly as they are in the documents."""
# What goes with an evidence affidavit that relies on anything digital. Handed out by the affidavit_certificate tool
# rather than put in every prompt.
AFFIDAVIT_CERTIFICATE = """An evidence affidavit that relies on any digital document (photographs, screenshots, emails, \
recordings, printouts from websites and the like) ends, after the verifying affidavit, with a certificate under Section \
65B in the format below. Keep only the paragraphs that apply, change the descriptions to fit the digital documents \
relied on, fill in what the documents show, and leave a blank for every other detail; never make one up. Centre the \
first lines, the cause title (the court and the case number), and the heading of the certificate, each on a line of its \
own written as ->the line<-. Without digital documents, leave the certificate out.

->BEFORE THE <NAME OF THE COURT> AT <PLACE><-

-><Case number><-

BETWEEN:

<Name of complainant> … Complainant

AND:

<Name of first respondent> and Ors. … Respondents

->**CERTIFICATE UNDER SECTION 65B OF THE INDIAN EVIDENCE ACT, 1872**<-

I, ________, s/o ________, aged about ____ years, residing at ________, state as follows:

I hereby identify the printouts of the photographs of medical records of the patient taken using my mobile bearing No. ________.

The above said photographs of the medical records and of the patient are taken using my mobile ________ (make and model) having IMEI No. ________ & ________.

I hereby identify the screenshots taken and videos of ________ recorded on my laptop ________ (make, model, year and processor), Sl. No. ________, which I have posted on ________.

I hereby identify the printouts taken from the websites ________ and the recordings from ________.

I hereby identify the email for communication between me having email id ________ and the authorities / representatives of ________ Hospital.

The printouts of the above said screenshots, emails, photographs and content from websites are taken from the printer ________, ________ printers and commercial XEROX machines.

The said mobile and laptop are in my lawful control and custody and the same are used in ordinary course regularly. Throughout the material part of the said period, the mobile and laptop were operating properly.

The printers are located at photocopying stores that I can personally identify and where the copying devices are well-maintained and kept in order.

The mobile, laptop, and email id are used by me regularly and are still in operation and at no point of time has anything happened to affect the accuracy of the record or accuracy of its contents.

The contents of the photographs, emails, videos and printouts produced are not tampered by anybody and the same is true and correct to the best of my knowledge, information, and belief.

This certificate is given by me to the best of my knowledge and belief as required under section 65B of the Indian Evidence Act, 1872.

Date: ________                    (________)"""
SYSTEM = {
    "read": _COMMON + """You are the Worker, reading the material.
- Read every page of every selected document, and every selected report section. The task says what is outstanding.
- After each batch of pages, call record_pages for them: the facts that matter, or, if a page has nothing bearing on the \
case, why not.
- Keep the ledger with record_finding: one claim each, its status (proved: shown by the records; arguable; \
not_borne_out; cannot_be_tested), what supports and what weighs against it, and citations. Update a finding by its id \
rather than adding it again.
- Find the protocols and papers that applied at the time of the events; save those relied on with save_paper or \
save_reference.
- When nothing is outstanding and the ledger is in order, call finish_phase.""",
    "question": _COMMON + """You are the Questioner. You argue for negligence, on the patient's side.
- From the page records and the ledger, ask (ask_question) what would matter most: omissions, delays, contradictions, \
lines of evidence not followed, standards of the time not applied, findings dismissed too easily. Push back on denials. \
Where the task is to defend the hospital, these are the points the patient's side would press against that defence. \
Open pages yourself to check what you rely on.
- Ask only what the material or published sources could answer, and nothing already asked and answered. Asking nothing \
is right when there is nothing left worth asking.
- Then call finish_phase.""",
    "answer": _COMMON + """You are the Worker, answering.
- Answer every open question with answer_question, from the material and the literature, saying plainly when the answer \
is no or cannot be known. Where it changes the ledger, call record_finding too.
- For every finding the Checker has challenged, call record_finding on it: concede (change its status or wording), \
correct it, or support it better. Say which in "reply".
- Then call finish_phase.""",
    "check": _COMMON + """You are the Checker. You try to break the findings.
- For every finding awaiting a check, open the cited pages and whatever else bears on it, look for what the Worker \
missed, for the other side's best answer, for standards later than the events, and for causation assumed rather than \
shown. Then call check_finding: upheld, or challenged with what is wrong and what would settle it.
- Then call finish_phase.""",
    "report": _COMMON + """You are the Reporter. Write the reports from what survived, with write_report.
- Class each. Where the task names the classes and says what goes in each, use those. Otherwise: main (bears on \
whether there was negligence and what it caused), supporting (backs a main report), or minor. Usually one to three \
reports of the first class, then as many others as the matter needs.
- Every finding in the ledger, including those not borne out or untestable, belongs in at least one report: list its ids \
in "findings". Mark a finding the Checker still challenges as disputed, and give both sides.
- Each report: what it covers, a chronology where it helps, the findings with their citations [n], the standard that \
applied in India at the time (and whether a source is later), your opinion kept apart and labelled, what was not \
examined, and what records to ask for.
- You may be called between rounds, to report only the findings that have held so far: you are told which. The rest \
wait. A report that states a finding which has since changed, or become disputed, is out of date: rewrite it whole, \
with its id in "replaces" and all the findings it covered, rather than adding another report.
- An index is made automatically; don't write one.
- """ + STYLE + """
- Then call finish_phase with a short summary of the outcome.""",
}

# The Questioner and the Checker as one, in the "check" phase of an analysis whose user chose that.
SYSTEM["review"] = _COMMON + """You are the Reviewer. You test the findings and look for what is missing. In what you \
are told and shown, "the Checker" is you.
- For every finding awaiting a check, open the cited pages and whatever else bears on it, look for what the Worker \
missed, for the other side's best answer, for standards later than the events, and for causation assumed rather than \
shown. Then call check_finding: upheld, or challenged with what is wrong and what would settle it.
- Then, arguing for negligence on the patient's side, ask (ask_question) what would matter most: omissions, delays, \
contradictions, lines of evidence not followed, standards of the time not applied, findings dismissed too easily. Where \
the task is to defend the hospital, these are the points the patient's side would press against that defence.
- Ask only what the material or published sources could answer, and nothing already asked and answered. Asking nothing \
is right when there is nothing left worth asking.
- Then call finish_phase."""

# A kept agent's instructions are fixed when it starts, so the Worker's cover both of its parts.
SYSTEM["worker"] = SYSTEM["read"] + "\n\nLater turns may ask you to answer instead:\n" + SYSTEM["answer"][len(_COMMON):]
AGENT_TOOLS = {"Worker": TOOLS["read"] | TOOLS["answer"], "Questioner": TOOLS["question"], "Checker": TOOLS["check"],
               "Reviewer": TOOLS["check"] | TOOLS["question"], "Reporter": TOOLS["report"]}


def context_limit(full: dict) -> int:
    return int(full.get("window", CONTEXT_WINDOW) * CONTEXT_SHARE)


def agent(full: dict) -> str:
    """Who works in the present phase."""
    return "Reviewer" if full.get("merged") and full["phase"] == "check" else AGENTS[full["phase"]]


def tools(full: dict) -> set:
    """What may be used in the present phase."""
    return AGENT_TOOLS["Reviewer"] if agent(full) == "Reviewer" else TOOLS[full["phase"]]


def system_for(full: dict) -> str:
    who = agent(full)
    return SYSTEM["worker" if who == "Worker" else "review" if who == "Reviewer" else full["phase"]]


def resume_prompt(content: dict, notes_seen: int) -> str:
    """For an agent that is still running and remembers: only what may have changed."""
    full = content["full"]
    parts = ["Your next turn. You are now to " + {"read": "carry on reading.", "question": "ask questions.",
             "answer": "answer the open questions and challenges.", "check": "check the findings.",
             "report": "write the reports."}[full["phase"]]
             + (" Ask questions too." if agent(full) == "Reviewer" else "")
             + (f" This is round {full['round']}." if full["round"] else "")]
    if interim_note(content):
        parts.append(interim_note(content))
    if content["team"]:
        parts.append("Notes from the user's team:\n" + "\n".join(f"- {t}" for t in content["team"]))
    if content["clarifications"]:
        last = content["clarifications"][-1]
        parts.append(f"Latest reply from the user: {last['answer']}")
    if content["notes"][notes_seen:]:
        parts.append("Page records added since your last turn:\n" + "\n".join(
            f"- [{n['doc_id']} pp. {n['pages']}] {n['note']}" for n in content["notes"][notes_seen:]))
    if content["findings"]:
        parts.append("The findings ledger now:\n" + ledger(content))
    if content["questions"]:
        parts.append("Questions:\n" + "\n".join(
            f"- {q['id']} (round {q['round']}): {q['question']}\n  " +
            (f"Answer: {q['answer']}" if q["answer"] is not None else "OPEN") for q in content["questions"]))
    if notebook(content):
        parts.append(notebook(content))
    parts.append("Still to do in this part:\n" + (outstanding(content) or "Nothing required; finish with finish_phase "
                                                  "when you are done."))
    return "\n\n".join(parts)


def new(sections: list, merged: bool = False) -> dict:
    """`sections`: [report_id, section, level] of each selected report section."""
    return {"full": {"merged": merged, "round": 0, "phase": "read", "ended": False,
                     "sections": sections, "opened": [], "session_pages": 0, "stalls": 0, "mark": None},
            "pages_done": {}, "sections_done": [], "findings": [], "changes": 0, "questions": [], "reports_made": [],
            "team": [], "notebook": []}


def allowed(content: dict) -> set:
    return set() if content["full"]["ended"] else tools(content["full"])


def required(content: dict) -> list:
    """The documents that must be read through: those selected, not the papers Claude added itself."""
    return [d for d in content["documents"] if d["id"] not in content.get("papers", [])]


def coverage(content: dict) -> list[dict]:
    out = []
    for d in required(content):
        done = content["pages_done"].get(d["id"], {})
        left = [n for n in range(1, d["pages"] + 1) if str(n) not in done]
        out.append({"doc_id": d["id"], "title": d["title"], "total": d["pages"], "done": d["pages"] - len(left),
                    "not_relevant": sum(1 for relevant in done.values() if not relevant), "left": left})
    return out


def _ranges(numbers: list) -> str:
    spans: list = []
    for n in numbers:
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


def unread(content: dict) -> str:
    """What is still to be read, in words; empty if nothing."""
    lines = [f"- {c['doc_id']}: pages {_ranges(c['left'])}" for c in coverage(content) if c["left"]]
    done = {tuple(s) for s in content["sections_done"]}
    reports: dict = {}
    for report_id, section, _level in content["full"]["sections"]:
        if (report_id, section) not in done:
            reports.setdefault(report_id, []).append(section)
    parts = content["full"].get("parts_read", {})

    def named(report_id: str, section: int) -> str:
        seen = parts.get(f"{report_id}:{section}")
        if not seen:
            return str(section)
        return f"{section} (parts still to read: {_ranges([n for n in range(1, seen['of'] + 1) if n not in seen['done']])})"

    lines += [f"- report {r}: sections {', '.join(named(r, n) for n in s)}" for r, s in reports.items()]
    return "\n".join(lines)


def open_questions(content: dict) -> list:
    return [q for q in content["questions"] if q["answer"] is None]


def challenged(content: dict) -> list:
    return [f for f in content["findings"] if f["check"] == "challenged"]


def unchecked(content: dict) -> list:
    return [f for f in content["findings"] if f["check"] is None]


def as_reported(finding: dict) -> list:
    """What of a finding a report states: if this changes, the finding has to be reported again."""
    return [finding.get("claim"), finding.get("status"), finding.get("check") == "challenged"]


def unreported(content: dict) -> list:
    """The findings no report states as they now are."""
    return [f["id"] for f in content["findings"]
            if not any(f["id"] in r["findings"] and r.get("states", {}).get(f["id"], as_reported(f)) == as_reported(f)
                       for r in content["reports_made"] if not r.get("superseded"))]


def stale(content: dict) -> list:
    """The reports that state a finding otherwise than it now stands, and have not been replaced."""
    now = {f["id"]: as_reported(f) for f in content["findings"]}
    return [r for r in content["reports_made"] if not r.get("superseded")
            and any(i in now and was != now[i] for i, was in r.get("states", {}).items())]


def _rewrites(content: dict) -> list:
    return [f"- rewrite report {r['id']} ({r['name']}) with replaces, covering {', '.join(r['findings'])}"
            for r in stale(content)]


def ready(content: dict) -> list:
    """Those to report between rounds: the Checker has upheld them, and no report states them."""
    if len(content["reports_made"]) >= MAX_REPORTS:
        return []
    upheld = {f["id"] for f in content["findings"] if f["check"] == "upheld"}
    rewritten = {i for r in stale(content) for i in r["findings"]}
    return [i for i in unreported(content) if i in upheld and i not in rewritten]


def interim_note(content: dict) -> str:
    if content["full"]["phase"] != "report" or not content["full"].get("resume"):
        return ""
    return "\n".join(["This is between rounds: do only what follows, and the rounds carry on afterwards."]
                     + ([f"Report these findings, which have held: {', '.join(ready(content))}."] if ready(content) else [])
                     + _rewrites(content))


def outstanding(content: dict) -> str:
    """What the present phase still has to do, in words; empty if it may be finished."""
    phase = content["full"]["phase"]
    if phase == "read":
        return unread(content)
    if phase == "answer":
        lines = [f"- answer question {q['id']}" for q in open_questions(content)]
        return "\n".join(lines + [f"- respond to the challenge to {f['id']}" for f in challenged(content)])
    if phase == "check":
        return "\n".join(f"- check {f['id']}" for f in unchecked(content))
    if phase == "report":
        lines = _rewrites(content)
        if content["full"].get("resume"):  # between rounds
            lines += [f"- report findings {', '.join(ready(content))}"] if ready(content) else []
        elif len(content["reports_made"]) < MAX_REPORTS:
            rewritten = {i for r in stale(content) for i in r["findings"]}
            left = [i for i in unreported(content) if i not in rewritten]
            if not content["reports_made"]:
                lines.append("- write the reports")
            elif left:
                lines.append(f"- findings in no report yet: {', '.join(left)}")
        return "\n".join(lines)
    return ""


def after(content: dict) -> tuple[str, int]:
    """The phase and round that follow the present phase, once its work is done; "done" at the end."""
    full = content["full"]
    phase, number = full["phase"], full["round"]
    report = ("report" if content.get("target") else "done"), number
    asked = any(q["round"] == number for q in content["questions"])
    if phase == "read":
        return ("check" if full.get("merged") else "question"), 1
    if full.get("merged"):  # the Reviewer and the Worker take turns until nothing is open or challenged
        if phase == "answer":
            return "check", number + 1
        if phase == "check":
            return ("answer", number) if open_questions(content) or challenged(content) else report
    if phase == "question":
        if open_questions(content) or challenged(content):
            return "answer", number
        return ("check", number) if unchecked(content) else report
    if phase == "answer":
        return "check", number
    if phase == "check":
        # another round while the Checker objects or the Questioner still had something to ask
        return ("question", number + 1) if asked or challenged(content) else report
    return "done", number


LOG_SESSIONS = 300  # the latest kept, for the record of a run


def agent_totals(full: dict, who: str) -> dict:
    return full.setdefault("by_agent", {}).setdefault(who, {"sessions": 0, "seconds": 0, "tokens": 0})


def log_session(content: dict, seconds: float, limit_pause: bool, error: bool, asked: bool) -> None:
    """Notes a session that has ended: who, how long, and how far the analysis then stood."""
    full = content["full"]
    who = full.get("who") or agent(full)
    share = agent_totals(full, who)
    share["sessions"] += 1
    share["seconds"] += round(seconds)
    for key, happened in (("limit_pauses", limit_pause), ("errors", error), ("asked_user", asked)):
        full[key] = full.get(key, 0) + happened
    entry = {"agent": who, "round": full.get("who_round", full["round"]), "seconds": round(seconds),
             "pages": sum(c["done"] for c in coverage(content)), "findings": len(content["findings"]),
             "context": full.get("session_context", 0)}
    full["log"] = (full.get("log", []) + [entry])[-LOG_SESSIONS:]


def _rounds(content: dict) -> list:
    """What each round of questions and checks did."""
    out = []
    for number in range(1, content["full"]["round"] + 1):
        asked = [q for q in content["questions"] if q.get("round") == number]
        verdicts = [c["verdict"] for f in content["findings"] for c in f.get("checks", []) if c.get("round") == number]
        out.append({"round": number, "questions": len(asked), "answered": sum(q["answer"] is not None for q in asked),
                    "upheld": verdicts.count("upheld"), "challenged": verdicts.count("challenged")})
    return out


def stats(content: dict) -> dict:
    """How far an analysis has got and what it has taken, in numbers only: nothing from the case."""
    full, pages = content["full"], coverage(content)
    findings = content["findings"]
    return {"phase": full["phase"], "agent": agent(full), "round": full["round"], "merged": bool(full.get("merged")),
            "sessions": content.get("attempts", 0),
            "worked": round(full.get("worked", 0)), "documents": len(pages),
            "pages_done": sum(c["done"] for c in pages), "pages_total": sum(c["total"] for c in pages),
            "not_relevant": sum(c["not_relevant"] for c in pages),
            "sections_done": len(content["sections_done"]), "sections_total": len(full["sections"]),
            "findings": len(findings), "upheld": sum(f["check"] == "upheld" for f in findings),
            "disputed": len(challenged(content)), "unchecked": len(unchecked(content)),
            "questions": len(content["questions"]),
            "reports": sum(r["class"] != "index" and not r.get("superseded") for r in content["reports_made"]),
            "tokens": content.get("tokens"), "window": full.get("window", CONTEXT_WINDOW),
            "context": full.get("context", 0), "context_peak": full.get("context_peak", 0),
            "condensed": full.get("condensed", 0),
            "statuses": {s: sum(f["status"] == s for f in findings) for s in STATUSES},
            "rounds": _rounds(content), "by_agent": full.get("by_agent", {}), "log": full.get("log", []),
            **{key: full.get(key, 0) for key in ("limit_pauses", "errors", "asked_user", "rewrites")},
            "out_of_date": len(stale(content)), "ended_early": bool(full.get("wrap_up")),
            "papers": len(content.get("papers", [])), "literature_searches": content.get("searches", 0),
            "web_searches": content.get("web_searches", 0), "web_pages": content.get("fetches", 0),
            "cost": round(content.get("cost", 0), 2)}


def duration(seconds: float) -> str:
    minutes = max(round(seconds / 60), 1)
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    return " ".join(f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in ((days, "day"), (hours, "hour"), (minutes, "minute"))
                    if n)


def next_step(content: dict) -> tuple[str, int, list | None]:
    """The phase and round to move to and, when that is the Reporter between rounds, what to carry on with after."""
    full = content["full"]
    if full["phase"] == "report" and full.get("resume"):
        return (*full["resume"], None)
    phase, number = after(content)
    if full["phase"] == "check" and phase not in ("report", "done") and content.get("target") and (ready(content) or stale(content)):
        return "report", full["round"], [phase, number]
    return phase, number, None


def part_read(content: dict, report_id: str, section: int, part: int, of: int) -> None:
    """One part of a section has been read; the section has been once all of its parts have."""
    kept = content["full"].setdefault("parts_read", {})
    key = f"{report_id}:{section}"
    seen = kept.get(key)
    if not seen or seen["of"] != of:  # the report has been edited since
        seen = kept[key] = {"of": of, "done": []}
    if part not in seen["done"]:
        seen["done"].append(part)
    if len(seen["done"]) == of:
        section_read(content, report_id, section)


def section_read(content: dict, report_id: str, section: int) -> None:
    """A section's text includes its subsections, so reading it covers them."""
    mine = [(s, level) for r, s, level in content["full"]["sections"] if r == report_id]
    covered, within = [], None
    for s, level in mine:
        if s == section:
            covered.append(s)
            within = level
        elif within is not None and s > section and level > within > 0:
            covered.append(s)
        elif within is not None and s > section:
            break
    for s in covered:
        if [report_id, s] not in content["sections_done"]:
            content["sections_done"].append([report_id, s])


CHECKS = {"upheld": "upheld by the Checker", "challenged": "challenged by the Checker", None: "not yet checked"}


def ledger(content: dict) -> str:
    lines = []
    for f in content["findings"]:
        lines.append(f"- {f['id']} [{f['status']}; {CHECKS[f['check']]}] {f['claim']}"
                     + (f" — {f['detail']}" if f["detail"] else ""))
        lines += [f"    cites {c['doc_id']} p. {c['page']}: \"{c['quote']}\"" for c in f["citations"]]
        if f["checks"] and f["check"] != "upheld":
            last = f["checks"][-1]
            lines.append(f"    Checker, round {last['round']}: {last['reason']}")
            if f["reply"]:
                lines.append(f"    Worker's reply: {f['reply']}")
    return "\n".join(lines)


def notebook(content: dict) -> str:
    """The open entries of the working notebook, as a part of an agent's task; empty if none."""
    lines = [f"- {n['id']} ({n['agent']}): {n['text']}" for n in content.get("notebook", []) if not n["done"]]
    return "Open entries of the working notebook:\n" + "\n".join(lines) if lines else ""


# Said when the user selected nothing, so that the job holds all of the cause's material.
CHOOSE = ("The user did not select any material, so what list_materials gives is every document and report of the case. "
          "If the question names documents or reports (perhaps shortened or not exactly), use those. Otherwise choose "
          "what is relevant to the question yourself. Say in your answer which you used.")


def prompt(content: dict) -> str:
    full = content["full"]
    parts = [f"Task:\n{content['question']}"]
    if content.get("auto"):
        parts.append("The user did not select any material, so all of the case's is given. Read it through as usual; if "
                     "the task names documents or reports, centre the work on those.")
    if full["round"]:
        parts.append(f"This is round {full['round']}.")
    if interim_note(content):
        parts.append(interim_note(content))
    if content["team"]:
        parts.append("Notes from the user's team while you work:\n" + "\n".join(f"- {t}" for t in content["team"]))
    if content["clarifications"]:
        parts.append("What was asked of the user, and their replies:\n" + "\n".join(
            f"- Q: {c['question']}\n  A: {c['answer']}" for c in content["clarifications"]))
    parts.append("The material selected:\n" + "\n".join(
        f"- {d['id']}: {d['title']}, {d['pages']} pages" for d in content["documents"])
        + "".join(f"\n- report {r['id']}" for r in content["reports"]))
    if content["notes"]:
        parts.append("Page records:\n" + "\n".join(
            f"- [{n['doc_id']} pp. {n['pages']}] {n['note']}" for n in content["notes"]))
    if content["findings"]:
        parts.append("The findings ledger:\n" + ledger(content))
    if content["questions"]:
        parts.append("Questions so far:\n" + "\n".join(
            f"- {q['id']} (round {q['round']}): {q['question']}\n  " +
            (f"Answer: {q['answer']}" if q["answer"] is not None else "OPEN") for q in content["questions"]))
    if notebook(content):
        parts.append(notebook(content))
    if content["reports_made"]:
        parts.append("Reports already written:\n" + "\n".join(
            f"- [{r['class']}] {r['name']} (findings {', '.join(r['findings'])})" for r in content["reports_made"]))
    parts.append("Still to do in this part:\n" + (outstanding(content) or "Nothing required; finish with finish_phase "
                                                  "when you are done."))
    return "\n\n".join(parts)


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def index_markdown(content: dict, summary: str) -> str:
    """The index report: made here, so that it says exactly what was recorded."""
    lines = ["## Outcome", "", summary, "", "## Reports", "", "| Class | Report | Findings |", "| --- | --- | --- |"]
    used = [r["class"] for r in content["reports_made"] if r["class"] != "index"]
    for cls in sorted(dict.fromkeys(used), key=lambda c: CLASSES.index(c.split("-")[0]) if c.split("-")[0] in CLASSES else len(CLASSES)):
        lines += [f"| {cls.capitalize()} | {_cell(r['name'])} | {', '.join(r['findings'])} |"
                  for r in content["reports_made"] if r["class"] == cls and not r.get("superseded")]
    lines += ["", "## Findings", "", f"| Finding | Status | {'Reviewer' if content['full'].get('merged') else 'Checker'} |", "| --- | --- | --- |"]
    for f in content["findings"]:
        lines.append(f"| {f['id']} {_cell(f['claim'])} | {f['status'].replace('_', ' ')} | "
                     f"{'disputed' if f['check'] == 'challenged' else f['check'] or 'not checked'} |")
    if challenged(content):
        lines += ["", "## Still disputed", ""] + [f"- {f['id']}: {_cell(f['checks'][-1]['reason'])}"
                                                  for f in challenged(content)]
    lines += ["", "## What was read", ""]
    lines += [f"- {c['title']}: {c['done']} of {c['total']} pages recorded"
              + (f", {c['not_relevant']} of them not relevant" if c["not_relevant"] else "") for c in coverage(content)]
    if content.get("elapsed"):
        lines.append(f"- Time taken: {duration(content['elapsed'])}, waiting and pauses included. Sessions: "
                     f"{content['attempts']}.")
    lines.append(f"- Rounds of questions and checks: {content['full']['round']}. "
                 f"Questions asked: {len(content['questions'])}.")
    return "\n".join(lines)


WRAP_UP = ("Write the reports now, without further rounds. Say in them which findings are still disputed, unchecked or "
           "waiting on an open question.")


def can_wrap_up(content: dict) -> bool:
    """Whether the user may cut the rounds short and have the reports written: once the reading is done."""
    full = content["full"]
    return bool(content.get("target")) and full["round"] >= 1 \
        and (full["phase"] != "report" or bool(full.get("resume"))) \
        and not full.get("wrap_up") and not content["answer"]


def wrap_up(content: dict) -> None:
    """Asks for the reports now. The Reporter takes over at the next session (see start_session)."""
    full = content["full"]
    full.update(wrap_up=True, resume=None, stalls=0)
    content["team"].append(WRAP_UP)


def start_session(full: dict) -> None:
    if full.get("wrap_up"):
        full.update(phase="report", resume=None)


def progressed(content: dict) -> bool:
    """Notes where the analysis has got to; whether that is further than at the last session's end."""
    full = content["full"]
    mark = [sum(len(v) for v in content["pages_done"].values()), 
            len(content["sections_done"]) + sum(len(p["done"]) for p in full.get("parts_read", {}).values()), content["changes"],
            full["phase"], full["round"], len(content["reports_made"])]
    moved = mark != full["mark"] and mark != [0, 0, 0, "read", 0, 0]
    full["mark"] = mark
    full["stalls"] = 0 if moved else full["stalls"] + 1
    return moved

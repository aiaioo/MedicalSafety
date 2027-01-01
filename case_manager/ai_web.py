"""The AI workspace (/ai/): its page and API, for accounts ticked "AI user", and the MCP endpoint through which the
Claude that answers a question reads the case (only from this machine, with the token of that run)."""

from __future__ import annotations

import hashlib
import json
import logging

from flask import Blueprint, Response, g, jsonify, render_template, request

import ai_allegations
import ai_full
import ai_record
import ai_think
import ai_jobs
import ai_materials
import ai_memory
import storage

log = logging.getLogger(__name__)

bp = Blueprint("ai", __name__, url_prefix="/ai")

MAX_QUESTION_CHARS = 8000
MAX_REPLY_CHARS = 4000
_app = None  # the helpers of app.py this needs, given by init()
_job_causes: dict = {}  # {job id: (its cause's id, whether a full analysis)}, which never change


class Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


@bp.errorhandler(Refused)
def _refused(err):
    return jsonify({"error": err.message}), err.status


@bp.before_request
def _only_ai_users():
    if request.endpoint == "ai.mcp":
        return None
    if g.user is None or g.user.is_guest or not g.user.ai_user:
        return Response("Your account isn't enabled for AI features. Ask an administrator to tick \"AI user\" for you.",
                        403, mimetype="text/plain")
    return None


def init(app, helpers) -> None:
    """`helpers` is app.py's AiHelpers."""
    global _app
    _app = helpers
    ai_materials.pages = ai_materials.Pages(helpers.page_count, helpers.page_runs, helpers.page_png,
                                            helpers.part_of_run, helpers.page_chars, helpers.blackouts)
    ai_jobs.ocr_pages, ai_jobs.ocr_start = helpers.ocr_pages, helpers.ocr_start
    ai_materials.writer, ai_materials.add_paper = helpers.write_report, helpers.add_paper
    ai_materials.blacker = helpers.black_out
    ai_memory.blackouts = helpers.blackouts
    app.register_blueprint(bp)
    ai_jobs.start()


# -- the page and what it shows ---------------------------------------------------------------------------------------

@bp.route("/")
def page():
    return render_template("ai.html")


def _causes() -> tuple[list[dict], str | None]:
    """The causes of the workspace the user is in, each with a title, and the one to choose first."""
    causes, default = _app.workspace_causes()
    return [{"id": c["id"], "title": c["title"] or "Untitled cause"} for c in causes], default


def _cause(value) -> dict:
    """The cause {"id", "title"} with this id, if it is one of the workspace's."""
    found = next((c for c in _causes()[0] if c["id"] == value), None)
    if found is None:
        raise Refused("Choose a cause in this workspace.", 404)
    return found


def _material(kind: str, items: list, cause_id: str) -> list:
    """Those of the user's documents or reports that belong to the cause (its cases' included) and, in a
    collaborator's workspace, to them."""
    cases = set(storage.list_case_ids_by_cause(cause_id))
    return _app.in_workspace(kind, [i for i in items if cause_id in i["cause_ids"] or cases & set(i["case_ids"])])


@bp.route("/api/causes")
def api_causes():
    causes, default = _causes()
    return jsonify({"causes": causes, "default": default, "runner": ai_jobs.available(),
                    "agent": g.user.agent_user})


@bp.route("/api/materials")
def api_materials():
    cause = _cause(request.args.get("cause"))
    documents = [{"id": d["id"], "title": d["title"] or d["id"], "role": d["role"], "kind": d["text_kind"]}
                 for d in _material("source", storage.list_documents(g.user.id), cause["id"])]
    reports = []
    for r in _material("report", storage.list_reports(g.user.id), cause["id"]):
        full = storage.get_report(r["id"])
        reports.append({"id": r["id"], "name": r["name"] or "Untitled report", "sections": [
            {"title": s["title"], "level": s["level"]}
            for s in ai_materials.report_sections(full["doc"] if full else None)]})
    return jsonify({"documents": documents, "reports": reports})


@bp.route("/api/memory")
def api_memory():
    """What Claude remembers of a cause, as far as this user may see it."""
    cause = _cause(request.args.get("cause"))
    return jsonify({"entries": [{k: e[k] for k in ("id", "text", "agent", "at")}
                                for e in ai_memory.visible(cause["id"], g.user.id)]})


@bp.route("/api/memory/<entry_id>", methods=["DELETE"])
def api_forget(entry_id):
    cause = _cause(request.args.get("cause"))
    try:
        ai_memory.forget(cause["id"], g.user.id, entry_id)
    except ai_memory.Refused as exc:
        raise Refused(str(exc), 404) from exc
    return jsonify({"ok": True})


def _may_ocr(doc_id: str) -> bool:
    return storage.get_role(g.user.id, "source", doc_id) in ("owner", "editor")


@bp.route("/api/ocr-check", methods=["POST"])
def api_ocr_check():
    """Which of the chosen documents a question would OCR, for the page to ask about before it does."""
    data = request.get_json(silent=True) or {}
    cause = _cause(data.get("cause"))
    mine = {d["id"]: d for d in _material("source", storage.list_documents(g.user.id), cause["id"])}
    needed = []
    for doc_id in dict.fromkeys(data.get("documents") or []):
        if doc_id in mine and _may_ocr(doc_id):
            pages = len(_app.ocr_pages(doc_id))
            if pages:
                needed.append({"id": doc_id, "title": mine[doc_id]["title"] or doc_id, "pages": pages})
    return jsonify({"documents": needed, "notice": _app.ocr_notice() if needed else ""})


@bp.route("/api/jobs", methods=["GET", "POST"])
def api_jobs():
    if request.method == "POST":
        return _create()
    # Only the chosen cause's, which must be one of the workspace's: none while the page has no cause chosen.
    cause = request.args.get("cause")
    cause_id = _cause(cause)["id"] if cause else None
    jobs = visible_jobs(cause_id) if cause_id else []
    threads = _threads(jobs)
    # "have" is "id:version,...", what the page already holds, so that only what is new to it is sent again
    have = dict(item.partition(":")[::2] for item in request.args.get("have", "").split(",") if item)
    others = bool(cause_id) and storage.has_other_users("cause", cause_id, g.user.id)
    listed = [_unless_held({**_summary(row, content), "thread": threads[row["id"]],
                            **(_sharing(row, content) if others else {})}, have) for row, content in jobs]
    return jsonify({"jobs": listed,
                    "usage": storage.ai_usage(), "ceiling": ai_jobs.USAGE_CEILING,
                    "analysis": _running_analysis()})


def _sharing(row: dict, content: dict) -> dict:
    """For one's own question in a cause others have too: whether they may be shown it, or it can still be shared."""
    if row["user_id"] != g.user.id or content.get("full"):  # a full analysis has its own rule (see _may_see)
        return {}
    return {"shared": True} if content.get("shared") else {"can_share": True}


def _unless_held(job: dict, have: dict) -> dict:
    """The job marked with a version of all it says, or only {"id", "same"} if the page has that version."""
    version = hashlib.sha256(json.dumps(job, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {"id": job["id"], "same": True} if have.get(job["id"]) == version else {**job, "v": version}


def visible_jobs(cause_id: str) -> list:
    """(row, content) of the questions about the cause that the AI page lists for this user, newest first."""
    rows = [row for row in storage.ai_job_rows(g.user.id, None) if _about(row)[0] == cause_id]
    jobs = [(row, storage.ai_job_content(row)) for row in rows[:30]]
    if storage.get_role(g.user.id, "cause", cause_id):  # and others' questions and analyses of it (see _may_see)
        others = storage.ai_job_rows_of_others(storage.cause_owner_dir(cause_id, g.user.id), g.user.id)
        theirs = [(row, storage.ai_job_content(row)) for row in others if _about(row) == (cause_id, True)]
        jobs = sorted(jobs + [(row, content) for row, content in theirs if _may_see(row, content)][:30],
                      key=lambda job: job[0]["created_at"], reverse=True)
    return jobs


def withheld(content: dict) -> str:
    """Why an answer's words may no longer be passed on, or "": the user must still be able to open what it used, with
    nothing blacked out since."""
    documents, reports = content["documents"], content["reports"]
    if not storage.can_open_all(g.user.id, "source", [d["id"] for d in documents]) \
            or not storage.can_open_all(g.user.id, "report", [r["id"] for r in reports]):
        return "You can no longer open everything this question used."
    if json.loads(json.dumps(_blackouts(documents))) != content.get("blackouts", {}):
        return "What is blacked out in its documents has changed since it was answered."
    return ""


def _about(row: dict) -> tuple:
    """(the job's cause's id, whether others sharing the cause may be shown it); its file is read once for this."""
    if row["id"] not in _job_causes:
        content = storage.ai_job_content(row)
        _job_causes[row["id"]] = content["scope"]["id"], _shared(content)
    return _job_causes[row["id"]]


def _cause_owner(cause_id: str):
    return storage.owner_names("cause", [cause_id]).get(cause_id, (None,))[0]


def _shared(content: dict) -> bool:
    """Full analyses are, and questions asked since they began to be (those asked before were asked as private)."""
    return bool(content.get("full") or content.get("shared"))


def _may_see(row: dict, content: dict) -> bool:
    """Whether the user may read this question or analysis by someone else. A question: anyone who has the cause. A full
    analysis: the cause's owner reads anyone's, and others who have been given the cause read the owner's. Either way
    only if they can open everything it was given, and, for a question, if nothing has been blacked out in that since."""
    cause_id = content["scope"]["id"]
    role = storage.get_role(g.user.id, "cause", cause_id)
    whose = not content.get("full") or role == "owner" or row["user_id"] == _cause_owner(cause_id)
    return bool(_shared(content) and role) and whose \
        and storage.can_open_all(g.user.id, "source", [d["id"] for d in content["documents"]]) \
        and storage.can_open_all(g.user.id, "report", [r["id"] for r in content["reports"]]) \
        and bool(content.get("full") or not withheld(content))


def _may_stop(row: dict, content: dict) -> bool:
    return row["user_id"] == g.user.id or bool(content.get("full")) \
        and storage.get_role(g.user.id, "cause", content["scope"]["id"]) == "owner" and _may_see(row, content)


def _threads(jobs: list) -> dict:
    """{job id: the id of the question its thread began with}, for jobs given newest first: a follow-up or report
    belongs with what it was asked from. One made before this was recorded is matched by the exchange it carries."""
    found, threads = {}, {}
    for row, content in reversed(jobs):
        history = content.get("history")
        thread = content.get("thread") or (history and found.get((history[-1]["question"], history[-1]["answer"]))) \
            or row["id"]
        threads[row["id"]] = thread
        if content["answer"]:
            found[content["question"], content["answer"]["text"][:12_000]] = thread
    return threads


def _question(data: dict) -> str:
    """The question, if it may be asked now."""
    question = str(data.get("question", "")).strip()
    if not question or len(question) > MAX_QUESTION_CHARS:
        raise Refused(f"Write a question (up to {MAX_QUESTION_CHARS} characters).")
    if not ai_jobs.available():
        raise Refused("The AI runner isn't set up on this server.", 503)
    if sum(row["state"] in ai_jobs.ACTIVE for row in storage.ai_job_rows(g.user.id)) >= 5:
        raise Refused("You have five questions unfinished. Stop one, or wait for it to finish.", 429)
    return question


def _agent_only() -> None:
    if not g.user.agent_user:
        raise Refused("Your account isn't enabled for the full agentic analysis. Ask an administrator to tick \"Agent user\".",
                      403)


@bp.route("/api/full-check", methods=["POST"])
def api_full_check():
    """What a full analysis of the chosen documents would involve, for the page to confirm before starting it."""
    _agent_only()
    data = request.get_json(silent=True) or {}
    cause = _cause(data.get("cause"))
    mine = {d["id"] for d in _material("source", storage.list_documents(g.user.id), cause["id"])}
    chosen = [d for d in dict.fromkeys(mine if data.get("all") is True else data.get("documents") or []) if d in mine]
    pages = sum(_app.page_count(d) for d in chosen)
    return jsonify({"documents": chosen, "pages": pages, "scans": sum(len(_app.ocr_pages(d)) for d in chosen),
                    "usage": storage.ai_usage(),
                    "ceiling": ai_jobs.USAGE_CEILING})


def _one_at_a_time() -> None:
    if ai_jobs.running_analysis():
        raise Refused("An agentic analysis or a Think harder run is under way, and only one of these may run at a time. Try again when it ends.", 409)


def _running_analysis() -> dict | None:
    """What the page is told of the analysis under way: whose it is, and when it should end. Never its cause's name,
    as the page may be showing another cause or workspace; only whether it is of the cause shown."""
    found = ai_jobs.running_analysis()
    if not found:
        return None
    row, content = found
    mine = row["user_id"] == g.user.id
    return {"mine": mine, "here": mine and content["scope"]["id"] == request.args.get("cause"),
            # no estimate for "think harder": it ends when the Critic has nothing left to say
            "think": bool(content.get("think")),
            "ends": ai_jobs.expected_end(row, content).isoformat(timespec="seconds") if content.get("full") else None,
            "resume_at": row["resume_at"].isoformat() if row["resume_at"] else None, "limit": content.get("pause")}


def _full(data: dict, reports: list) -> dict:
    """What a full analysis's job holds besides the usual."""
    sections = []
    for chosen in reports:
        report = storage.get_report(chosen["id"])
        for i, section in enumerate(ai_materials.report_sections(report["doc"] if report else None)):
            if chosen["sections"] is None or i in chosen["sections"]:
                sections.append([chosen["id"], i, section["level"]])
    return ai_full.new(sections, data.get("merged") is True)


def _create():
    data = request.get_json(silent=True) or {}
    full = data.get("full") is True
    if full:
        _agent_only()
        data["question"] = str(data.get("question", "")).strip() or ai_full.QUESTION
    question = _question(data)
    cause = _cause(data.get("cause"))
    mine = {d["id"]: d for d in _material("source", storage.list_documents(g.user.id), cause["id"])}
    allowed = {r["id"] for r in _material("report", storage.list_reports(g.user.id), cause["id"])}
    wanted_documents, wanted_reports = data.get("documents") or [], data.get("reports") or []
    auto = not wanted_documents and not wanted_reports  # nothing selected: Claude chooses from all of the cause's
    if auto:
        wanted_documents, wanted_reports = list(mine), [{"id": i, "sections": None} for i in sorted(allowed)]
    documents = []
    for doc_id in dict.fromkeys(wanted_documents):
        if doc_id not in mine:
            raise Refused("A selected document isn't part of this cause.", 404)
        documents.append({"id": doc_id, "title": mine[doc_id]["title"] or doc_id, "pages": _app.page_count(doc_id)})
    reports = []
    for chosen in wanted_reports:
        if chosen.get("id") not in allowed:
            raise Refused("A selected report isn't part of this cause.", 404)
        sections = chosen.get("sections")
        if sections is not None:
            sections = sorted({s for s in sections if isinstance(s, int)})
        reports.append({"id": chosen["id"], "sections": sections})
    if not documents and not reports:
        raise Refused("There are no documents or reports in this cause.")
    owner = storage.cause_owner_dir(cause["id"], g.user.id)
    model = "opus" if data.get("model") == "opus" else "sonnet"
    agreed = set(data.get("ocr") or [])  # the documents the user said may be sent to the OCR service
    ocr = [d["id"] for d in documents if d["id"] in agreed and _may_ocr(d["id"])]
    hidden = _blackouts(documents)
    # a full analysis reads everything and tests its own findings
    earlier = [] if full else _earlier_findings(cause["id"], documents, reports, hidden)
    with ai_jobs.slot:
        if full:
            _one_at_a_time()
        return jsonify({"id": ai_jobs.create(g.user.id, owner, question, cause, documents, reports,
                                             "sonnet" if full else model, ocr, hidden,
                                             target=_app.report_target(cause["id"]), auto=auto,
                                             full=_full(data, reports) if full else None, earlier=earlier,
                                             report_names=[] if full else _report_names(reports))}), 201


def _earlier_findings(cause_id: str, documents: list, reports: list, hidden: dict, skip: list = ()) -> list:
    """The findings of the cause's earlier analyses that a question on this material may be given: of those the page
    lists for this user, the ones that used nothing outside the material, all of it still open to them and blacked out as
    it then was. `hidden`: what is blacked out now on `documents`. `skip`: questions whose findings are given already."""
    chosen, chosen_reports = {d["id"] for d in documents}, {r["id"] for r in reports}
    now = {doc_id: hidden.get(doc_id, {}) for doc_id in chosen}
    found = []
    for row, content in visible_jobs(cause_id):
        if row["state"] != "done" or not content.get("findings") or content["question"] in skip:
            continue
        # papers Claude saved itself are not case material anyone ticks, but must still be open to the user
        used = {d["id"] for d in content["documents"]}
        if not used - set(content.get("papers", [])) <= chosen \
                or not {r["id"] for r in content["reports"]} <= chosen_reports:
            continue
        if not storage.can_open_all(g.user.id, "source", used):
            continue
        for doc_id in used - set(now):
            now[doc_id] = _app.blackouts(doc_id)
        # compared as they come back from the job's file
        if any(json.loads(json.dumps(now[i])) != content.get("blackouts", {}).get(i, {}) for i in used):
            continue
        found += content["findings"]
    return found


def _report_names(reports: list) -> list:
    names = {r["id"]: r["name"] for r in storage.list_reports(g.user.id)}
    return [{"id": r["id"], "name": names[r["id"]]} for r in reports if r["id"] in names]


def _blackouts(documents: list) -> dict:
    found = {d["id"]: _app.blackouts(d["id"]) for d in documents}
    return {doc_id: pages for doc_id, pages in found.items() if pages}


@bp.route("/api/job/<job_id>/follow-up", methods=["POST"])
def api_follow_up(job_id):
    return _follow(job_id, _question(request.get_json(silent=True) or {}))


@bp.route("/api/job/<job_id>/think", methods=["POST"])
def api_think(job_id):
    """Starts "think harder" on an answer; on the result of one, carries it on for more rounds."""
    if not storage.is_agent_user(g.user.id):
        raise Refused("Agents aren't enabled for your account.", 403)
    return _follow(job_id, None, think=True)


@bp.route("/api/job/<job_id>/think-finish", methods=["POST"])
def api_think_finish(job_id):
    """Has the result written up after the turn now under way."""
    content = storage.ai_job_content(_own_job(job_id))
    if not content.get("think"):
        raise Refused("Nothing to finish.", 409)
    ai_jobs.change(job_id, lambda c: c["think"].update(finish=True))
    ai_jobs.note_event(job_id, "You asked for the result: it is written up after this turn.")
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/report", methods=["POST"])
def api_report(job_id):
    return _follow(job_id, _question({"question": ai_jobs.REPORT_REQUEST}))


MAX_REPLACEMENTS = 30


def _replacements(row: dict, content: dict, deleted: list, documents: list) -> list:
    """Documents that may stand in for deleted ones: the cause's (and the user's to open) that bear the title of one,
    or were added since the thread's first question, and aren't in the material already. Same titles come first."""
    if not deleted:
        return []
    first = storage.ai_job_row(content.get("thread") or row["id"]) or row
    have = {d["id"] for d in documents}
    others = [d for d in _material("source", storage.list_documents(g.user.id), content["scope"]["id"])
              if d["id"] not in have]
    newer = storage.added_since([d["id"] for d in others], first["created_at"])
    titles = {d["title"].strip().casefold() for d in deleted}
    same = [d for d in others if (d["title"] or "").strip().casefold() in titles]
    found = same + [d for d in others if d["id"] in newer and d not in same]
    return [{"id": d["id"], "title": d["title"] or d["id"], "pages": _app.page_count(d["id"])}
            for d in found[:MAX_REPLACEMENTS]]


def _follow(job_id: str, question: str | None, think: bool = False):
    """Another question on the same material, by someone who may still see all of it. Claude is given the earlier
    exchange and its notes, so nothing may have been blacked out since they were made."""
    row = _own_job(job_id)
    content = storage.ai_job_content(row)
    if row["state"] != "done" or not content["answer"]:
        raise Refused("Only an answered question can be followed up.", 409)
    _cause(content["scope"]["id"])  # a page left open may be of a workspace the user has since left
    # What has been deleted since drops out of the material: the earlier findings are carried over in words, and no page
    # of it can be cited. What still exists must be open to the user as before.
    deleted = [d for d in content["documents"] if not storage.document_exists(d["id"])]
    gone = {d["id"] for d in deleted}
    documents = [d for d in content["documents"] if d["id"] not in gone]
    reports = [r for r in content["reports"] if storage.report_exists(r["id"])]
    if not storage.can_open_all(g.user.id, "source", [d["id"] for d in documents]) \
            or not storage.can_open_all(g.user.id, "report", [r["id"] for r in reports]):
        raise Refused("You can no longer open everything this question used. Ask it as a new question.", 409)
    blackouts = _blackouts(documents)
    # compared as they come back from the job's file
    if json.loads(json.dumps(blackouts)) != {k: v for k, v in content.get("blackouts", {}).items() if k not in gone}:
        raise Refused("What is blacked out in these documents has changed. Ask it as a new question.", 409)
    replacements = _replacements(row, content, deleted, documents)
    documents = documents + replacements
    blackouts = _blackouts(documents)
    # an analysis's own model is only that of its last session
    model = "sonnet" if content.get("full") else content.get("think", {}).get("model", content["model"])
    if think:
        asked = content.get("think", {}).get("question", content["question"])
        before = content.get("think")
        if before and ai_think.worth_writing(before):
            question, think = f"Think harder, continued: {asked}", ai_think.carry_on(before)
        else:
            # the reports the work produced are part of what is scrutinized, and must be among the material
            made = [i for i in ai_think.work_of(content)
                    if storage.report_exists(i) and storage.can_open_all(g.user.id, "report", [i])]
            reports = [r for r in reports if r["id"] not in made] + [{"id": i, "sections": None} for i in made]
            question, think = f"Think harder: {asked}", ai_think.new(model, asked, ai_think.kind_for(content), made)
    history = ai_jobs.without_deleted(content.get("history", []) + [ai_jobs.exchange(content)], deleted)
    notes = ai_jobs.without_deleted(content["notes"], deleted)
    removed = list(dict.fromkeys(content.get("removed", []) + [d["title"] for d in deleted]))
    earlier = _earlier_findings(content["scope"]["id"], documents, reports, blackouts,
                                skip=[h["question"] for h in history if h.get("findings")])
    with ai_jobs.slot:
        if think:
            _one_at_a_time()
        new_id = ai_jobs.create(g.user.id, row["storage_owner"], question, content["scope"], documents, reports,
                                model, [], blackouts,
                                history, notes, earlier=earlier, report_names=_report_names(reports), removed=removed,
                                replacements=[{"id": d["id"], "title": d["title"]} for d in replacements],
                                target=_app.report_target(content["scope"]["id"]),
                                thread=content.get("thread") or (None if content.get("history") else row["id"]),
                                auto=content.get("auto", False), think=think or None,
                                shared=_shared(content))  # a thread begun as private stays so
    if deleted:
        ai_jobs.note_event(new_id, f"Deleted since the earlier answer, so not cited: {', '.join(d['title'] for d in deleted)}"[:600])
    if replacements:
        ai_jobs.note_event(new_id, f"Looking for replacements among: {', '.join(d['title'] for d in replacements)}"[:600])
    return jsonify({"id": new_id}), 201


def _public(citations: list) -> list:
    return [{k: c.get(k) for k in ("n", "doc_id", "title", "page", "quote", "checked")} for c in citations]


def _agent_user() -> bool:
    if "agent_user" not in g:  # asked once, however many answers are listed
        g.agent_user = storage.is_agent_user(g.user.id)
    return g.agent_user


def _linked(report: dict) -> dict:
    """A report an answer or analysis links to, saying whether it has since been deleted."""
    return {"id": report["id"], "name": report["name"], "deleted": not storage.report_exists(report["id"])}


def _full_summary(content: dict) -> dict:
    full = content["full"]
    return {"sessions": content["attempts"], "phase": full["phase"],
            "agent": ai_full.agent(full), "merged": full.get("merged", False), "round": full["round"],
            "coverage": [{k: c[k] for k in ("title", "total", "done", "not_relevant")}
                         for c in ai_full.coverage(content)],
            "findings": [{**{k: f[k] for k in ("id", "claim", "status", "detail", "check", "checks", "reply")},
                          "citations": _public(f["citations"])} for f in content["findings"]],
            "questions": content["questions"],
            "reports": [_linked({"id": r["id"], "name": r["name"] + (" (out of date)" if r.get("flagged") else "")})
                        for r in content["reports_made"]],
            "can_wrap_up": ai_full.can_wrap_up(content),
            "team": content["team"], "tokens": content.get("tokens"), "notebook": content.get("notebook", []),
            "context": {"now": full["context"], "window": full.get("window", ai_full.CONTEXT_WINDOW)}
            if full.get("context") else None}


def _summary(row: dict, content: dict) -> dict:
    total = sum(d["pages"] for d in content["documents"])
    answer = content["answer"]
    if answer:
        answer = {"text": answer["text"], "citations": _public(answer["citations"])}
    full = _full_summary(content) if content.get("full") else None
    if full and row["state"] in ("done", "failed", "stopped"):  # what the run came to
        full["run"] = {**ai_full.stats(content), "took": ai_full.duration((row["updated_at"] - row["created_at"]).total_seconds()),
                       "working": ai_full.duration(full_worked) if (full_worked := content["full"].get("worked")) else None}
    read = sum(len(v) for v in content["read"].values())
    if full:
        read, total = (sum(c[k] for c in full["coverage"]) for k in ("done", "total"))
    theirs = row["user_id"] != g.user.id
    if theirs and full:
        full["can_wrap_up"] = False
    return {"id": row["id"], "state": row["state"], "question": content["question"], "auto": content.get("auto", False),
            "can_stop": _may_stop(row, content), "has_record": storage.ai_record_exists(row),
            "by": storage.user_names([row["user_id"]]).get(row["user_id"], "a collaborator") if theirs else None,
            "cause": content["scope"].get("title"), "model": content["model"],
            "reports": [_linked(r) for r in (content.get("report"), *content.get("updated", {}).values()) if r],
            "wrote_report": bool(content.get("report")),
            "offer_think": ai_think.kind_for(content) if ai_think.offered(content) and _agent_user() else None,
            "think": {"title": ai_think.title(content["think"]), "finishing": content["think"]["finish"],
                      "kind": content["think"].get("kind", "argue"),
                      "can_finish": ai_think.worth_writing(content["think"]) and content["think"]["step"] != "write",
                      "can_continue": ai_think.worth_writing(content["think"]) and _agent_user(),
                      "more_rounds": ai_think.MAX_ROUNDS}
            if content.get("think") else None,
            "proposals": [{"title": p["title"], "state": p["state"], "changes": [
                {"label": c["label"], "old": c.get("old_shown", c["old"]), "new": c.get("new_shown", c["new"])}
                for c in p["changes"]]} for p in ([] if theirs else content.get("proposals", []))], "allegations_changed": bool(content.get("allegations_changed")),
            "follows": content["history"][-1]["question"] if content.get("history") else None,
            "created_at": row["created_at"].isoformat(),
            "resume_at": row["resume_at"].isoformat() if row["resume_at"] else None,
            "events": content["events"][-12:], "asking": content["asking"], "answer": answer,
            "limit": content.get("pause"),
            "clarifications": content["clarifications"],
            "pages_read": read, "pages_total": total, "full": full,
            "activity": {k: len(v) if isinstance(v, list) else v for k, v in content.get("activity", {}).items()}}


def _own_job(job_id: str) -> dict:
    row = storage.ai_job_row(job_id)
    if row is None or row["user_id"] != g.user.id:
        raise Refused("No such question.", 404)
    return row


def _seen_job(job_id: str) -> dict:
    """One's own, or an analysis by someone else that the user may read."""
    row = storage.ai_job_row(job_id)
    if row is None or row["user_id"] != g.user.id and not _may_see(row, storage.ai_job_content(row)):
        raise Refused("No such question.", 404)
    return row


@bp.route("/api/job/<job_id>", methods=["DELETE"])
def api_job(job_id):
    row = _own_job(job_id)
    ai_jobs.stop(job_id)
    storage.ai_job_delete(row)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/share", methods=["POST"])
def api_share(job_id):
    """Shares one's own question, with the rest of its thread, with those who have the cause: for questions asked as
    private. There is no taking it back, as it may have been read."""
    row = _own_job(job_id)
    content = storage.ai_job_content(row)
    if content.get("full"):
        raise Refused("A full analysis is already shown to those who may see it.", 409)
    cause_id = _cause(content["scope"]["id"])["id"]
    if not storage.has_other_users("cause", cause_id, g.user.id):
        raise Refused("Nobody else has this cause.", 409)
    mine = [(r, c) for r in storage.ai_job_rows(g.user.id, None) if _about(r)[0] == cause_id
            for c in [storage.ai_job_content(r)]]
    mine.sort(key=lambda job: job[0]["created_at"], reverse=True)
    threads = _threads(mine)
    shared = hidden = 0
    for other, its in mine:
        if threads[other["id"]] != threads[job_id] or its.get("full"):
            continue
        ai_jobs.change(other["id"], lambda c: c.update(shared=True))
        _job_causes.pop(other["id"], None)
        shared += 1
        hidden += bool(withheld(its))
    return jsonify({"shared": shared, "hidden": hidden})


@bp.route("/api/job/<job_id>/activity")
def api_activity(job_id):
    """The full record of what the AI did for a question, as a page or a file."""
    row = _seen_job(job_id)
    content = storage.ai_job_content(row)
    if why := withheld(content):
        raise Refused(why, 403)
    if request.args.get("download"):
        return Response(ai_record.as_text(row, content["question"]), mimetype="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="ai-record-{job_id[:8]}.md"',
                                 "Cache-Control": "private, no-store"})
    page = Response(render_template("ai_activity.html", job_id=job_id, question=content["question"],
                                    entries=ai_record.entries(row), kinds=ai_record.KINDS))
    page.headers["Cache-Control"] = "private, no-store"
    return page


@bp.route("/api/job/<job_id>/stop", methods=["POST"])
def api_stop(job_id):
    row = _seen_job(job_id)
    if not _may_stop(row, storage.ai_job_content(row)):
        raise Refused("Only who started this analysis, or the cause's owner, can stop it.", 403)
    if ai_jobs.stop(job_id) and row["user_id"] != g.user.id:
        ai_jobs.note_event(job_id, "Stopped by the cause's owner.")
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/<any(pause, resume):action>", methods=["POST"])
def api_pause(job_id, action):
    row = _own_job(job_id)
    if action == "resume" and row["state"] == "failed":
        return _resume_failed(row)
    with ai_jobs.slot:
        if action == "resume" and any(storage.ai_job_content(row).get(k) for k in ("full", "think")):
            _one_at_a_time()
        if not (ai_jobs.pause if action == "pause" else ai_jobs.resume)(job_id):
            raise Refused("That can't be done now.", 409)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/wrap-up", methods=["POST"])
def api_wrap_up(job_id):
    """No more rounds: have a full analysis write its reports now."""
    row = _own_job(job_id)
    with ai_jobs.slot:
        content = storage.ai_job_content(row)
        if not content.get("full") or not ai_full.can_wrap_up(content):
            raise Refused("The reports can't be asked for now.", 409)
        if row["state"] == "waiting" or (row["state"] == "paused" and row["resume_at"] is None):
            _one_at_a_time()
        if not ai_jobs.wrap_up(job_id):
            raise Refused("This isn't an analysis in progress.", 409)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/note", methods=["POST"])
def api_note(job_id):
    """Something the user wants the analysis told; it goes in from its next session."""
    row = _own_job(job_id)
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
    content = storage.ai_job_content(row)
    if not content.get("full") or row["state"] not in ai_jobs.ACTIVE:
        raise Refused("This isn't an analysis in progress.", 409)
    if not text or len(text) > MAX_REPLY_CHARS or len(content["team"]) >= 30:
        raise Refused(f"Write a note (up to {MAX_REPLY_CHARS} characters, 30 notes in all).")
    ai_jobs.change(job_id, lambda c: c["team"].append(text))
    return jsonify({"ok": True})


def _resume_failed(row: dict):
    """A failed full analysis carries on with what it had read and found, so, as for a follow-up, its material must be
    as it was: nothing deleted, closed to the user or blacked out differently."""
    content = storage.ai_job_content(row)
    if not content.get("full") or content["answer"]:
        raise Refused("That can't be done now.", 409)
    _agent_only()
    _cause(content["scope"]["id"])
    documents, reports = content["documents"], content["reports"]
    if not all(storage.document_exists(d["id"]) for d in documents) \
            or not all(storage.report_exists(r["id"]) for r in reports) \
            or not storage.can_open_all(g.user.id, "source", [d["id"] for d in documents]) \
            or not storage.can_open_all(g.user.id, "report", [r["id"] for r in reports]):
        raise Refused("Some of what this analysis used has been deleted or can't be opened. Start a new one.", 409)
    # compared as they come back from the job's file
    if json.loads(json.dumps(_blackouts(documents))) != content.get("blackouts", {}):
        raise Refused("What is blacked out in these documents has changed. Start a new analysis.", 409)
    with ai_jobs.slot:
        _one_at_a_time()
        if not ai_jobs.resume_failed(row["id"]):
            raise Refused("That can't be done now.", 409)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/reply", methods=["POST"])
def api_reply(job_id):
    row = _own_job(job_id)
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
    if not text or len(text) > MAX_REPLY_CHARS:
        raise Refused(f"Write a reply (up to {MAX_REPLY_CHARS} characters).")
    with ai_jobs.slot:
        if row["state"] == "waiting" and storage.ai_job_content(row).get("full"):
            _one_at_a_time()
        if not ai_jobs.answer_question(job_id, text):
            raise Refused("This question isn't waiting for a reply.", 409)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/proposal/<int:index>", methods=["POST"])
def api_proposal(job_id, index):
    """The user's choice about a change Claude proposed to an allegation."""
    choice = (request.get_json(silent=True) or {}).get("choice")
    with ai_allegations.lock:  # so that two clicks can't both act
        proposals = storage.ai_job_content(_own_job(job_id)).get("proposals", [])
        if choice not in ("overwrite", "new", "leave") or not 0 <= index < len(proposals):
            raise Refused("No such choice.", 404)
        if proposals[index]["state"] != "pending":
            raise Refused("You have already chosen.", 409)
        try:
            state = ai_allegations.decide(g.user.id, proposals[index], choice)
        except ai_allegations.Refused as exc:
            raise Refused(str(exc), 409) from exc
        ai_jobs.change(job_id, lambda c: c["proposals"][index].update(state=state))
    return jsonify({"state": state})


@bp.route("/api/job/<job_id>/snippet/<int:index>")
def api_snippet(job_id, index):
    """The part of the page a citation quotes, with the quoted words boxed (the whole page if it couldn't be
    checked). With ?finding=F01, a citation of that finding."""
    content = storage.ai_job_content(_seen_job(job_id))
    finding = request.args.get("finding")
    if finding:
        holder = next((f for f in content.get("findings", []) if f["id"] == finding), None)
    else:
        holder = content["answer"]
    citations = (holder or {}).get("citations") or []
    if not 0 <= index < len(citations):
        raise Refused("No such citation.", 404)
    cite = citations[index]
    if not storage.get_role(g.user.id, "source", cite["doc_id"]):
        raise Refused("You no longer have access to that document.", 404)
    clip, marks = None, []
    if cite["boxes"]:
        marks = [{"kind": "rect", "color": "#e0a800", **box} for box in cite["boxes"]]
        top = min(b["y"] for b in cite["boxes"])
        bottom = max(b["y"] + b["h"] for b in cite["boxes"])
        clip = (0.0, max(0.0, top - 0.03), 1.0, min(1.0, bottom + 0.03) - max(0.0, top - 0.03))
    png = _app.page_png(cite["doc_id"], cite["page"], 900, clip, marks)
    return Response(png, mimetype="image/png", headers={"Cache-Control": "private, no-store"})


# -- MCP: what the running Claude calls -------------------------------------------------------------------------------

@bp.route("/mcp", methods=["GET", "POST", "DELETE"])
def mcp():
    """A minimal MCP server over HTTP (JSON replies, no sessions). nginx adds X-Forwarded-For to everything it passes
    on, so a request without it came from this machine itself."""
    if "HTTP_X_FORWARDED_FOR" in request.environ or request.remote_addr != "127.0.0.1":
        return Response(status=404)
    job_id = ai_jobs.job_for_token(request.headers.get("Authorization", "").removeprefix("Bearer "))
    if job_id is None:
        return Response(status=403)
    if request.method != "POST":
        return Response(status=405)
    message = request.get_json(silent=True)
    if not isinstance(message, dict):
        return Response(status=400)
    if "id" not in message:  # a notification: nothing to say
        return Response(status=202)
    method, params = message.get("method"), message.get("params") or {}

    def reply(**body):
        return jsonify({"jsonrpc": "2.0", "id": message["id"], **body})

    if method == "initialize":
        return reply(result={"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                             "capabilities": {"tools": {}}, "serverInfo": {"name": "case", "version": "1"}})
    if method == "ping":
        return reply(result={})
    if method == "tools/list":
        return reply(result={"tools": ai_materials.tools_for(job_id)})
    if method == "tools/call":
        try:
            blocks, failed = ai_materials.call(job_id, params.get("name"), params.get("arguments"))
        except Exception:
            log.exception("The AI tool %s failed", params.get("name"))
            blocks, failed = [{"type": "text", "text": "The tool failed."}], True
        return reply(result={"content": blocks, "isError": failed})
    return reply(error={"code": -32601, "message": "Unknown method"})

"""The AI workspace (/ai/): its page and API, for accounts ticked "AI user", and the MCP endpoint through which the
Claude that answers a question reads the case (only from this machine, with the token of that run)."""

from __future__ import annotations

import json
import logging

from flask import Blueprint, Response, g, jsonify, render_template, request

import ai_allegations
import ai_jobs
import ai_materials
import storage

log = logging.getLogger(__name__)

bp = Blueprint("ai", __name__, url_prefix="/ai")

MAX_QUESTION_CHARS = 8000
MAX_REPLY_CHARS = 4000
_app = None  # the helpers of app.py this needs, given by init()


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
                                            helpers.part_of_run)
    ai_jobs.ocr_pages, ai_jobs.ocr_start = helpers.ocr_pages, helpers.ocr_start
    ai_materials.writer, ai_materials.add_paper = helpers.write_report, helpers.add_paper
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
    return jsonify({"causes": causes, "default": default, "runner": ai_jobs.available()})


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


def _may_ocr(doc_id: str) -> bool:
    return storage.get_role(g.user.id, "source", doc_id) == "owner"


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
    jobs = [(row, storage.ai_job_content(row)) for row in storage.ai_job_rows(g.user.id)]
    threads = _threads(jobs)
    return jsonify({"jobs": [{**_summary(row, content), "thread": threads[row["id"]]} for row, content in jobs],
                    "usage": storage.ai_usage(), "ceiling": ai_jobs.USAGE_CEILING})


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


def _create():
    data = request.get_json(silent=True) or {}
    question = _question(data)
    cause = _cause(data.get("cause"))
    mine = {d["id"]: d for d in _material("source", storage.list_documents(g.user.id), cause["id"])}
    documents = []
    for doc_id in dict.fromkeys(data.get("documents") or []):
        if doc_id not in mine:
            raise Refused("A selected document isn't part of this cause.", 404)
        documents.append({"id": doc_id, "title": mine[doc_id]["title"] or doc_id, "pages": _app.page_count(doc_id)})
    allowed = {r["id"] for r in _material("report", storage.list_reports(g.user.id), cause["id"])}
    reports = []
    for chosen in data.get("reports") or []:
        if chosen.get("id") not in allowed:
            raise Refused("A selected report isn't part of this cause.", 404)
        sections = chosen.get("sections")
        if sections is not None:
            sections = sorted({s for s in sections if isinstance(s, int)})
        reports.append({"id": chosen["id"], "sections": sections})
    if not documents and not reports:
        raise Refused("Select at least one document or report.")
    owner = storage.cause_owner_dir(cause["id"], g.user.id)
    model = "opus" if data.get("model") == "opus" else "sonnet"
    agreed = set(data.get("ocr") or [])  # the documents the user said may be sent to the OCR service
    ocr = [d["id"] for d in documents if d["id"] in agreed and _may_ocr(d["id"])]
    return jsonify({"id": ai_jobs.create(g.user.id, owner, question, cause, documents, reports, model, ocr,
                                    _blackouts(documents), target=_app.report_target(cause["id"]))}), 201


def _blackouts(documents: list) -> dict:
    found = {d["id"]: _app.blackouts(d["id"]) for d in documents}
    return {doc_id: pages for doc_id, pages in found.items() if pages}


@bp.route("/api/job/<job_id>/follow-up", methods=["POST"])
def api_follow_up(job_id):
    return _follow(job_id, _question(request.get_json(silent=True) or {}))


@bp.route("/api/job/<job_id>/report", methods=["POST"])
def api_report(job_id):
    return _follow(job_id, _question({"question": ai_jobs.REPORT_REQUEST}))


def _follow(job_id: str, question: str):
    """Another question on the same material, by someone who may still see all of it. Claude is given the earlier
    exchange and its notes, so nothing may have been blacked out since they were made."""
    row = _own_job(job_id)
    content = storage.ai_job_content(row)
    if row["state"] != "done" or not content["answer"]:
        raise Refused("Only an answered question can be followed up.", 409)
    documents, reports = content["documents"], content["reports"]
    if not all(storage.get_role(g.user.id, "source", d["id"]) for d in documents) \
            or not all(storage.get_role(g.user.id, "report", r["id"]) for r in reports):
        raise Refused("You can no longer open everything this question used. Ask it as a new question.", 409)
    blackouts = _blackouts(documents)
    # compared as they come back from the job's file
    if json.loads(json.dumps(blackouts)) != content.get("blackouts", {}):
        raise Refused("What is blacked out in these documents has changed. Ask it as a new question.", 409)
    new_id = ai_jobs.create(g.user.id, row["storage_owner"], question, content["scope"], documents, reports,
                            content["model"], [], blackouts,
                            content.get("history", []) + [ai_jobs.exchange(content)], content["notes"],
                            target=_app.report_target(content["scope"]["id"]),
                            thread=content.get("thread") or (None if content.get("history") else row["id"]))
    return jsonify({"id": new_id}), 201


def _summary(row: dict, content: dict) -> dict:
    total = sum(d["pages"] for d in content["documents"])
    answer = content["answer"]
    if answer:
        answer = {"text": answer["text"], "citations": [
            {k: c[k] for k in ("n", "doc_id", "title", "page", "quote", "checked")} for c in answer["citations"]]}
    return {"id": row["id"], "state": row["state"], "question": content["question"],
            "cause": content["scope"].get("title"), "model": content["model"],
            "report": content.get("report"),
            "proposals": [{"title": p["title"], "state": p["state"], "changes": [
                {"label": c["label"], "old": c.get("old_shown", c["old"]), "new": c.get("new_shown", c["new"])}
                for c in p["changes"]]} for p in content.get("proposals", [])], "allegations_changed": bool(content.get("allegations_changed")),
            "follows": content["history"][-1]["question"] if content.get("history") else None,
            "created_at": row["created_at"].isoformat(),
            "resume_at": row["resume_at"].isoformat() if row["resume_at"] else None,
            "events": content["events"][-12:], "asking": content["asking"], "answer": answer,
            "clarifications": content["clarifications"],
            "pages_read": sum(len(v) for v in content["read"].values()), "pages_total": total}


def _own_job(job_id: str) -> dict:
    row = storage.ai_job_row(job_id)
    if row is None or row["user_id"] != g.user.id:
        raise Refused("No such question.", 404)
    return row


@bp.route("/api/job/<job_id>", methods=["DELETE"])
def api_job(job_id):
    row = _own_job(job_id)
    ai_jobs.stop(job_id)
    storage.ai_job_delete(row)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/stop", methods=["POST"])
def api_stop(job_id):
    _own_job(job_id)
    ai_jobs.stop(job_id)
    return jsonify({"ok": True})


@bp.route("/api/job/<job_id>/reply", methods=["POST"])
def api_reply(job_id):
    _own_job(job_id)
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
    if not text or len(text) > MAX_REPLY_CHARS:
        raise Refused(f"Write a reply (up to {MAX_REPLY_CHARS} characters).")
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
    checked)."""
    content = storage.ai_job_content(_own_job(job_id))
    citations = (content["answer"] or {}).get("citations") or []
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

"""The AI workspace (/ai/): its page and API, for accounts ticked "AI user", and the MCP endpoint through which the
Claude that answers a question reads the case (only from this machine, with the token of that run)."""

from __future__ import annotations

import logging

from flask import Blueprint, Response, g, jsonify, render_template, request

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
    """`helpers` has page_count(doc_id), page_runs(doc_id, page), page_png(doc_id, page, width, clip, marks) and
    part_of_run(run, start, end)."""
    global _app
    _app = helpers
    ai_materials.pages = ai_materials.Pages(helpers.page_count, helpers.page_runs, helpers.page_png,
                                            helpers.part_of_run)
    app.register_blueprint(bp)
    ai_jobs.start()


# -- the page and what it shows ---------------------------------------------------------------------------------------

@bp.route("/")
def page():
    return render_template("ai.html")


def _scopes() -> list[dict]:
    """The causes and cases the user can ask about."""
    causes = storage.list_causes(g.user.id)
    scopes = [{"value": f"cause:{c['id']}", "label": c["title"] or "Untitled cause"} for c in causes]
    names = {c["id"]: c["title"] or "Untitled cause" for c in causes}
    for case in storage.list_cases(g.user.id):
        label = case.get("name") or case.get("case_number") or "Untitled case"
        under = names.get(case.get("cause_id"))
        scopes.append({"value": f"case:{case['id']}", "label": f"{under} › {label}" if under else label})
    return scopes


def _scope(value) -> dict:
    """{"kind", "id", "cause_id"} of a cause or case the user has a role on."""
    kind, _, object_id = str(value).partition(":")
    if kind not in ("cause", "case") or not storage.get_role(g.user.id, kind, object_id):
        raise Refused("Choose a cause or a case.", 404)
    cause_id = object_id if kind == "cause" else (storage.get_case(object_id) or {}).get("cause_id")
    return {"kind": kind, "id": object_id, "cause_id": cause_id}


def _within(item: dict, scope: dict) -> bool:
    """Whether a document or report is associated with the cause or case (a cause's cases included)."""
    if scope["kind"] == "case":
        return scope["id"] in item["case_ids"] or scope["cause_id"] in item["cause_ids"]
    return scope["id"] in item["cause_ids"] or bool(set(item["case_ids"]) & set(storage.list_case_ids_by_cause(scope["id"])))


@bp.route("/api/scopes")
def api_scopes():
    default = storage.get_default_cause(g.user.id)
    return jsonify({"scopes": _scopes(), "default": f"cause:{default}" if default else "",
                    "runner": ai_jobs.available()})


@bp.route("/api/materials")
def api_materials():
    scope = _scope(request.args.get("scope"))
    documents = [{"id": d["id"], "title": d["title"] or d["id"], "role": d["role"], "kind": d["text_kind"]}
                 for d in storage.list_documents(g.user.id) if _within(d, scope)]
    reports = []
    for r in storage.list_reports(g.user.id):
        if _within(r, scope):
            full = storage.get_report(r["id"])
            reports.append({"id": r["id"], "name": r["name"] or "Untitled report", "sections": [
                {"title": s["title"], "level": s["level"]}
                for s in ai_materials.report_sections(full["doc"] if full else None)]})
    return jsonify({"documents": documents, "reports": reports, "ocr_notice": _app.ocr_notice(),
                    "ocr_label": _app.ocr_label()})


@bp.route("/api/jobs", methods=["GET", "POST"])
def api_jobs():
    if request.method == "POST":
        return _create()
    return jsonify({"jobs": [_summary(row, storage.ai_job_content(row)) for row in storage.ai_job_rows(g.user.id)]})


def _create():
    data = request.get_json(silent=True) or {}
    question = str(data.get("question", "")).strip()
    if not question or len(question) > MAX_QUESTION_CHARS:
        raise Refused(f"Write a question (up to {MAX_QUESTION_CHARS} characters).")
    if not ai_jobs.available():
        raise Refused("The AI runner isn't set up on this server.", 503)
    if sum(row["state"] in ai_jobs.ACTIVE for row in storage.ai_job_rows(g.user.id)) >= 5:
        raise Refused("You have five questions unfinished. Stop one, or wait for it to finish.", 429)
    scope = _scope(data.get("scope"))
    mine = {d["id"]: d for d in storage.list_documents(g.user.id) if _within(d, scope)}
    documents = []
    for doc_id in dict.fromkeys(data.get("documents") or []):
        if doc_id not in mine:
            raise Refused("A selected document isn't part of this cause or case.", 404)
        documents.append({"id": doc_id, "title": mine[doc_id]["title"] or doc_id, "pages": _app.page_count(doc_id)})
    allowed = {r["id"] for r in storage.list_reports(g.user.id) if _within(r, scope)}
    reports = []
    for chosen in data.get("reports") or []:
        if chosen.get("id") not in allowed:
            raise Refused("A selected report isn't part of this cause or case.", 404)
        sections = chosen.get("sections")
        if sections is not None:
            sections = sorted({s for s in sections if isinstance(s, int)})
        reports.append({"id": chosen["id"], "sections": sections})
    if not documents and not reports:
        raise Refused("Select at least one document or report.")
    owner = storage.cause_owner_dir(scope["cause_id"], g.user.id)
    model = "opus" if data.get("model") == "opus" else "sonnet"
    return jsonify({"id": ai_jobs.create(g.user.id, owner, question, scope, documents, reports, model)}), 201


def _summary(row: dict, content: dict) -> dict:
    total = sum(d["pages"] for d in content["documents"])
    answer = content["answer"]
    if answer:
        answer = {"text": answer["text"], "citations": [
            {k: c[k] for k in ("n", "doc_id", "title", "page", "quote", "checked")} for c in answer["citations"]]}
    return {"id": row["id"], "state": row["state"], "question": content["question"],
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
        return reply(result={"tools": ai_materials.TOOLS})
    if method == "tools/call":
        try:
            blocks, failed = ai_materials.call(job_id, params.get("name"), params.get("arguments"))
        except Exception:
            log.exception("The AI tool %s failed", params.get("name"))
            blocks, failed = [{"type": "text", "text": "The tool failed."}], True
        return reply(result={"content": blocks, "isError": failed})
    return reply(error={"code": -32601, "message": "Unknown method"})

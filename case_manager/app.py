import base64
import collections
import functools
import hashlib
import secrets
import io
import json
import os
import re
import sys
import threading
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from html import escape as html_escape, unescape
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import fitz  # PyMuPDF
import psycopg2.errors
from docx import Document as DocxDocument
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.image.image import Image as DocxImage
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Pt, RGBColor
from PIL import Image, ImageOps, UnidentifiedImageError
from flask import Flask, Request, Response, abort, current_app, g, jsonify, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import auth
import export_stream
import key_gate
import key_manager
import hearing_alerts
import os_support_notice
import restart_notice
import mailer
import memlog
import office_convert
import memtrim
import ai_memory
import ai_allegations
import ai_materials
import download_progress
import ai_report
import ai_web
import voice
import ocr
import ocr_job
import pikepdf
import splitter
import storage
from pdf_stream import stream_pikepdf as _stream_pikepdf
from cities import CITIES_BY_COUNTRY, DEFAULT_CITY_BY_COUNTRY

DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
DEFAULT_ANNOTATION_COLOR = "#e02424"
# Text-box annotations: fitz base-14 font names, line height and inner padding
# (points) -- static/viewer.js uses the same values so the box wraps identically.
TEXT_ANNOTATION_FONTS = {"Helvetica": "helv", "Times": "tiro", "Courier": "cour"}
TEXT_ANNOTATION_DEFAULT_SIZE = 12
TEXT_ANNOTATION_LINE_HEIGHT = 1.2
TEXT_ANNOTATION_PAD = 3

# Report page margins, in points — left/right/header/footer. Defaults match the
# geometry render_report_pdf has always used (fitz mediabox inset of
# (36, 46, -36, -46)pt), so existing reports render unchanged until a user
# explicitly opens Page setup and changes them.
REPORT_DEFAULT_MARGINS = {"left": 36, "right": 36, "header": 46, "footer": 46}
REPORT_MARGIN_MIN = 0
REPORT_MARGIN_MAX = 200  # pt; keeps left+right and header+footer well under A4's 595x842pt


def sanitize_margins(raw, fallback=None):
    fallback = fallback if isinstance(fallback, dict) else REPORT_DEFAULT_MARGINS
    result = {}
    for key, default in REPORT_DEFAULT_MARGINS.items():
        val = raw.get(key) if isinstance(raw, dict) else None
        try:
            val = float(val)
        except (TypeError, ValueError):
            val = None
        if val is None or not (REPORT_MARGIN_MIN <= val <= REPORT_MARGIN_MAX):
            val = fallback.get(key, default)
        result[key] = val
    return result


# Report page-number settings: where to print them (or "none"), how many
# leading pages to leave unnumbered (e.g. a cover page), and the font/size to
# draw them in. Font names mirror the #pageNumberFontInput <option> values in
# reports.html (quoted where the CSS family name has a space, so the same
# string can be dropped straight into a font-family declaration).
REPORT_DEFAULT_PAGE_NUMBERS = {"position": "top-center", "skip": 0, "first": 1, "font": "Arial", "fontSize": 11, "shape": "none", "color": "#555555"}
ANNEXURE_DEFAULT_PAGE_NUMBERS = {**REPORT_DEFAULT_PAGE_NUMBERS, "position": "top-center", "shape": "circle", "color": "#777777", "alternate": True}
REPORT_PAGE_NUMBER_SHAPES = {"none", "circle", "rectangle"}
REPORT_PAGE_NUMBER_POSITIONS = {
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right",
    "none",
}
REPORT_PAGE_NUMBER_FONTS = {
    "Arial", "Georgia", "'Times New Roman'", "'Courier New'",
    "Verdana", "'Trebuchet MS'", "'Comic Sans MS'", "'Bookman Old Style'", "Calibri",
}
PAGE_NUMBER_TEXT_DROP = 0.18  # tuned so the number's glyphs sit optically centred in the outline
ANNEXURE_PAGE_NUMBER_BAND = 46  # pt of header/footer band the annexure page numbers sit in (the preview mirrors it)
REPORT_PAGE_NUMBER_SKIP_MAX = 50
REPORT_PAGE_NUMBER_FIRST_MAX = 100000
REPORT_PAGE_NUMBER_FONT_SIZE_MIN = 6
REPORT_PAGE_NUMBER_FONT_SIZE_MAX = 72


def sanitize_page_numbers(raw, fallback=None):
    fallback = fallback if isinstance(fallback, dict) else REPORT_DEFAULT_PAGE_NUMBERS

    position = raw.get("position") if isinstance(raw, dict) else None
    if position not in REPORT_PAGE_NUMBER_POSITIONS:
        position = fallback.get("position")
        if position not in REPORT_PAGE_NUMBER_POSITIONS:
            position = REPORT_DEFAULT_PAGE_NUMBERS["position"]

    skip = raw.get("skip") if isinstance(raw, dict) else None
    try:
        skip = int(skip)
    except (TypeError, ValueError):
        skip = None
    if skip is None or not (0 <= skip <= REPORT_PAGE_NUMBER_SKIP_MAX):
        skip = fallback.get("skip")
        if not isinstance(skip, int) or not (0 <= skip <= REPORT_PAGE_NUMBER_SKIP_MAX):
            skip = REPORT_DEFAULT_PAGE_NUMBERS["skip"]

    first = raw.get("first") if isinstance(raw, dict) else None
    try:
        first = int(first)
    except (TypeError, ValueError):
        first = None
    if first is None or not (1 <= first <= REPORT_PAGE_NUMBER_FIRST_MAX):
        first = fallback.get("first")
        if not isinstance(first, int) or not (1 <= first <= REPORT_PAGE_NUMBER_FIRST_MAX):
            first = REPORT_DEFAULT_PAGE_NUMBERS["first"]

    font = raw.get("font") if isinstance(raw, dict) else None
    if font not in REPORT_PAGE_NUMBER_FONTS:
        font = fallback.get("font")
        if font not in REPORT_PAGE_NUMBER_FONTS:
            font = REPORT_DEFAULT_PAGE_NUMBERS["font"]

    font_size = raw.get("fontSize") if isinstance(raw, dict) else None
    try:
        font_size = float(font_size)
    except (TypeError, ValueError):
        font_size = None
    if font_size is None or not (REPORT_PAGE_NUMBER_FONT_SIZE_MIN <= font_size <= REPORT_PAGE_NUMBER_FONT_SIZE_MAX):
        font_size = fallback.get("fontSize")
        if not isinstance(font_size, (int, float)) or not (REPORT_PAGE_NUMBER_FONT_SIZE_MIN <= font_size <= REPORT_PAGE_NUMBER_FONT_SIZE_MAX):
            font_size = REPORT_DEFAULT_PAGE_NUMBERS["fontSize"]

    shape = raw.get("shape") if isinstance(raw, dict) else None
    if shape not in REPORT_PAGE_NUMBER_SHAPES:
        shape = fallback.get("shape")
        if shape not in REPORT_PAGE_NUMBER_SHAPES:
            shape = REPORT_DEFAULT_PAGE_NUMBERS["shape"]

    color = raw.get("color") if isinstance(raw, dict) else None
    if not (isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
        color = fallback.get("color")
        if not (isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)):
            color = REPORT_DEFAULT_PAGE_NUMBERS["color"]

    alternate = raw.get("alternate") if isinstance(raw, dict) and "alternate" in raw else fallback.get("alternate", False)

    return {"position": position, "skip": skip, "first": first, "font": font, "fontSize": font_size,
            "shape": shape, "color": color.lower(), "alternate": alternate is True}

# Annexure document numbers: an optional "<name> <prefix><n>" label (e.g.
# "Annexure P-1") stamped in the top margin of each annexed document's first
# page, in the page numbers' font, size and colour.
ANNEXURE_DEFAULT_DOC_NUMBERS = {"enabled": True, "name": "Annexure", "prefix": "", "first": 1}
ANNEXURE_DOC_NUMBER_NAMES = ("Annexure", "Document", "Attachment", "")
ANNEXURE_DOC_NUMBER_PREFIX_MAX = 6


def sanitize_doc_numbers(raw, fallback=None):
    fallback = fallback if isinstance(fallback, dict) else ANNEXURE_DEFAULT_DOC_NUMBERS
    raw = raw if isinstance(raw, dict) else {}

    def pick(key, ok, convert=lambda v: v):
        for src in (raw, fallback):
            try:
                v = convert(src.get(key))
            except (TypeError, ValueError):
                continue
            if ok(v):
                return v
        return ANNEXURE_DEFAULT_DOC_NUMBERS[key]

    out = {
        "enabled": bool(raw["enabled"]) if "enabled" in raw else bool(fallback.get("enabled", ANNEXURE_DEFAULT_DOC_NUMBERS["enabled"])),
        "name": pick("name", lambda v: v in ANNEXURE_DOC_NUMBER_NAMES),
        "prefix": pick("prefix", lambda v: isinstance(v, str) and len(v) <= ANNEXURE_DOC_NUMBER_PREFIX_MAX and v.isprintable(),
                       lambda v: v.strip() if isinstance(v, str) else v),
        "first": pick("first", lambda v: 1 <= v <= REPORT_PAGE_NUMBER_FIRST_MAX, int),
    }
    if not out["name"] and not out["prefix"]:
        out["prefix"] = "D"  # a bare number is not a label
    return out


def doc_number_label(dn, index):
    """The label of the `index`th (0-based) numbered document."""
    return f"{dn['name']} {dn['prefix']}{dn['first'] + index}".lstrip()


def stamp_doc_numbers(doc, dn, pn, m, first_pages, first_doc=0):
    """Stamps each document's label in the top margin band of its first page
    (`first_pages`: page indexes into `doc`, one per numbered document, the
    first of them being document number `first_doc`) --
    at the top right, or the top left when the page number is top right."""
    if not dn["enabled"] or m["header"] <= 0:
        return
    fs = pn["fontSize"]
    align = "left" if pn["position"] == "top-right" else "right"
    css = f"font-family: {pn['font']}, Helvetica, Arial, sans-serif; font-size: {fs}pt; color: {pn['color']}; margin: 0; text-align: {align};"
    box_h = fs * 1.6
    for n, i in enumerate(first_pages):
        r = doc[i].rect
        left, right = r.x0 + m["left"], r.x1 - m["right"]
        half = (left, (left + right) / 2) if align == "left" else ((left + right) / 2, right)
        mid = r.y0 + m["header"] / 2
        box = fitz.Rect(half[0], mid - box_h / 2, half[1], mid + box_h / 2)
        doc[i].insert_htmlbox(box + (0, PAGE_NUMBER_TEXT_DROP * fs, 0, PAGE_NUMBER_TEXT_DROP * fs),
                              f'<p style="{css}">{html_escape(doc_number_label(dn, first_doc + n))}</p>')


class InMemoryUploadRequest(Request):
    """Keep every uploaded file in memory. Werkzeug's default spools uploads
    over 500 KB into a temp file on disk, which would be unencrypted."""

    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        return io.BytesIO()


app = Flask(__name__)
app.request_class = InMemoryUploadRequest
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200 MB, matches nginx client_max_body_size
# Behind a reverse proxy every request arrives from the proxy's address, so
# take the client's from X-Forwarded-For -- but only as many proxies' worth as
# TRUSTED_PROXY_HOPS says (0 = none, e.g. local development), since a client
# can put anything it likes in that header. X-Forwarded-Proto is trusted the
# same way so absolute links (e.g. share-key URLs, built from the domain the
# visitor used) come out as https://, not http://.
_proxy_hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "0"))
if _proxy_hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_hops, x_proto=_proxy_hops)
memlog.init_app(app)  # memory use after each request, in the journal -- first, to see requests the gates turn away too
# Keeps the site closed until the encryption key has been entered -- must be
# registered before auth.bp, whose gate reads encrypted columns. See key_gate.py.
app.register_blueprint(key_gate.bp)
# Sign-up/sign-in/sign-out, plus a before-request gate that keeps every other
# route behind a signed-in session and sets g.user -- see auth.py.
app.register_blueprint(auth.bp)


case_tracker_viewer = None  # the crawler's viewer module once mounted (see below)


def _mount_case_tracker() -> None:
    """Serve the case progress crawler's viewer (../case_progress_crawler/viewer.py) under /case_tracker/, in this
    process, so it shares the sign-in above (it is just more routes behind the same gate). Its modules are put at the
    end of sys.path, so this app's own modules (storage ...) always win; the crawler keeps its database access in
    progress_storage.py, with its own CASE_PROGRESS_DATABASE_URL. CASE_PROGRESS_DIR overrides where the crawler is;
    if it isn't there (e.g. a deployment that ships only this app) the tracker is simply not mounted."""
    crawler_dir = Path(os.environ.get("CASE_PROGRESS_DIR") or Path(__file__).resolve().parent.parent / "case_progress_crawler")
    if not (crawler_dir / "viewer.py").is_file():
        print(f"case tracker not mounted: {crawler_dir}/viewer.py not found")
        return
    sys.path.append(str(crawler_dir))
    import viewer  # the crawler's

    global case_tracker_viewer
    case_tracker_viewer = viewer
    viewer.bookmark_store = storage  # signed-in users can bookmark cases; the bookmarks are kept with their accounts
    app.register_blueprint(viewer.bp, url_prefix="/case_tracker")


_mount_case_tracker()
hearing_alerts.start(lambda: case_tracker_viewer)  # emails when a hearing's record first appears (a no-op without POSTMARK_TOKEN)
restart_notice.start()  # emails the administrators when server updates are waiting for a restart (a no-op without POSTMARK_TOKEN)
os_support_notice.start()  # emails the administrators well before the server's Linux release stops being supported

# Word and Excel files are converted to PDF as they come in (see office_convert.py).
UPLOAD_EXTENSIONS = {".pdf": "pdf", **{ext: "pdf" for ext in office_convert.EXTENSIONS}}


class DocumentError(Exception):
    def __init__(self, message, status=404, unlock=None, signin=False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.unlock = unlock  # (kind, object id) whose key prompt to offer with the message
        self.signin = signin  # send a page request to the sign-in page rather than show the error


@app.errorhandler(key_manager.KeyNotAvailable)
def handle_key_not_available(err):
    # Backstop for key_gate.require_key_in_memory: if a request still reaches
    # encrypted data without the key, send it to the key entry page.
    if request.path.startswith("/api/"):
        return jsonify({"error": "The encryption key has not been entered yet. An administrator must enter it."}), 503
    if request.endpoint == "key_gate.encryption_key":
        raise err  # never redirect the key page to itself
    return redirect(url_for("key_gate.encryption_key"))


@app.errorhandler(storage.DeleteBlocked)
def handle_delete_blocked(err):
    return handle_document_error(DocumentError(str(err), 400))


@app.errorhandler(storage.DocumentLocked)
def handle_document_locked(err):
    return handle_document_error(DocumentError(str(err), 423))


_splits_resumed = False


@app.before_request
def resume_interrupted_splits():
    """Once the encryption key is in memory (it is lost on every restart), carries on with any document split that
    a crash or restart cut short -- the journal says exactly where it was. Tried once per process."""
    global _splits_resumed
    if _splits_resumed or not key_manager.KeyManager().is_key_in_memory():
        return None
    _splits_resumed = True
    try:
        n = splitter.resume_unfinished()
        if n:
            app.logger.warning("Resumed %d interrupted document split(s)", n)
    except Exception:
        _splits_resumed = False  # try again on the next request
        app.logger.exception("Could not resume interrupted document splits")
    return None


@app.errorhandler(DocumentError)
def handle_document_error(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": err.message}), err.status
    next_url = request.full_path if request.query_string else request.path
    if err.signin:
        return redirect(url_for("auth.signin", next=next_url))
    if err.unlock:
        return auth.render_unlock(*err.unlock, next_url, err.message, err.status)
    return render_template("error.html", message=err.message), err.status


# ---------------------------------------------------------------------------
# Per-object access (see db/migrations/001_users_and_access.sql). A viewer
# can read an object; a creator ("View and create", granted on a cause only)
# can also create things under the cause -- cases, allegations, reports,
# uploaded documents -- and edit what they created, as its owner; an editor
# can also change everything under it (and create too); and only an owner --
# whoever created the object -- can delete it. A user with no
# role on an object gets the same 404 as for one that doesn't exist, so ids
# can't be probed for.
# ---------------------------------------------------------------------------
ROLE_RANK = {"viewer": 1, "creator": 2, "editor": 3, "owner": 4}
ACCESS_LABELS = {"cause": "cause", "case": "case", "report": "report", "source": "document", "allegation": "allegation"}


def raise_no_access(kind, object_id, message):
    """The 404 for an object the user can't reach -- except that a guest
    whose key for it has been switched off or deleted is told so."""
    if g.user.is_guest:
        if storage.has_deactivated_key(-g.user.id, kind, object_id):
            raise DocumentError(auth.KEY_DEACTIVATED_MESSAGE, 403)
        if storage.has_deleted_key(-g.user.id, kind, object_id):
            # Offer the key prompt too, if the object has other keys to try.
            unlock = (kind, object_id) if storage.object_has_keys(kind, object_id) else None
            raise DocumentError(auth.KEY_DELETED_MESSAGE, 403, unlock=unlock)
        # A key holder with no access and no key of theirs to blame: offer the
        # key prompt if the object has keys, otherwise sign in.
        if storage.object_has_keys(kind, object_id):
            raise DocumentError(message, 404, unlock=(kind, object_id))
        raise DocumentError(message, 404, signin=True)
    raise DocumentError(message, 404)


def has_role(kind, object_id, min_role):
    role = storage.get_role(g.user.id, kind, object_id)
    return role is not None and ROLE_RANK[role] >= ROLE_RANK[min_role]


def is_shared_with_me(kind, object_id):
    """Whether the user reached this object through a collaborator's sharing rather than owning it (a guest's
    Share link doesn't count: guests have no Collaborations page)."""
    return not g.user.is_guest and storage.get_role(g.user.id, kind, object_id) not in (None, "owner")


def require_role(kind, object_id, min_role="viewer"):
    label = ACCESS_LABELS[kind]
    role = storage.get_role(g.user.id, kind, object_id)
    if role is None:
        raise_no_access(kind, object_id, f"No {label} with id {object_id!r}")
    if ROLE_RANK[role] < ROLE_RANK[min_role]:
        action = "delete" if min_role == "owner" else "change"
        raise DocumentError(f"You don't have permission to {action} this {label}", 403)
    return role


def log_activity(action, kind, object_id, detail=""):
    """Records a download, first view of the day, or save of a resource in the
    activity log of every cause it sits under (see storage.log_activity). The
    request is already authorised by now; a failure to log never fails it."""
    try:
        storage.log_activity(action, kind, object_id, g.user.id, detail)
    except Exception:
        app.logger.exception("Could not log %s of %s %s", action, kind, object_id)


def _as_allegation_role(cause_role):
    """What a role on a cause means for an allegation beneath it: creating
    allegations (a "creator"'s right) isn't changing them, so it counts as viewing."""
    return "viewer" if cause_role == "creator" else cause_role


def require_allegation_role(allegation, min_role="viewer"):
    """An allegation is governed by the better of the user's role on its
    cause and their role on the allegation itself (a collaborator may be
    given one without the other)."""
    roles = [_as_allegation_role(storage.get_role(g.user.id, "cause", allegation["cause_id"])),
             storage.get_role(g.user.id, "allegation", allegation["id"])]
    best = max((r for r in roles if r), key=ROLE_RANK.get, default=None)
    if best is None:
        raise_no_access("allegation", allegation["id"], f"No allegation with id {allegation['id']!r}")
    if ROLE_RANK[best] < ROLE_RANK[min_role]:
        raise DocumentError("You don't have permission to change this allegation", 403)
    return best


def allegation_roles(allegations):
    """{allegation id: role} -- the better of the user's roles on the
    allegation's cause and on the allegation itself (as in
    require_allegation_role)."""
    cause_roles = {c["id"]: _as_allegation_role(c["role"]) for c in storage.list_causes(g.user.id)}
    roles = {}
    for a in allegations:
        candidates = [cause_roles.get(a["cause_id"])]
        if not any(r in ("owner", "editor") for r in candidates):
            candidates.append(storage.get_role(g.user.id, "allegation", a["id"]))
        roles[a["id"]] = max((r for r in candidates if r), key=ROLE_RANK.get, default="viewer")
    return roles


def with_allegation_roles(allegations):
    roles = allegation_roles(allegations)
    items = attach_cause_owners(attach_owners("allegation", [{**a, "role": roles[a["id"]]} for a in allegations]))
    return attach_item_creators(items, ("inculpatory", "exculpatory", "to_prove"))


def visible_allegations():
    return storage.list_allegations(storage.accessible_ids(g.user.id, "cause"), storage.accessible_ids(g.user.id, "allegation"))


def require_link_target(fields, what, adding=False):
    """The one cause or case a report/source is being associated with,
    from `fields` (a JSON body or form) carrying exactly one of cause_id /
    case_id -- the user must be able to create things under it. Editing a case includes adding things to it, so
    when `adding`, a cause where the user can edit some case also passes. Returns ("cause" | "case",
    id), the shape storage's link functions take."""
    cause_id, case_id = fields.get("cause_id"), fields.get("case_id")
    if bool(cause_id) == bool(case_id):
        raise DocumentError(f"Choose one cause or case to associate {what} with", 400)
    target_kind, target_id = ("cause", cause_id) if cause_id else ("case", case_id)
    if not isinstance(target_id, str) or not DOC_ID_RE.match(target_id):
        raise DocumentError(f"Invalid {target_kind} id: {target_id!r}", 400)
    if adding and target_kind == "cause" and case_only_cause(target_id) and editable_cases_in_cause(target_id):
        return target_kind, target_id
    require_role(target_kind, target_id, "creator")
    return target_kind, target_id


def can_create_items():
    """Whether this user can create new causes' children (cases,
    allegations, reports, uploads): anyone signed in can, since a cause is
    made on the fly; a guest (key session) never can."""
    return not g.user.is_guest


def editable_case_ids():
    """Ids of the cases the user can edit: the only ones they may newly associate something with."""
    return {c["id"] for c in storage.list_cases(g.user.id) if c["role"] in ("owner", "editor")}


def editable_cases():
    """{"id", "name"} of every case the user can edit, most recently
    updated first."""
    cases = [c for c in storage.list_cases(g.user.id) if c["role"] in ("owner", "editor")]
    cases.sort(key=lambda c: c["updated_at"], reverse=True)
    return [{"id": c["id"], "name": c["name"] or c["id"]} for c in cases]


def editable_causes():
    """{"id", "title"} of every cause the user can edit, most recently
    updated first."""
    causes = [c for c in storage.list_causes(g.user.id) if c["role"] in ("owner", "editor")]
    causes.sort(key=lambda c: c["updated_at"], reverse=True)
    return [{"id": c["id"], "title": c["title"] or c["id"]} for c in causes]


# ---------------------------------------------------------------------------
# Document resolution helpers
# ---------------------------------------------------------------------------

def normalize_type(raw_type):
    t = (raw_type or "pdf").strip().lower()
    if t == "pdf":
        return "pdf"
    if t in ("docx", "doc", "word"):
        return "docx"
    raise DocumentError(f"Unsupported document type: {raw_type!r}", 400)


def check_doc_id(doc_id):
    if not doc_id or not DOC_ID_RE.match(doc_id):
        raise DocumentError(f"Invalid document id: {doc_id!r}", 400)


def check_report_id(report_id):
    if not report_id or not DOC_ID_RE.match(report_id):
        raise DocumentError(f"Invalid report id: {report_id!r}", 400)


def add_cause_titles(items, only_cause=None):
    """Sets item["cause_titles"] on each report/document dict: the titles of
    the causes it is associated with directly (cause_ids) or through a
    linked case (case_ids), sorted, for display on its card. With
    `only_cause` (a cause id, or a collection of them), returns just the
    items associated with any of those causes. Also sets item["all_cause_ids"]."""
    only = {only_cause} if isinstance(only_cause, str) else set(only_cause or ())
    titles = {c["id"]: c["title"] or c["id"] for c in storage.list_causes(g.user.id) + storage.list_cause_names_only(g.user.id)}
    case_cause = {c["id"]: c["cause_id"] for c in storage.list_cases(g.user.id)}
    kept = []
    for item in items:
        ids = set(item.get("cause_ids", ())) | {case_cause[i] for i in item.get("case_ids", ()) if i in case_cause}
        if only and not only & ids:
            continue
        item["all_cause_ids"] = sorted(ids)
        item["cause_titles"] = sorted(titles[i] for i in ids if i in titles)
        kept.append(item)
    return kept


def attach_owners(kind, items):
    """Sets item["owner_name"] on each cause / case / allegation / document dict for its card: its owner's name, or "You". Left
    out for guests -- someone who got in with a link isn't told who the owner is."""
    if g.user.is_guest:
        return items
    owners = storage.owner_names(kind, [i["id"] for i in items])
    for item in items:
        owner = owners.get(item["id"])
        if owner:
            item["owner_name"] = "You" if owner[0] == g.user.id else owner[1]
    return items


def attach_cause_owners(items):
    """Sets item["cause_owner_id"] on each case / allegation dict: the user who owns the cause it sits under -- whose
    collaboration section it belongs in on the cases and allegations pages. Left out for guests."""
    if g.user.is_guest:
        return items
    owners = storage.owner_names("cause", sorted({i["cause_id"] for i in items if i.get("cause_id")}))
    for item in items:
        owner = owners.get(item.get("cause_id"))
        if owner:
            item["cause_owner_id"] = owner[0]
    return items


def acting_user_id():
    """Who a newly added goal, hearing, evidence or to-prove item is recorded as added by (a guest has no account)."""
    return None if g.user.is_guest else g.user.id


def attach_item_creators(parents, list_keys):
    """Sets item["creator_name"] on every item in the named lists of a parent dict (or list of them) -- who added
    it: their name, or "You" -- leaving it off items from before creators were recorded, and for guests. Returns `parents`."""
    if g.user.is_guest:
        return parents
    plist = [parents] if isinstance(parents, dict) else parents
    items = [i for p in plist for key in list_keys for i in p.get(key, [])]
    names = storage.user_names(i.get("creator_id") for i in items)
    for i in items:
        creator = i.get("creator_id")
        if creator == g.user.id:
            i["creator_name"] = "You"
        elif creator in names:
            i["creator_name"] = names[creator]
        if i.get("by_ai"):
            asked = "you" if creator == g.user.id else names.get(creator)
            i["creator_name"] = f"AI (asked by {asked})" if asked else "AI"
        if i.get("ai_edited"):
            i["creator_name"] = f"{i.get('creator_name') or 'unknown'} · rewritten by AI"
    return parents


def default_cause_only(create=False):
    """The id to filter the reports/documents lists by when the request
    carries ?default_cause=1 (the cause picked in the title bar), else None."""
    return resolve_default_cause_id(create=create) if request.args.get("default_cause") else None


def list_source_docs(only_cause=None):
    """All uploaded source documents (pdf/docx/doc), as {"id", "type",
    "title"} dicts -- the same shape rendered into the annotations and
    reports pages' source pickers."""
    docs = storage.list_documents(g.user.id)
    for d in docs:
        d["type"] = normalize_type(d["type"])
    return add_cause_titles(docs, only_cause)


def switchable_source_docs(doc_id):
    """The documents in the annotations page's drop-down for switching away from `doc_id`: those sharing a cause with
    it, itself included; for a document in no cause, itself and those on the documents list."""
    docs = list_source_docs()
    current = [d for d in docs if d["id"] == doc_id]
    causes = {c for d in current for c in d["all_cause_ids"]}
    if causes:
        return [d for d in docs if causes & set(d["all_cause_ids"])]
    return current + [d for d in scoped_source_docs() if d["id"] != doc_id]


def recent_document_ids():
    return [] if g.user.is_guest else storage.recently_viewed_documents(g.user.id)


@app.route("/api/recent-documents")
def api_recent_documents():
    return jsonify(recent_document_ids())


def _get_pdf_bytes(doc_id, raw_type, min_role="viewer"):
    """Validates doc_id/raw_type and the user's access to that document, and
    returns (pdf_bytes, norm_type) -- storage.get_document_pdf_bytes handles
    fetching the right bytes and, for a Word document, converting+caching a
    PDF rendering of it; this is just the existence/access check and error
    translation for callers who don't already know the document exists."""
    check_doc_id(doc_id)
    norm_type = normalize_type(raw_type)
    require_role("source", doc_id, min_role)
    if storage.get_document_type(doc_id) is None:
        raise DocumentError(f"No document with id {doc_id!r}", 404)
    try:
        return storage.get_document_pdf_bytes(doc_id), norm_type
    except storage.StorageError as exc:
        raise DocumentError(str(exc), 500) from exc


def _check_pdf_access(doc_id, raw_type, min_role="viewer"):
    """The validation and access checks of _open_pdf, without touching the file. Returns the
    normalised type."""
    check_doc_id(doc_id)
    norm_type = normalize_type(raw_type)
    require_role("source", doc_id, min_role)
    if storage.get_document_type(doc_id) is None:
        raise DocumentError(f"No document with id {doc_id!r}", 404)
    return norm_type


def _open_pdf(doc_id, raw_type, min_role="viewer"):
    """Like _get_pdf_bytes, but returns (file, norm_type) with `file` a seekable binary file that
    decrypts on demand instead of the whole PDF in memory. The caller closes it."""
    norm_type = _check_pdf_access(doc_id, raw_type, min_role)
    try:
        return storage.open_document_pdf(doc_id), norm_type
    except storage.StorageError as exc:
        raise DocumentError(str(exc), 500) from exc


# PDFium is not thread-safe, so every use of it is serialised. That also caps how many pages are
# being rendered (and held in memory) at once, which is what keeps big documents cheap.
_pdfium_lock = threading.Lock()

# Whole-document work (the annotated-PDF download, building an annexure) has to hold entire documents in
# memory, so only one such job runs at a time; everything else (viewing, snippets) stays cheap and concurrent.
_heavy_lock = threading.Semaphore(1)


# Open PDFium documents, kept between requests (guarded by _pdfium_lock): opening one means parsing the
# whole PDF's page tree and cross-reference table, which for a large document cost more than drawing the
# page. Uploaded PDFs never change, so an entry stays valid until its document is deleted (_pdfium_forget).
# Each entry holds its own decrypting file, read lazily, so it costs little memory.
_pdfium_docs = collections.OrderedDict()  # doc_id -> (file, PdfDocument)
_PDFIUM_DOCS_MAX = 3


def _pdfium_cached_doc(doc_id):
    """The open PdfDocument for `doc_id`. The caller must hold _pdfium_lock."""
    import pypdfium2 as pdfium
    entry = _pdfium_docs.get(doc_id)
    if entry is not None:
        _pdfium_docs.move_to_end(doc_id)
        return entry[1]
    f = storage.open_document_pdf(doc_id)
    try:
        doc = pdfium.PdfDocument(f)
    except Exception:
        f.close()
        raise
    _pdfium_docs[doc_id] = (f, doc)
    while len(_pdfium_docs) > _PDFIUM_DOCS_MAX:
        _close_pdfium_entry(_pdfium_docs.popitem(last=False)[1])
    return doc


def _close_pdfium_entry(entry):
    f, doc = entry
    for closer in (doc.close, f.close):
        try:
            closer()
        except Exception:
            app.logger.warning("Closing a cached PDF failed", exc_info=True)
    memtrim.release_memory()


def _pdfium_forget(doc_id):
    ai_materials.forget_text(doc_id)
    with _pdfium_lock:
        entry = _pdfium_docs.pop(doc_id, None)
        if entry is not None:
            _close_pdfium_entry(entry)


def _pdfium_render_region(f, page, zoom, clip=None, doc_id=None, max_pixels=None):
    """Render 1-based `page` of the PDF in seekable file `f` with PDFium, reading only the parts of the
    file it needs. `clip` is (x, y, w, h) as fractions of the page, or None for the whole page; PDFium
    draws only that region, so a high-dpi snippet never allocates a whole high-dpi page. `zoom` is a
    number (x 72 dpi) or a function of the region's width in points. With `doc_id`, the document is
    taken from the open-document cache instead of being opened from `f`. Returns
    (PIL image, (region x0, y0 in points), (page width, height in points), zoom used), or None if
    `page` is out of range. With `max_pixels`, the zoom is lowered so the image has no more pixels than that. Raises if PDFium cannot read the file."""
    import pypdfium2 as pdfium
    with _pdfium_lock:
        doc = _pdfium_cached_doc(doc_id) if doc_id else pdfium.PdfDocument(f)
        try:
            if not (1 <= page <= len(doc)):
                return None
            pg = doc[page - 1]
            try:
                w, h = pg.get_size()
                x0, y0, x1, y1 = 0.0, 0.0, w, h
                if clip is not None:
                    cx, cy, cw, ch = clip
                    x0, y0 = max(0.0, cx * w), max(0.0, cy * h)
                    x1, y1 = min(w, min(cx + cw, 1.0) * w), min(h, min(cy + ch, 1.0) * h)
                    if x1 <= x0 or y1 <= y0:
                        raise ValueError("empty clip")
                z = zoom(x1 - x0) if callable(zoom) else zoom
                if max_pixels:
                    z = min(z, (max_pixels / ((x1 - x0) * (y1 - y0))) ** 0.5)
                img = pg.render(scale=z, crop=(x0, h - y1, w - x1, y0)).to_pil()
                return img, (x0, y0), (w, h), z
            finally:
                pg.close()
        except Exception:
            if doc_id:  # don't keep a document that just failed
                entry = _pdfium_docs.pop(doc_id, None)
                if entry is not None:
                    _close_pdfium_entry(entry)
            raise
        finally:
            if not doc_id:
                doc.close()


def _pdfium_page_text(doc_id, page, hidden=(), chars=False):
    """The text of 1-based `page` as runs for the annotator's text layer: {"t": text, "x", "y", "w", "h" as
    fractions of the page as displayed, "rot": 0/90/180/270 clockwise, the way the writing runs}. A run ends at
    a line break, a change of direction or a wide gap (the next table column). Characters touching a rectangle
    in `hidden` (blackout annotations) are left out. None if `page` is out of range. With `chars`, each run also has
    "c": the box of each character of "t" (None for a space), as (x0, y0, x1, y1)."""
    import ctypes
    import pypdfium2.raw as pdfium_c
    scale = 1_000_000  # FPDF_PageToDevice answers in whole device units
    with _pdfium_lock:
        doc = _pdfium_cached_doc(doc_id)
        if not (1 <= page <= len(doc)):
            return None
        pg = doc[page - 1]
        textpage = None
        try:
            textpage = pg.get_textpage()

            def shown(x, y):  # page coordinates to fractions of the page as displayed (crop box and /Rotate applied)
                dx, dy = ctypes.c_int(), ctypes.c_int()
                pdfium_c.FPDF_PageToDevice(pg.raw, 0, 0, scale, scale, 0, x, y, dx, dy)
                return dx.value / scale, dy.value / scale

            w_pt, h_pt = pg.get_size()
            runs, run = [], None

            def finish():
                nonlocal run
                if run and run["t"].strip():
                    x0, y0, x1, y1 = run["box"]
                    dx, dy = (run["last"][0] - run["first"][0]) * w_pt, (run["last"][1] - run["first"][1]) * h_pt
                    if abs(dx) >= abs(dy):
                        rot = 180 if dx < 0 else 0
                    else:
                        rot = 90 if dy > 0 else 270
                    runs.append({"t": run["t"].strip(), "rot": rot, "x": round(x0, 5), "y": round(y0, 5),
                                 "w": round(x1 - x0, 5), "h": round(y1 - y0, 5),
                                 **({"c": run["c"][:len(run["t"].strip())]} if chars else {})})
                run = None

            rect = pdfium_c.FS_RECTF()
            for i in range(textpage.count_chars()):
                code = pdfium_c.FPDFText_GetUnicode(textpage.raw, i)
                if code in (10, 13):
                    finish()
                    continue
                char = chr(code) if code >= 32 and not 0xD800 <= code <= 0xDFFF else " "
                if char.isspace():
                    if run:
                        run["t"] += " "
                        run["c"].append(None)
                    continue
                if not pdfium_c.FPDFText_GetLooseCharBox(textpage.raw, i, rect):
                    continue
                (ax, ay), (bx, by) = shown(rect.left, rect.top), shown(rect.right, rect.bottom)
                box = (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
                if any(box[0] < a["x"] + a["w"] and box[2] > a["x"] and box[1] < a["y"] + a["h"] and box[3] > a["y"]
                       for a in hidden):
                    finish()
                    continue
                centre = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
                angle = round(pdfium_c.FPDFText_GetCharAngle(textpage.raw, i), 1)
                if run:
                    old = run["box"]
                    gap_x = max(box[0] - old[2], old[0] - box[2], 0) * w_pt
                    gap_y = max(box[1] - old[3], old[1] - box[3], 0) * h_pt
                    size = max(min((box[2] - box[0]) * w_pt, (box[3] - box[1]) * h_pt), 4)
                    if angle != run["angle"] or max(gap_x, gap_y) > 3 * size:
                        finish()
                if run:
                    old = run["box"]
                    run["box"] = (min(old[0], box[0]), min(old[1], box[1]), max(old[2], box[2]), max(old[3], box[3]))
                    run["t"] += char
                    run["c"].append(box)
                    run["last"] = centre
                else:
                    run = {"t": char, "c": [box], "box": box, "first": centre, "last": centre, "angle": angle}
            finish()
            return runs
        finally:
            if textpage is not None:
                textpage.close()
            pg.close()


def _pdfium_page_sizes(f):
    import pypdfium2 as pdfium
    with _pdfium_lock:
        doc = pdfium.PdfDocument(f)
        try:
            return [doc.get_page_size(i) for i in range(len(doc))]
        finally:
            doc.close()


def new_object_id():
    """An opaque id for a new document, report, case, cause or template. It appears in URLs, so it must
    not be derived from anything a user typed (patient names especially)."""
    return uuid.uuid4().hex


def slugify_report_name(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:50] or "document"


def require_creatable_cause(raw):
    """A cause a case or allegation is being put under -- the user must be
    able to create things in it (View and create, edit or own)."""
    if not isinstance(raw, str) or not DOC_ID_RE.match(raw):
        raise DocumentError(f"Invalid cause id: {raw!r}", 400)
    require_role("cause", raw, "creator")
    return raw





def require_addable_cause(raw):
    """A cause something is being added to: the user must hold a create role on it, or be able to edit a case in it
    (editing a case includes adding things to its cause; such things may be linked only to cases the user can edit)."""
    if isinstance(raw, str) and DOC_ID_RE.match(raw) and case_only_cause(raw) and editable_cases_in_cause(raw):
        return raw
    return require_creatable_cause(raw)


def create_default_cause():
    if g.user.is_guest:
        raise DocumentError("Guests can't create new items. Sign in with an account to do that.", 403)
    return storage.create_general_cause(g.user.id)


# ---------------------------------------------------------------------------
# Whose account the user is working in. Normally their own; when collaborators have shared things with them, a
# dropdown in the title bar lets them work in a collaborator's account instead (the "view_owner" cookie): the lists
# then show what that collaborator owns and the user can reach, and anything new goes where the collaborator has let
# the user create -- a cause they can create in, or a cause holding cases they can edit (the "view_target" cookie,
# "cause:<id>"; in the latter, new things are tied to those cases). With no such place there is no way to create
# anything in that account.
# ---------------------------------------------------------------------------

VIEW_OWNER_COOKIE = "view_owner"
VIEW_TARGET_COOKIE = "view_target"


def collaborator_accounts():
    """[{"id", "label"}] of the confirmed collaborators who have shared something with the user, by name (else email),
    for the title bar's account dropdown. Empty for a guest."""
    if g.user.is_guest:
        return []
    if not hasattr(g, "collaborator_accounts"):
        ids = [c["other_id"] for c in storage.list_collaborations(g.user.id) if c["status"] == "confirmed"]
        ids = [i for i in ids if any(storage.list_shared_objects(i, g.user.id).values())]
        names = storage.user_names(ids)
        g.collaborator_accounts = sorted(({"id": i, "label": names.get(i, str(i))} for i in ids), key=lambda a: a["label"].lower())
    return g.collaborator_accounts


def viewing_owner_id():
    """The collaborator whose account the user is working in, or None for their own."""
    raw = request.cookies.get(VIEW_OWNER_COOKIE, "")
    if not raw.isdigit() or g.user.is_guest:
        return None
    owner = int(raw)
    return owner if any(a["id"] == owner for a in collaborator_accounts()) else None


def creation_targets(owner_id):
    """[{"value": "cause:<id>", "label"}] where the user may create things in this collaborator's account: the causes
    they can create in, and the causes holding cases they can edit (there they create only within those cases -- see
    case_only_cause)."""
    causes = [c for c in storage.list_causes(g.user.id) if c["role"] in ("editor", "creator")]
    cause_owners = storage.owner_names("cause", [c["id"] for c in causes])
    causes = [c for c in causes if cause_owners.get(c["id"], (None,))[0] == owner_id]
    causes.sort(key=lambda c: c["updated_at"], reverse=True)
    targets = [{"value": f"cause:{c['id']}", "label": c["title"] or c["id"]} for c in causes]
    taken = {c["id"] for c in causes}
    cases = [c for c in storage.list_cases(g.user.id) if c["role"] in ("owner", "editor") and c["cause_id"] not in taken]
    case_cause_owners = storage.owner_names("cause", sorted({c["cause_id"] for c in cases}))
    cases = [c for c in cases if case_cause_owners.get(c["cause_id"], (None,))[0] == owner_id]
    cases.sort(key=lambda c: c["updated_at"], reverse=True)
    # A cause the user holds no role on is still named (see list_cause_names_only).
    cause_titles = {c["id"]: c["title"] or c["id"] for c in storage.list_causes(g.user.id) + storage.list_cause_names_only(g.user.id)}
    for case in cases:
        value = f"cause:{case['cause_id']}"
        if not any(t["value"] == value for t in targets):
            targets.append({"value": value, "label": cause_titles.get(case["cause_id"], case["cause_id"])})
    return targets


def case_only_cause(cause_id):
    """Whether the user can create in this cause only through cases they can edit in it (they hold no create role on
    the cause itself)."""
    return not has_role("cause", cause_id, "creator")


def editable_cases_in_cause(cause_id):
    """The cases in this cause the user can edit, most recently updated first."""
    cases = [c for c in storage.list_cases(g.user.id) if c["role"] in ("owner", "editor") and c["cause_id"] == cause_id]
    return sorted(cases, key=lambda c: c["updated_at"], reverse=True)


def creation_target():
    """("cause", id) where new things go in the collaborator's account being worked in; None if there is none
    (or the user is working in their own account)."""
    owner = viewing_owner_id()
    if owner is None:
        return None
    if not hasattr(g, "creation_target"):
        targets = creation_targets(owner)
        wanted = request.cookies.get(VIEW_TARGET_COOKIE, "")
        chosen = next((t["value"] for t in targets if t["value"] == wanted), targets[0]["value"] if targets else None)
        g.creation_target = tuple(chosen.split(":", 1)) if chosen else None
    return g.creation_target


def resolve_default_cause_id(exclude_cause_id=None, create=True):
    """The user's default cause (see users.default_cause_id) -- the cause
    they last selected, as long as they can still create in it (View and
    create, edit or own); else the most recently updated cause they can; else (when `create`) a freshly
    created "General" cause they own, so a case or new report/source is
    never left without one. `exclude_cause_id` is passed when reassigning
    cases off a cause that's about to be deleted, so that cause is never
    offered back as its own replacement.
    Causes of their own only: working in a collaborator's account, it is the cause chosen for it (None if they can
    create there only within cases, or there is nothing they can create in)."""
    if viewing_owner_id() is not None:
        target = creation_target()
        if target and target[1] != exclude_cause_id and not case_only_cause(target[1]):
            return target[1]
        if create:
            raise DocumentError("You can't create anything in this account: the collaborator hasn't given you access to create in it", 403)
        return None
    default = storage.get_default_cause(g.user.id)
    if default and default != exclude_cause_id and (
            has_role("cause", default, "creator") if g.user.is_guest else storage.get_role(g.user.id, "cause", default) == "owner"):
        return default
    fallback = storage.most_recently_updated_creatable_cause_id(g.user.id, exclude=exclude_cause_id, owned_only=not g.user.is_guest)
    return fallback or (create_default_cause() if create else None)


def default_cause_link():
    """The association every newly created report or uploaded source gets:
    the user's default cause (or, in a collaborator's account, the cause chosen for it). Whatever
    resolve_default_cause_id fell back to is saved as the default, so it stays put from then on."""
    if viewing_owner_id() is not None:
        target = creation_target()
        if target is None:
            resolve_default_cause_id()  # raises: nothing to create in
        return target
    cause_id = resolve_default_cause_id()
    storage.set_default_cause(g.user.id, cause_id)
    return "cause", cause_id


def default_cause_for_display():
    """{"id", "title"} of the cause new reports/uploads will be associated
    with, for showing on the page -- None if one would have to be created
    first (resolving it here, on a GET, never creates anything)."""
    if viewing_owner_id() is not None:
        target = creation_target()
        if target is None:
            return None
        cause = storage.get_cause(target[1])
        return {"id": target[1], "title": (cause or {}).get("title") or target[1]}
    cause_id = resolve_default_cause_id(create=False)
    cause = storage.get_cause(cause_id) if cause_id else None
    return {"id": cause_id, "title": cause["title"] or cause_id} if cause else None


def can_create_here():
    """Whether anything can be created in the account being worked in: always in the user's own; in a collaborator's,
    only where they have given the user cause-level create or case-level edit access."""
    if viewing_owner_id() is not None:
        return creation_target() is not None
    return can_create_items()


def can_create_cases_here():
    """Whether new cases can be: in a collaborator's account that takes a cause the user can create in."""
    if viewing_owner_id() is not None:
        target = creation_target()
        return bool(target and not case_only_cause(target[1]))
    return can_create_items()


def in_viewed_account(kind, items, id_key="id"):
    """In a collaborator's account, `items` (dicts of cause / case / allegation / report / document `kind`) cut down to those
    the collaborator owns or the user themself created there (an uploader owns what they upload, whoever's account it
    sits in); in the user's own, as they are."""
    owner = viewing_owner_id()
    if owner is None:
        return items
    owners = storage.owner_names(kind, [i[id_key] for i in items])
    # Documents and reports belong to the workspace owner alone (uploads and new reports there are registered to them); the user's own stay in their own.
    mine = (owner,) if kind in ("source", "report") else (owner, g.user.id)
    return [i for i in items if owners.get(i[id_key], (None,))[0] in mine]


def scoped_source_docs():
    """The documents on the annotations page: those of the default cause (the one picked in the title bar), or in a
    collaborator's account everything of theirs the user can reach."""
    if viewing_owner_id() is not None:
        return in_viewed_account("source", list_source_docs())
    return list_source_docs(resolve_default_cause_id(create=False))


@app.route("/api/me/view-owner", methods=["POST"])
def api_view_owner():
    """The title bar's account dropdown: work in a collaborator's account (owner_id) or, with none, the user's own."""
    body = request.get_json(silent=True) or {}
    raw = body.get("owner_id")
    owner = None
    if raw not in (None, ""):
        owner = raw if isinstance(raw, int) and not isinstance(raw, bool) else None
        if owner is None or not any(a["id"] == owner for a in collaborator_accounts()):
            raise DocumentError("That user hasn't shared anything with you", 400)
    resp = jsonify({"owner_id": owner})
    if owner is None:
        resp.delete_cookie(VIEW_OWNER_COOKIE, path="/")
    else:
        resp.set_cookie(VIEW_OWNER_COOKIE, str(owner), max_age=365 * 86400, samesite="Lax", httponly=True, path="/")
    resp.delete_cookie(VIEW_TARGET_COOKIE, path="/")
    return resp


def switch_account_to(owner_id):
    """A redirect to this same URL that first makes `owner_id` the account being worked in (so a link to something a
    collaborator shared opens in their account), or None when it already is."""
    if owner_id is None or owner_id == g.user.id or viewing_owner_id() == owner_id:
        return None
    if not any(a["id"] == owner_id for a in collaborator_accounts()):
        return None
    rest = [(k, v) for k, v in request.args.items(multi=True) if k != "owner"]
    resp = redirect(request.path + ("?" + urlencode(rest) if rest else ""))
    resp.set_cookie(VIEW_OWNER_COOKIE, str(owner_id), max_age=365 * 86400, samesite="Lax", httponly=True, path="/")
    resp.delete_cookie(VIEW_TARGET_COOKIE, path="/")
    return resp


def owner_link_id(kind, object_id):
    """For a link back to the Documents / Reports list from something a collaborator shared: the collaborator's id, to
    open that list in their account (?owner=); None for something the user owns."""
    if g.user.is_guest or not is_shared_with_me(kind, object_id):
        return None
    owner = storage.owner_names(kind, [object_id]).get(object_id)
    return owner[0] if owner else None


def switch_account_for_cause(cause_id):
    owner = storage.owner_names("cause", [cause_id]).get(cause_id)
    return switch_account_to(owner[0] if owner else None)


# The site's display name follows the domain the visitor used (the same app
# and database serve every domain); unknown hosts, e.g. localhost, get the default.
SITE_NAMES = {"medicalsafety.in": "Medical Safety", "caseplan.in": "Case Plan"}
SITE_URLS = {"Medical Safety": "https://medicalsafety.in", "Case Plan": "https://caseplan.in"}
DEFAULT_SITE_NAME = "Case Plan"


@app.context_processor
def inject_site_name():
    host = request.host.split(":")[0].lower().removeprefix("www.")
    name = SITE_NAMES.get(host, DEFAULT_SITE_NAME)
    other = next(n for n in SITE_URLS if n != name)
    return {"site_name": name, "other_site_name": other, "other_site_url": SITE_URLS[other]}


@app.context_processor
def inject_cause_picker():
    """The title bar's cause picker (templates/_cause_picker.html): the
    causes this user owns -- the one picked is the default -- or, working in a collaborator's account, the causes there
    they can create in and the cases they can edit. Also the account dropdown (templates/_owner_picker.html), which
    appears when collaborators have shared things with the user."""
    if not getattr(g, "user", None) or g.user.is_guest:
        return {}
    accounts = collaborator_accounts()
    owner = viewing_owner_id()
    shared = {"owner_choices": accounts, "owner_current": owner or "", "owner_view": owner is not None,
              "me_label": storage.user_names([g.user.id]).get(g.user.id, g.user.email) if accounts else "",
              "can_create_here": can_create_here(), "can_create_cases_here": can_create_cases_here()}
    if owner is not None:
        targets = creation_targets(owner)
        target = creation_target()
        return {**shared, "picker_causes": [{"id": t["value"], "title": t["label"]} for t in targets],
                "picker_current": f"{target[0]}:{target[1]}" if target else "",
                # A cause has no Share button: an admin who can edit this one gets "Invite…" beside the picker.
                "invite_cause": target[1] if target and target[0] == "cause"
                and storage.get_role(g.user.id, "cause", target[1]) == "editor"
                and can_invite_for_owner("cause", target[1]) else None}
    causes = [
        {"id": c["id"], "title": c["title"] or c["id"]}
        for c in storage.list_causes(g.user.id) if c["role"] == "owner"
    ]
    # Every user has a default cause: if theirs is gone (e.g. it was deleted
    # from under them by a collaborator), pick or create one and keep it.
    current = resolve_default_cause_id()
    if current != storage.get_default_cause(g.user.id):
        storage.set_default_cause(g.user.id, current)
    if current not in {c["id"] for c in causes}:
        causes = [{"id": current, "title": (storage.get_cause(current) or {}).get("title") or current}, *causes]
    return {**shared, "picker_causes": causes, "picker_current": current}


# ---------------------------------------------------------------------------
# Allegations workspace: allegations are standalone records (see
# templates/allegations.html, static/allegations.js), each carrying its own
# ordered inculpatory/exculpatory evidence lists, an ordered "to_prove" list
# (each item optionally linking to one or more evidence items from those
# same lists), plus an optional set of linked case ids -- an allegation can
# pertain to zero or more cases rather than belonging to exactly one, so the
# link lives on the allegation, not nested inside a case file. Plain text
# only (no rich formatting), so sanitizing is just shape/length
# whitelisting -- unlike sanitize_report_doc there's no HTML/ProseMirror
# tree to walk.
# ---------------------------------------------------------------------------
ALLEGATION_MAX_TITLE_CHARS = 300
ALLEGATION_MAX_TEXT_CHARS = 10_000
EVIDENCE_MAX_ITEMS = 300
CASE_MAX_COURT_CHARS = 200
CASE_MAX_NUMBER_CHARS = 100
CASE_ROLES = ("Complainant", "Plaintiff", "Appellant", "Defendant", "Petitioner", "Claimant", "Respondent")
CASE_MAX_PARTIES = 50
CASE_MAX_PARTY_CHARS = 300
CAUSE_TITLE_FONTS = ("", "Times New Roman", "Georgia", "Garamond", "Arial", "Helvetica", "Verdana", "Courier New", "Bookman Old Style", "Calibri")
CAUSE_TITLE_MIN_FONT_SIZE, CAUSE_TITLE_MAX_FONT_SIZE = 6, 72
CAUSE_TITLE_TEMPLATE_MAX_CHARS = 20000
CASE_MAX_DATE_CHARS = 40
HEARING_MAX_ITEMS = 300
HEARING_DOC_MAX_ITEMS = 100
ALLEGATION_MAX_CASE_LINKS = 50


def _sanitize_item_id(raw):
    return raw[:64] if isinstance(raw, str) and raw else uuid.uuid4().hex[:12]


def _sanitize_text(raw, max_chars):
    return raw.strip()[:max_chars] if isinstance(raw, str) else ""


def sanitize_parties(raw, existing):
    """The case's parties, in order. `raw` is a list of {id, side, name};
    entries with no name or an unknown side are dropped."""
    if raw is None:
        return existing
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:CASE_MAX_PARTIES]:
        if not isinstance(item, dict) or item.get("side") not in ("complainant", "respondent"):
            continue
        name = _sanitize_text(item.get("name"), CASE_MAX_PARTY_CHARS)
        if not name:
            continue
        # Fresh ids on every save: party ids are global primary keys, so
        # never trust one sent by the client.
        out.append({"id": uuid.uuid4().hex[:12], "side": item["side"], "name": name})
    return out


def sanitize_cause_title_settings(body, existing):
    """Court location, template choice and font for the generated cause
    title -- each falls back to the saved value when not sent."""
    font = body.get("cause_title_font", existing.get("cause_title_font", ""))
    size = body.get("cause_title_font_size", existing.get("cause_title_font_size", 0))
    template_id = body.get("cause_title_template_id", existing.get("cause_title_template_id"))
    # A hand-edited cause title (ProseMirror doc); null/absent-with-no-saved
    # one means "generate it from the template".
    doc = body["cause_title_doc"] if "cause_title_doc" in body else existing.get("cause_title_doc")
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except ValueError:
            doc = None
    doc = sanitize_report_doc(doc, CAUSE_TITLE_TEMPLATE_MAX_CHARS) if isinstance(doc, dict) else None
    known_ids = {t["id"] for t in storage.list_cause_title_templates()}
    role = body.get("case_role", existing.get("case_role", CASE_ROLES[0]))
    return {
        "case_role": role if role in CASE_ROLES else CASE_ROLES[0],
        "party_in_person": bool(body.get("party_in_person", existing.get("party_in_person", False))),
        "court_location": _sanitize_text(body.get("court_location", existing.get("court_location", "")), CASE_MAX_COURT_CHARS),
        "cause_title_template_id": template_id if template_id in known_ids else None,
        "cause_title_one_line_parties": bool(body.get("cause_title_one_line_parties", existing.get("cause_title_one_line_parties", False))),
        "cause_title_doc": json.dumps(doc, separators=(",", ":")) if doc is not None else None,
        "cause_title_font": font if font in CAUSE_TITLE_FONTS else "",
        "cause_title_font_size": size if isinstance(size, int) and not isinstance(size, bool)
                                 and CAUSE_TITLE_MIN_FONT_SIZE <= size <= CAUSE_TITLE_MAX_FONT_SIZE else 0,
    }


# One change to an allegation at a time: it is read, merged and written whole.
allegations_lock = threading.RLock()


def keep_unseen(body, existing):
    """`body`, a save of an allegation, with the evidence and "to prove" items the tab has never had: those added
    elsewhere (by another tab, person or the AI) since it loaded. What it had and left out, it deleted."""
    known = body.get("known_ids")
    if not isinstance(known, list):
        return body
    known = {k for k in known if isinstance(k, str)}
    out = dict(body)
    for key in ("inculpatory", "exculpatory", "to_prove"):
        if isinstance(body.get(key), list):
            sent = {i.get("id") for i in body[key] if isinstance(i, dict)}
            out[key] = body[key] + [i for i in existing.get(key, []) if i["id"] not in sent and i["id"] not in known]
    return out


def linkable_ids(kind, already_linked=()):
    """Ids a save may link to: anything of that kind the user can view, plus
    whatever the record already linked (possibly added by a collaborator
    with wider access) -- so a user can never newly link something they
    can't see, and saving never silently drops someone else's links."""
    return storage.accessible_ids(g.user.id, kind) | set(already_linked)


def sanitize_evidence_list(raw, allowed_report_ids):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:EVIDENCE_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        # An evidence item may link to at most one report (the editable
        # reports managed in reports.html) -- drop the link rather than
        # storing a dangling reference if that report no longer exists.
        report_id = item.get("report_id")
        has_report = (isinstance(report_id, str) and report_id in allowed_report_ids
                      and DOC_ID_RE.match(report_id) and storage.report_exists(report_id))
        out.append({
            "id": _sanitize_item_id(item.get("id")),
            "text": _sanitize_text(item.get("text"), ALLEGATION_MAX_TEXT_CHARS),
            "report_id": report_id if has_report else "",
        })
    return out


def sanitize_to_prove_list(raw, valid_evidence_ids):
    """Each "to prove" item can link to zero or more evidence items from the
    same allegation; `valid_evidence_ids` is the id set of that allegation's
    freshly-sanitized inculpatory+exculpatory lists, so a link to evidence
    that was deleted (in this save or an earlier one) is dropped rather than
    left dangling."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:EVIDENCE_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        evidence_ids = item.get("evidence_ids")
        linked = []
        if isinstance(evidence_ids, list):
            for eid in evidence_ids[:EVIDENCE_MAX_ITEMS]:
                if isinstance(eid, str) and eid in valid_evidence_ids and eid not in linked:
                    linked.append(eid)
        out.append({
            "id": _sanitize_item_id(item.get("id")),
            "title": _sanitize_text(item.get("title"), ALLEGATION_MAX_TITLE_CHARS),
            "summary": _sanitize_text(item.get("summary"), ALLEGATION_MAX_TEXT_CHARS),
            "evidence_ids": linked,
        })
    return out


def sanitize_case_ids(raw, allowed_case_ids):
    """Keep only ids that look valid, are in `allowed_case_ids` (see
    linkable_ids), and name a case that actually exists, so a link never
    points at something the cases workspace can't resolve."""
    if not isinstance(raw, list):
        return []
    out = []
    for cid in raw[:ALLEGATION_MAX_CASE_LINKS]:
        if (isinstance(cid, str) and cid in allowed_case_ids and DOC_ID_RE.match(cid)
                and cid not in out and storage.case_exists(cid)):
            out.append(cid)
    return out


def _source_doc_exists(doc_id, doc_type):
    if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
        return False
    actual_type = storage.get_document_type(doc_id)
    if actual_type is None:
        return False
    wanted_family = "docx" if doc_type in ("docx", "doc", "word") else "pdf"
    return normalize_type(actual_type) == wanted_family


def sanitize_hearing_doc_list(raw, allowed_doc_ids):
    """A hearing's submitted/received document list -- each entry links to an
    uploaded source document (storage/<owner>/documents/), not a report. Drop entries whose
    document no longer exists (or isn't in `allowed_doc_ids`, see
    linkable_ids) rather than storing a dangling reference."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:HEARING_DOC_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        doc_id = item.get("doc_id")
        doc_type = "docx" if item.get("doc_type") in ("docx", "doc", "word") else "pdf"
        if doc_id not in allowed_doc_ids or not _source_doc_exists(doc_id, doc_type):
            continue
        out.append({
            "id": _sanitize_item_id(item.get("id")),
            "doc_id": doc_id,
            "doc_type": doc_type,
        })
    return out


HEARING_MAX_ORDER_TEXT_CHARS = 20000


def sanitize_hearings(raw, allowed_doc_ids):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:HEARING_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        out.append({
            "id": _sanitize_item_id(item.get("id")),
            "date": _sanitize_text(item.get("date"), CASE_MAX_DATE_CHARS),
            "title": _sanitize_text(item.get("title"), ALLEGATION_MAX_TITLE_CHARS),
            "summary": _sanitize_text(item.get("summary"), ALLEGATION_MAX_TEXT_CHARS),
            # the case tracker's text; only the server's own sync sets it (a saved case keeps what is stored)
            "order_text": _sanitize_text(item.get("order_text"), HEARING_MAX_ORDER_TEXT_CHARS),
            "submitted_docs": sanitize_hearing_doc_list(item.get("submitted_docs"), allowed_doc_ids),
            "received_docs": sanitize_hearing_doc_list(item.get("received_docs"), allowed_doc_ids),
        })
    return out


# ---------------------------------------------------------------------------
# Baking annotations into a snippet render
# ---------------------------------------------------------------------------

def _clamp01(value):
    return max(0.0, min(1.0, float(value)))


def _hex_to_rgb01(hex_color):
    hex_color = hex_color.lstrip("#")
    return (
        int(hex_color[0:2], 16) / 255,
        int(hex_color[2:4], 16) / 255,
        int(hex_color[4:6], 16) / 255,
    )


def sanitize_annotations(raw, max_count=500, max_points=2000):
    """Validate/clamp client-submitted annotations before drawing them into a PDF page."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:max_count]:
        if not isinstance(item, dict):
            continue
        color = item.get("color")
        if not (isinstance(color, str) and HEX_COLOR_RE.match(color)):
            color = DEFAULT_ANNOTATION_COLOR

        if item.get("kind") in ("rect", "blackout"):
            kind = item["kind"]
            try:
                x, y, w, h = (_clamp01(item[k]) for k in ("x", "y", "w", "h"))
            except (KeyError, TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            out.append({"kind": kind, "color": color, "x": x, "y": y, "w": w, "h": h})

        elif item.get("kind") == "freehand":
            pts = item.get("points")
            if not isinstance(pts, list):
                continue
            clean_pts = []
            for pt in pts[:max_points]:
                if not (isinstance(pt, list) and len(pt) == 2):
                    continue
                try:
                    clean_pts.append((_clamp01(pt[0]), _clamp01(pt[1])))
                except (TypeError, ValueError):
                    continue
            if len(clean_pts) >= 2:
                out.append({"kind": "freehand", "color": color, "points": clean_pts})

        elif item.get("kind") == "text":
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                x, y, w, h = (_clamp01(item[k]) for k in ("x", "y", "w", "h"))
                size = float(item.get("size", TEXT_ANNOTATION_DEFAULT_SIZE))
            except (KeyError, TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            font = item.get("font")
            if font not in TEXT_ANNOTATION_FONTS:
                font = "Helvetica"
            size = min(72.0, max(4.0, size))
            clean = {"kind": "text", "color": color, "x": x, "y": y, "w": w, "h": h,
                     "text": text[:5000], "font": font, "size": size}
            # The direction the text runs, clockwise in degrees: set when it was typed with the view turned.
            if item.get("rot") in (90, 180, 270):
                clean["rot"] = int(item["rot"])
            out.append(clean)
    return out


# Who made an annotation, kept with it. Only the server writes these: a save can't claim another author.
ANNOTATION_META = ("aid", "by", "at", "editedBy", "editedAt", "askedBy", "note")


def _annotation_shape(annotation):
    """What an annotation draws, to tell whether a save changed it."""
    clean = sanitize_annotations([annotation])
    return json.dumps(clean[0] if clean else None, sort_keys=True)


def _annotation_id(annotation):
    return annotation.get("aid") or "old-" + hashlib.sha1(_annotation_shape(annotation).encode()).hexdigest()[:16]


# One change to a page's stored annotations at a time (the app is one process): each is read, merged and written.
annotations_lock = threading.RLock()


def merge_annotations(base, mine, theirs):
    """A save from a tab that may be out of date. `base` is what the tab last had from the server, `mine` what it has
    now, `theirs` what is stored. The tab's additions, changes and deletions are applied to what is stored; what was
    added or changed elsewhere meanwhile stays."""
    base = {_annotation_id(a): _annotation_shape(a) for a in base if isinstance(a, dict)}
    mine = [a for a in mine if isinstance(a, dict)]
    stored = {_annotation_id(a) for a in theirs}
    ours = {_annotation_id(a): a for a in mine}

    def changed(annotation):
        return base.get(_annotation_id(annotation)) != _annotation_shape(annotation)

    out = []
    for a in theirs:
        key = _annotation_id(a)
        if key in ours:
            out.append(ours[key] if changed(ours[key]) else a)
        elif changed(a):  # added or changed since the tab loaded it, so not something it deleted
            out.append(a)
    # Not stored: new here, or deleted elsewhere (which stands unless the tab has changed it).
    return out + [a for a in mine if _annotation_id(a) not in stored and changed(a)]


def stamp_annotations(old, new, me):
    """`new`, a save of a page whose stored annotations are `old`, with each one's authorship: kept for those already
    there (noting who changed one), and `me` for the rest."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    items = [a for a in new if isinstance(a, dict)]
    by_id = {}
    for a in old:
        by_id.setdefault(_annotation_id(a), []).append(a)
    matched = [by_id[a["aid"]].pop() if isinstance(a.get("aid"), str) and by_id.get(a["aid"]) else None for a in items]
    left = {}
    for rest in by_id.values():
        for a in rest:
            left.setdefault(_annotation_shape(a), []).append(a)
    out = []
    for annotation, was in zip(items, matched):
        shape = _annotation_shape(annotation)
        if was is None and left.get(shape):
            was = left[shape].pop()
        body = {k: v for k, v in annotation.items() if k not in ANNOTATION_META + ("author", "editor")}
        if was is None:
            meta = {"by": me, "at": now}
            aid = annotation.get("aid")  # the tab's own name for it, so that its next save knows it again
            if isinstance(aid, str) and re.fullmatch(r"[0-9a-f]{16,32}", aid) and aid not in by_id:
                meta["aid"] = aid
            meta.setdefault("aid", uuid.uuid4().hex[:16])
        else:
            meta = {k: was[k] for k in ANNOTATION_META if k in was}
            meta["aid"] = _annotation_id(was)
            if shape != _annotation_shape(was):
                meta.update(editedBy=me, editedAt=now)
        out.append({**body, **meta})
    return out


def annotations_with_authors(doc_id, annotations):
    """`annotations` with "author" (and "editor") in words. Other people are named to those who can edit the
    document; a viewer or a Share link sees only that someone else made it."""
    ids = {a.get(k) for a in annotations for k in ("by", "editedBy", "askedBy")}
    named = not g.user.is_guest and has_role("source", doc_id, "editor")
    names = storage.user_names([i for i in ids if isinstance(i, int)]) if named else {}

    def who(value):
        if value == "ai":
            return "AI"
        if value == "guest":
            return "someone using a Share link"
        if value is None:
            return "unknown"
        if not g.user.is_guest and value == g.user.id:
            return "you"
        return names.get(value, "a collaborator")

    out = []
    for a in annotations:
        shown = {**a, "aid": _annotation_id(a), "author": who(a.get("by"))}
        if a.get("editedBy") is not None:
            shown["editor"] = who(a["editedBy"])
        out.append(shown)
    return out


def redact_under_blackouts(page, annotations, page_rect):
    """Removes the text, image pixels and line art under each blackout from the
    in-memory page, so a downloaded PDF's covered PII can't be selected,
    copied or lifted out of the file. The black rectangle itself is drawn
    afterwards. The stored document is not changed."""
    blackouts = [a for a in annotations if a["kind"] == "blackout"]
    if not blackouts:
        return
    for a in blackouts:
        visible = fitz.Rect(
            page_rect.x0 + a["x"] * page_rect.width,
            page_rect.y0 + a["y"] * page_rect.height,
            page_rect.x0 + (a["x"] + a["w"]) * page_rect.width,
            page_rect.y0 + (a["y"] + a["h"]) * page_rect.height,
        )
        page.add_redact_annot(visible)  # the page's rotation is off (see draw_annotations_on_page)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                          text=fitz.PDF_REDACT_TEXT_REMOVE)


def _on_unrotated_page(annotations, rotation):
    """Annotations (fractions of the page as displayed) as fractions of the page before its `rotation`."""
    def turned(x, y):
        return {90: (y, 1 - x), 180: (1 - x, 1 - y), 270: (1 - y, x)}[rotation]

    out = []
    for a in annotations:
        a = dict(a)
        if a["kind"] == "freehand":
            a["points"] = [list(turned(x, y)) for x, y in a["points"]]
        else:
            (ax, ay), (bx, by) = turned(a["x"], a["y"]), turned(a["x"] + a["w"], a["y"] + a["h"])
            a["x"], a["y"], a["w"], a["h"] = min(ax, bx), min(ay, by), abs(bx - ax), abs(by - ay)
            if a["kind"] == "text":
                a["rot"] = (a.get("rot", 0) - rotation) % 360
        out.append(a)
    return out


def draw_annotations_on_page(page, annotations, page_rect, line_width=None):
    """Burn sanitized annotations into a fitz page's content stream (in memory only,
    never saved back to disk) so a subsequent get_pixmap() render includes them
    as sharp vector shapes at whatever DPI is requested."""
    if not annotations:
        return
    line_width = line_width or max(1.2, page_rect.width * 0.0025)
    if page.rotation:
        # Drawn, and redacted, with the rotation taken off for the moment. (PyMuPDF's remove_rotation and
        # derotation_matrix both go wrong on a cropped page, leaving text under a blackout.)
        rotation = page.rotation
        page.set_rotation(0)
        try:
            draw_annotations_on_page(page, _on_unrotated_page(annotations, rotation), page.rect, line_width)
        finally:
            page.set_rotation(rotation)
        return
    # For everyone: a file with a black box over text still there is a file that gives the text away.
    redact_under_blackouts(page, annotations, page_rect)
    shape = page.new_shape()
    for a in annotations:
        color = _hex_to_rgb01(a["color"])
        if a["kind"] == "rect":
            r = fitz.Rect(
                page_rect.x0 + a["x"] * page_rect.width,
                page_rect.y0 + a["y"] * page_rect.height,
                page_rect.x0 + (a["x"] + a["w"]) * page_rect.width,
                page_rect.y0 + (a["y"] + a["h"]) * page_rect.height,
            )
            shape.draw_rect(r)
            shape.finish(color=color, width=line_width)
        elif a["kind"] == "blackout":
            r = fitz.Rect(
                page_rect.x0 + a["x"] * page_rect.width,
                page_rect.y0 + a["y"] * page_rect.height,
                page_rect.x0 + (a["x"] + a["w"]) * page_rect.width,
                page_rect.y0 + (a["y"] + a["h"]) * page_rect.height,
            )
            shape.draw_rect(r)
            shape.finish(color=color, fill=color, width=0)
        elif a["kind"] == "freehand":
            pts = [
                fitz.Point(page_rect.x0 + px * page_rect.width, page_rect.y0 + py * page_rect.height)
                for px, py in a["points"]
            ]
            shape.draw_polyline(pts)
            shape.finish(color=color, width=line_width, closePath=False)
        elif a["kind"] == "text":
            r = fitz.Rect(
                page_rect.x0 + a["x"] * page_rect.width,
                page_rect.y0 + a["y"] * page_rect.height,
                page_rect.x0 + (a["x"] + a["w"]) * page_rect.width,
                page_rect.y0 + (a["y"] + a["h"]) * page_rect.height,
            )
            shape.draw_rect(r)
            shape.finish(color=color, width=line_width * 0.5)
            inner = fitz.Rect(r.x0 + TEXT_ANNOTATION_PAD, r.y0 + TEXT_ANNOTATION_PAD,
                              r.x1 - TEXT_ANNOTATION_PAD, r.y1 - TEXT_ANNOTATION_PAD)
            # A negative return means the text overflowed; grow the box "downwards" as
            # the text sees it (the client normally already sized it to fit).
            rot = a.get("rot", 0)
            for _ in range(20):
                rc = shape.insert_textbox(
                    inner, a["text"], fontname=TEXT_ANNOTATION_FONTS[a["font"]], fontsize=a["size"],
                    color=color, lineheight=TEXT_ANNOTATION_LINE_HEIGHT,
                    rotate=(360 - rot) % 360)  # PyMuPDF counts anticlockwise
                if rc >= 0:
                    break
                grow = a["size"] * TEXT_ANNOTATION_LINE_HEIGHT
                if rot == 90:
                    inner.x0 -= grow
                elif rot == 180:
                    inner.y0 -= grow
                elif rot == 270:
                    inner.x1 += grow
                else:
                    inner.y1 += grow
    shape.commit()


# ---------------------------------------------------------------------------
# Report editor: the document is Tiptap/ProseMirror JSON (see
# static/src/editor.js), not HTML -- the browser is the one thing that ever
# turns it into markup (for display) or draws it (this module renders PDF/
# DOCX straight from the JSON, see "Multilevel numbering" below). Sanitizing
# means walking that JSON against a fixed whitelist of node/mark types and
# attribute shapes matching the editor's actual schema, dropping anything
# else -- structurally safer than the old HTML-tag sanitizer (no HTML-parser
# edge cases, no way for a stray tag soup to confuse it) and it doubles as
# schema validation before either exporter ever touches the tree.
# ---------------------------------------------------------------------------

REPORT_SAFE_URL_RE = re.compile(
    r"^(https?://|mailto:|/media/|data:image/(png|jpeg|jpg|gif|webp);base64,)", re.IGNORECASE
)
REPORT_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
REPORT_FONT_FAMILY_RE = re.compile(r"^[A-Za-z0-9 ,'\-]{1,60}$")
REPORT_FONT_SIZE_RE = re.compile(r"^\d{1,3}pt$")
REPORT_TEXT_ALIGN_VALUES = {"left", "center", "right", "justify"}
REPORT_LEVEL_TYPE_VALUES = {"decimal", "alpha", "upalpha", "roman", "uproman"}
REPORT_LEVEL_WRAP_VALUES = {"none", "period", "paren", "trail"}
REPORT_MAX_DOC_JSON_CHARS = 1_000_000


def _safe_url(value):
    return value if isinstance(value, str) and REPORT_SAFE_URL_RE.match(value.strip()) else None


def _sanitize_num_levels(raw):
    if not isinstance(raw, list):
        return None
    out = []
    for entry in raw[:LIST_MAX_LEVELS]:
        if not isinstance(entry, dict):
            entry = {}
        t = entry.get("type") if entry.get("type") in REPORT_LEVEL_TYPE_VALUES else "decimal"
        w = entry.get("wrap") if entry.get("wrap") in REPORT_LEVEL_WRAP_VALUES else "period"
        out.append({"type": t, "wrap": w})
    return out or None


def _sanitize_marks(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        t = m.get("type")
        attrs = m.get("attrs") if isinstance(m.get("attrs"), dict) else {}
        if t in ("bold", "italic", "strike", "underline", "code"):
            out.append({"type": t})
        elif t == "textStyle":
            clean = {}
            color = attrs.get("color")
            if isinstance(color, str) and REPORT_HEX_COLOR_RE.match(color):
                clean["color"] = color
            font = attrs.get("fontFamily")
            if isinstance(font, str) and REPORT_FONT_FAMILY_RE.match(font):
                clean["fontFamily"] = font
            size = attrs.get("fontSize")
            if isinstance(size, str) and REPORT_FONT_SIZE_RE.match(size):
                clean["fontSize"] = size
            if clean:
                out.append({"type": "textStyle", "attrs": clean})
        elif t == "highlight":
            color = attrs.get("color")
            if isinstance(color, str) and REPORT_HEX_COLOR_RE.match(color):
                out.append({"type": "highlight", "attrs": {"color": color}})
        elif t == "link":
            href = _safe_url(attrs.get("href"))
            if href:
                out.append({"type": "link", "attrs": {"href": href}})
    return out


REPORT_BLOCK_TYPES = {
    "paragraph", "heading", "bulletList", "orderedList", "listItem",
    "blockquote", "horizontalRule", "codeBlock", "image", "hardBreak", "snippetRef",
    "table", "tableRow", "tableCell", "tableHeader",
}
REPORT_TABLE_PARENT = {"tableRow": "table", "tableCell": "tableRow", "tableHeader": "tableRow"}
REPORT_TABLE_MAX_PX = 3000


def _sanitize_table_attrs(t, attrs):
    """Attributes of a tableRow (a minimum pixel `height`) or a cell (`colspan`, `rowspan`, per-column `colwidth`)."""
    clean = {}

    def px(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= REPORT_TABLE_MAX_PX

    if t == "tableRow":
        if px(attrs.get("height")):
            clean["height"] = round(attrs["height"])
    elif t in ("tableCell", "tableHeader"):
        for key in ("colspan", "rowspan"):
            v = attrs.get(key)
            if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 50:
                clean[key] = v
        widths = attrs.get("colwidth")
        if isinstance(widths, list) and 0 < len(widths) <= 50 and all(px(w) for w in widths):
            clean["colwidth"] = [round(w) for w in widths]
    return clean


def sanitize_report_doc(raw, max_chars=REPORT_MAX_DOC_JSON_CHARS):
    """Whitelist-validate a client-submitted ProseMirror document (see
    static/src/editor.js) against the editor's actual schema before it's
    stored or ever fed to an exporter -- unrecognized node/mark types or
    attribute values are dropped, not merely escaped."""
    if not isinstance(raw, dict) or raw.get("type") != "doc":
        return {"type": "doc", "content": []}
    try:
        if len(json.dumps(raw)) > max_chars:
            return {"type": "doc", "content": []}
    except (TypeError, ValueError):
        return {"type": "doc", "content": []}

    def sanitize_node(node, parent=None, nested=False):
        """`parent` is the sanitized parent's type, `nested` whether the node is inside a list item or table cell
        (where a table isn't allowed)."""
        if not isinstance(node, dict):
            return None
        t = node.get("type")
        if t == "text":
            text = node.get("text")
            if not isinstance(text, str) or not text:
                return None
            return {"type": "text", "text": text, "marks": _sanitize_marks(node.get("marks"))}
        if t not in REPORT_BLOCK_TYPES:
            return None
        if t == "table" and nested:
            return None
        if t in REPORT_TABLE_PARENT and parent != REPORT_TABLE_PARENT[t]:
            return None
        if parent in ("table", "tableRow") and t not in REPORT_TABLE_PARENT:
            return None

        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        out = {"type": t}
        clean_attrs = _sanitize_table_attrs(t, attrs)
        if t == "heading":
            level = attrs.get("level")
            clean_attrs["level"] = level if level in (1, 2, 3, 4) else 1
        if t in ("heading", "paragraph"):
            align = attrs.get("textAlign")
            if align in REPORT_TEXT_ALIGN_VALUES:
                clean_attrs["textAlign"] = align
            indent = attrs.get("indent")
            if isinstance(indent, int) and 0 <= indent <= 10:
                clean_attrs["indent"] = indent
            if t == "paragraph" and attrs.get("tight") is True:
                clean_attrs["tight"] = True
        if t == "orderedList":
            start = attrs.get("start")
            if isinstance(start, int) and start > 0:
                clean_attrs["start"] = start
            levels = _sanitize_num_levels(attrs.get("numLevels"))
            if levels:
                clean_attrs["numLevels"] = levels
                clean_attrs["numCascade"] = bool(attrs.get("numCascade"))
        if t == "snippetRef":
            src = _safe_url(attrs.get("src"))
            if not src:
                return None
            ref_attrs = {"src": src}
            if isinstance(attrs.get("alt"), str):
                ref_attrs["alt"] = attrs["alt"][:500]
            for key in ("width", "height"):
                if isinstance(attrs.get(key), (int, float)):
                    ref_attrs[key] = attrs[key]
            if attrs.get("align") in ("left", "center", "right"):
                ref_attrs["align"] = attrs["align"]
            return {"type": t, "attrs": ref_attrs}
        if t == "image":
            src = _safe_url(attrs.get("src"))
            if not src:
                return None
            clean_attrs["src"] = src
            if isinstance(attrs.get("alt"), str):
                clean_attrs["alt"] = attrs["alt"][:500]
            if isinstance(attrs.get("width"), (int, float)):
                clean_attrs["width"] = attrs["width"]
            if isinstance(attrs.get("height"), (int, float)):
                clean_attrs["height"] = attrs["height"]
            if attrs.get("align") in ("left", "center", "right"):
                clean_attrs["align"] = attrs["align"]
            if attrs.get("refStyle") in ("both", "reference"):
                clean_attrs["refStyle"] = attrs["refStyle"]
            for key in ("joinBefore", "joinAfter"):
                if attrs.get(key) is True:
                    clean_attrs[key] = True
        if clean_attrs:
            out["attrs"] = clean_attrs

        if t not in ("image", "hardBreak"):
            content = []
            child_nested = nested or t in ("listItem", "tableCell", "tableHeader")
            for child in node.get("content") or []:
                cleaned = sanitize_node(child, t, child_nested)
                if cleaned is not None:
                    content.append(cleaned)
            if t in ("table", "tableRow") and not content:
                return None
            if t in ("tableCell", "tableHeader") and not content:
                content = [{"type": "paragraph", "content": []}]
            out["content"] = content
        return out

    content = []
    for child in raw.get("content") or []:
        cleaned = sanitize_node(child)
        if cleaned is not None:
            content.append(cleaned)
    return {"type": "doc", "content": content}


def annexure_ref_texts(report_id):
    return annexure_ref_data(report_id)[0]


def annexure_ref_texts_meta(report_id):
    data = annexure_ref_data(report_id)
    return data[0], False, data[3]


def annexure_ref_data(report_id):
    """(texts, positions, total, meta): texts is {document id: {source page (int): "Annexure P-1, page 3"}} for every
    page the report's annexure includes, as the annexure numbers them now (page numbers are left off when the
    annexure is unnumbered); positions maps (document id, source page) to that page's 0-based index among the
    annexure's document pages (not counting the List of Documents); total is how many such pages there are; meta is
    {document id: {"label", "order", "pages": {source page: {"pos", "number"}}}}, what grouped references are built from."""
    payload = _annexure_payload(report_id, storage.get_annexure(report_id))
    dn, pn = payload["docNumbers"], payload["pageNumbers"]
    refs, positions, shown, numbered, meta = {}, {}, 0, 0, {}
    counts = _page_counts(payload["documents"])
    for d in payload["documents"]:
        pages = list(annexure_selected_pages(d, counts[d["id"]]))
        if not pages:
            continue
        number_docs = dn["enabled"]
        label = doc_number_label(dn, numbered) if dn["enabled"] else (d["description"] or d["title"]).strip()
        numbered += 1
        texts = refs[d["id"]] = {}
        info = meta[d["id"]] = {"label": label, "order": numbered - 1, "numbered": number_docs, "type": d["type"], "pages": {}}
        for i, p in enumerate(pages):
            number = annexure_page_range(shown + i, shown + i, pn) if pn["position"] != "none" else "-"
            if number == "-" and pn["position"] != "none" and pn.get("alternate") and (shown + i) % 2 == 1 and i > 0:
                # Only the front of each sheet is numbered: this page is the back of the previous one.
                front = annexure_page_range(shown + i - 1, shown + i - 1, pn)
                if front != "-":
                    number = f"{front} verso"
            info["pages"].setdefault(p, {"pos": shown + i, "number": number})
            texts.setdefault(p, label if number == "-" else f"{label}, page {number}")
            positions.setdefault((d["id"], p), shown + i)
        shown += len(pages) + annexure_doc_padding(len(pages), pn)
    return refs, positions, shown, meta


def document_ref_data(doc_json):
    """(texts, meta) as from annexure_ref_data, for a report downloaded without its annexure: each reference names the
    document and the page's number in it ("Discharge summary, page 3"), for every page the report shows that the user
    may view."""
    titles = {d["id"]: (d["title"] or d["description"]).strip() or d["id"] for d in list_source_docs()}
    texts, meta = {}, {}

    def walk(node):
        if not isinstance(node, dict):
            return
        if node.get("type") in ("image", "snippetRef"):
            source = snippet_source((node.get("attrs") or {}).get("src"))
            if source and source[0] in titles:
                doc_id, page = source
                info = meta.setdefault(doc_id, {"label": titles[doc_id], "order": len(meta), "pages": {}})
                info["pages"][page] = {"pos": page, "number": str(page)}  # following pages make a range
                texts.setdefault(doc_id, {})[page] = f"{titles[doc_id]}, page {page}"
        for child in node.get("content") or []:
            walk(child)

    walk(doc_json)
    return texts, meta


ANNEX_REF_MISSING = "[not in annexure]"
SNIPPET_SRC_RE = re.compile(r"/media/snippets/([^/]+)/p(\d+)_[^/]*$")


PAGE_IMAGE_RE = re.compile(r"^p(\d+)_page\.png$")
PAGE_IMAGE_DPI = 200


def render_page_image(doc_id, filename):
    """PNG bytes of a whole source page, drawn with its current annotations, for a `/media/snippets/<doc>/p<N>_page.png`
    URL (how reports embed an annexed page without it being a stored snippet); None if `filename` isn't one or the
    page doesn't exist."""
    m = PAGE_IMAGE_RE.match(filename)
    if not m:
        return None
    page = int(m.group(1))
    f = storage.open_document_pdf(doc_id)
    try:
        return _render_region_png(f, page, PAGE_IMAGE_DPI / 72, sanitize_annotations(storage.get_page_annotations(doc_id, page)),
                                  load_bytes=lambda: storage.get_document_pdf_bytes(doc_id))
    finally:
        f.close()


def may_view_page_images(doc_id):
    return has_role("source", doc_id, "viewer") or storage.document_annexed_in_viewable_report(g.user.id, doc_id)


def read_media_snippet(doc_id, filename):
    """A stored snippet's bytes, or the rendered page for a page-image filename (only for someone who may see the
    document's pages: its viewer, or a viewer of a report that annexes it)."""
    if PAGE_IMAGE_RE.match(filename):
        if not may_view_page_images(doc_id):
            return None
        return render_page_image(doc_id, filename)
    return storage.read_snippet_bytes(doc_id, filename)


def snippet_source(src):
    """(document id, source page) of a snippet image's `src`, or None if it isn't one."""
    m = SNIPPET_SRC_RE.search(urlsplit(src or "").path)
    return (m.group(1), int(m.group(2))) if m else None


def _join_and(items):
    """["a", "b", "c"] -> "a, b and c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def group_ref_pieces(entries, meta):
    """The text of consecutive snippet references merged into one, as [(text, (document id, page) | None)] pieces
    (a key marks a clickable piece). `entries` are (document id, page) pairs that are all in `meta`. They are grouped
    by document (in annexure order), each document's pages sorted, runs of consecutive annexure pages shown as a
    range ("pages 3-5") that links to its first page; documents are joined with commas and a final "and"."""
    by_doc = {}
    for doc_id, page in entries:
        by_doc.setdefault(doc_id, {})[page] = meta[doc_id]["pages"][page]
    items = []
    for doc_id in sorted(by_doc, key=lambda d: meta[d]["order"]):
        label, pages = meta[doc_id]["label"], sorted(by_doc[doc_id].items(), key=lambda kv: kv[1]["pos"])
        ranges = []  # [first page, first number, last number, last pos]
        for page, info in pages:
            if info["number"] == "-":
                continue
            if info["number"].endswith(" verso"):  # "6 verso" stands alone, never inside a range like "5-6 verso"
                ranges.append([page, info["number"], info["number"], None])
                continue
            if ranges and ranges[-1][3] is not None and info["pos"] == ranges[-1][3] + 1:
                ranges[-1][2], ranges[-1][3] = info["number"], info["pos"]
            else:
                ranges.append([page, info["number"], info["number"], info["pos"]])
        if not ranges:
            items.append([(label, (doc_id, pages[0][0]))])
            continue
        parts = [(f"{label}, page{'s' if len(ranges) > 1 or ranges[0][1] != ranges[0][2] else ''} ", None)]
        for i, (page, first, last, _) in enumerate(ranges):
            if i:
                parts.append((" and " if i == len(ranges) - 1 else ", ", None))
            parts.append((first if first == last else f"{first}-{last}", (doc_id, page)))
        items.append(parts)
    pieces = []
    for i, parts in enumerate(items):
        if i:
            pieces.append((" and " if i == len(items) - 1 else ", ", None))
        pieces += parts
    return pieces


REF_TEXTBLOCKS = ("paragraph", "heading")


def _is_blank_inline(n):
    return n.get("type") == "hardBreak" or (n.get("type") == "text" and not (n.get("text") or "").strip())


def group_adjacent_refs(children, meta, links):
    """`children` (the content of one container) with each run of two or more snippetRef nodes that have only
    whitespace, line breaks or blank paragraphs between them replaced by one merged reference (see group_ref_pieces)
    where the run starts."""
    blocks = [list(c.get("content") or []) if c.get("type") in REF_TEXTBLOCKS else None for c in children]
    runs, cur, pending, seen = [], None, [], []

    def end():
        nonlocal cur
        if cur and len(cur["refs"]) > 1:
            runs.append(cur)
        cur = None

    for bi, inline in enumerate(blocks):
        if inline is None:
            end()
            continue
        if cur:
            seen.append(bi)
        for ii, n in enumerate(inline):
            source = snippet_source((n.get("attrs") or {}).get("src")) if n.get("type") == "snippetRef" else None
            if source and source[1] in meta.get(source[0], {}).get("pages", {}):
                if cur is None:
                    cur, pending, seen = {"refs": [(bi, ii, source)], "span": [], "blocks": [bi]}, [], [bi]
                else:
                    cur["span"] += pending
                    pending = []
                    cur["refs"].append((bi, ii, source))
                    cur["blocks"] = list(seen)
            elif _is_blank_inline(n):
                pending.append((bi, ii))
            else:
                end()
    end()
    if not runs:
        return children

    drop, merged, empty_check = set(), {}, set()
    for run in runs:
        (bi, ii, _), rest = run["refs"][0], run["refs"][1:]
        drop.update(run["span"])
        drop.update((b, i) for b, i, _ in rest)
        empty_check.update(run["blocks"][1:])
        pieces = group_ref_pieces([s for _, _, s in run["refs"]], meta)
        merged[(bi, ii)] = [
            {"type": "text", "text": text, **({"annexLink": f"{key[0]}:{key[1]}"} if links and key else {})}
            for text, key in pieces
        ]
    out = []
    for bi, child in enumerate(children):
        inline = blocks[bi]
        if inline is None:
            out.append(child)
            continue
        new = []
        for ii, n in enumerate(inline):
            if (bi, ii) in merged:
                new += merged[(bi, ii)]
            elif (bi, ii) not in drop:
                new.append(n)
        if not new and bi in empty_check:
            continue
        out.append({**child, "content": new} if new or "content" in child else child)
    return out


def is_page_image_src(src):
    """Whether `src` is a whole annexed page (see render_page_image) rather than a snippet crop."""
    return bool(PAGE_IMAGE_RE.match(urlsplit(src or "").path.rsplit("/", 1)[-1]))


PAGE_ROW_MAX = 3
PAGE_ROW_GAP_PX = 8


def split_page_rows(node, content_px):
    """`node` with each pageRow (a run of annexed page images, as made by resolve_snippet_refs) cut into rows of as
    many as fit `content_px` wide, at most PAGE_ROW_MAX -- the editor flows them the same way."""
    if not isinstance(node, dict) or "content" not in node:
        return node
    out = []
    for child in node["content"]:
        if child.get("type") != "pageRow":
            out.append(split_page_rows(child, content_px))
            continue
        cells = child["content"]
        widest = max(_page_cell_width(c) for c in cells)
        cols = max(1, min(PAGE_ROW_MAX, int((content_px + PAGE_ROW_GAP_PX) // (widest + PAGE_ROW_GAP_PX))))
        out += [{"type": "pageRow", "content": cells[i:i + cols]} for i in range(0, len(cells), cols)]
    return {**node, "content": out}


def _page_cell_width(cell):
    image = next((n for n in cell.get("content") or [] if n.get("type") == "image"), None)
    return ((image or {}).get("attrs") or {}).get("width") or 300


def resolve_snippet_refs(node, refs, links=False, meta=None):
    """`node` with each snippet image that has a refStyle replaced by what that style shows: the image and a
    paragraph of its annexure reference ("both"), or just the paragraph ("reference"), aligned like the image.
    `refs` is as from annexure_ref_texts. With `links`, the images and reference paragraphs that point at an annexed
    page carry an "annexLink" attr ("<document id>:<page>") for the PDF to turn into a link to that page. Runs of two
    or more annexed page images (with their references) become one pageRow of pageCells, see split_page_rows."""
    if not isinstance(node, dict) or "content" not in node:
        return node
    content, cells = [], []

    def flush():
        if len(cells) > 1:
            content.append({"type": "pageRow", "content": list(cells)})
        else:
            for cell in cells:
                content.extend(cell["content"])
        cells.clear()

    for child in group_adjacent_refs(node["content"], meta, links) if meta else node["content"]:
        attrs = child.get("attrs") or {} if isinstance(child, dict) else {}
        if child.get("type") == "snippetRef":
            # Inline reference-only snippet: becomes a run of text inside its paragraph.
            flush()
            source = snippet_source(attrs.get("src"))
            text = refs.get(source[0], {}).get(source[1]) if source else None
            link = {"annexLink": f"{source[0]}:{source[1]}"} if links and text else {}
            content.append({"type": "text", "text": text or ANNEX_REF_MISSING, **link})
            continue
        source = snippet_source(attrs.get("src")) if child.get("type") == "image" else None
        if source is None:
            flush()
            content.append(resolve_snippet_refs(child, refs, links, meta))
            continue
        text = refs.get(source[0], {}).get(source[1])
        link = {"annexLink": f"{source[0]}:{source[1]}"} if links and text else {}
        pieces = []
        if attrs.get("refStyle") not in ("both", "reference"):
            pieces.append({**child, "attrs": {**attrs, **link}})
        else:
            if attrs["refStyle"] == "both":
                pieces.append({**child, "attrs": {**attrs, **link}})
            pieces.append({"type": "paragraph", "attrs": {"textAlign": attrs.get("align", "left")},
                           "content": [{"type": "text", "text": text or ANNEX_REF_MISSING, **link}]})
        if is_page_image_src(attrs.get("src")) and attrs.get("refStyle") != "reference":
            cells.append({"type": "pageCell", "content": pieces})
        else:
            flush()
            content.extend(pieces)
    flush()
    return {**node, "content": content}


def inline_doc_images(node, images=None):
    """Replaces image nodes' `/media/snippets/...` (or `/media/report-images/...`)
    src with a base64 data URI read directly from storage, so the exported PDF/DOCX is self-contained --
    Story (PDF) has no network access, and python-docx needs raw bytes
    either way. With `images` (an export_stream.PdfImages or DocxImages) the data URI is a small stand-in, and the
    picture itself is loaded again when the file is written. Returns a new tree; `node` itself is left untouched."""
    if not isinstance(node, dict):
        return node
    if node.get("type") == "image":
        attrs = dict(node.get("attrs") or {})
        found = _image_loader(attrs.get("src", ""))
        if found is not None:
            content_type, load = found
            data = load()
            if data is not None:
                stand_in = None
                if isinstance(images, export_stream.PdfImages):
                    stand_in = images.stand_in(load, data)
                    if stand_in is not None:
                        content_type = "image/jpeg"
                elif images is not None:
                    stand_in = _docx_stand_in(images, load, data, attrs)
                b64 = base64.b64encode(data if stand_in is None else stand_in).decode("ascii")
                attrs["src"] = f"data:{content_type};base64,{b64}"
        return {**node, "attrs": attrs}
    if "content" in node:
        return {**node, "content": [inline_doc_images(c, images) for c in node["content"]]}
    return node


def _as_this_user(load):
    """`load`, made able to run after the request is over (while an export is being streamed), still knowing who asked:
    drawing annotations may depend on that."""
    app_object, user = current_app._get_current_object(), g.user

    def run(*args, **kwargs):
        with app_object.app_context():
            g.user = user
            return load(*args, **kwargs)
    return run


def _image_loader(src):
    """(content type, load) for a report image's `src`, if it is one of ours and this user may see it: load()
    returns the picture's bytes (None if there is no such picture), in the request or after it."""
    parsed = urlsplit(src)
    parts = [p for p in parsed.path.split("/") if p]
    if parsed.path.startswith("/media/snippets/") and len(parts) >= 2:
        filename, doc_id = parts[-1], parts[-2]
        if not (DOC_ID_RE.match(doc_id) and "/" not in filename and "\\" not in filename
                and storage.can_view_snippet_images(g.user.id, doc_id)):
            return None
        if PAGE_IMAGE_RE.match(filename):
            if not may_view_page_images(doc_id):
                return None
            return "image/png", _as_this_user(lambda: render_page_image(doc_id, filename))
        return "image/png", lambda: storage.read_snippet_bytes(doc_id, filename)
    if parsed.path.startswith("/media/report-images/") and len(parts) >= 3:
        report_id, image_id = parts[-2], parts[-1]
        image = storage.get_report_image(image_id) if DOC_ID_RE.match(image_id) else None
        if image is not None and image["report_id"] == report_id and has_role("report", report_id, "viewer"):
            return image["content_type"], lambda: storage.get_report_image(image_id)["data"]
    return None


def _docx_stand_in(images, load, data, attrs):
    """A Word stand-in for the picture `data`, noting in `attrs` the picture's own size (python-docx would otherwise
    take it from the stand-in); None for a picture that has to go in as it is."""
    try:
        picture = DocxImage.from_blob(data)
        kind = {"image/png": "PNG", "image/jpeg": "JPEG"}[picture.content_type]
        attrs["nativeSize"] = (int(picture.width), int(picture.height))
    except Exception:  # not a picture python-docx knows: leave it to _docx_add_image, as before
        return None
    return images.stand_in(hashlib.sha256(data).digest(), load, kind)  # identical pictures are stored once


PDF_BODY_INSET_PT = 11  # how far fitz.Story insets the body from each side of the page area it is given
REPORT_PDF_CSS = """
  body { font-family: Helvetica, Arial, sans-serif; font-size: 11pt; line-height: 1.5; color: #1c1c1c; }
  h1 { font-size: 20pt; margin-bottom: 4pt; }
  h2 { font-size: 15pt; }
  h3 { font-size: 13pt; }
  img { max-width: 100%; }
  p.img-p { margin: 12pt 0; }
  table.page-row { width: auto; margin: 12pt 0; }
  table.page-row td { border: none; padding: 0 6pt 0 0; vertical-align: top; }
  table.page-row p { margin: 0; }
  table { border-collapse: collapse; width: 100%; }
  td, th { border: 1px solid #ccc; padding: 4pt; text-align: left; vertical-align: top; }
  table.rt { border-spacing: 0; border-top: 0.75pt solid #8a8f9c; border-left: 0.75pt solid #8a8f9c; }
  table.rt td, table.rt th { border: 0; border-right: 0.75pt solid #8a8f9c; border-bottom: 0.75pt solid #8a8f9c; padding: 3pt 4.5pt; }
  table.rt th { background-color: #f1f3f6; }
  table.rt p { margin: 0 0 4pt; }
  div.tw { font-size: 1pt; line-height: 0; margin: 0; height: 0; }
  ol, ul { list-style: none; margin: 0; padding-left: 0; }
  li { margin: 2pt 0; }
  li ol, li ul { margin-left: 18pt; }
"""


INLINE_MARK_TAGS = {"bold": "strong", "italic": "em", "underline": "u", "strike": "s", "code": "code"}


def _mark_style_attrs(mark_type, attrs):
    if mark_type == "textStyle":
        decls = []
        if attrs.get("color"):
            decls.append(f"color: {attrs['color']}")
        if attrs.get("fontFamily"):
            decls.append(f"font-family: {attrs['fontFamily']}")
        if attrs.get("fontSize"):
            decls.append(f"font-size: {attrs['fontSize']}")
        return "; ".join(decls)
    if mark_type == "highlight":
        return f"background-color: {attrs.get('color', '#fff59d')}"
    return ""


def _json_inline_to_html(nodes, raw_tabs=False):
    """Renders a run of inline JSON nodes (text/hardBreak) to an HTML
    string, applying each text node's marks -- the JSON equivalent of the
    nested <strong>/<em>/... tags the old contenteditable editor produced,
    just read from a flat `marks` list instead of tag nesting."""
    out = []
    for node in nodes:
        t = node.get("type")
        if t == "text":
            html = html_escape(node.get("text", ""))
            if not raw_tabs:
                html = html.replace("\t", "&nbsp;" * 6)  # a tab is 40px wide; HTML collapses a raw tab
            href = f"#snipref:{node['annexLink']}" if node.get("annexLink") else None
            for mark in node.get("marks") or []:
                mt = mark.get("type")
                mattrs = mark.get("attrs") or {}
                if mt == "link":
                    href = mattrs.get("href")
                elif mt in INLINE_MARK_TAGS:
                    tag = INLINE_MARK_TAGS[mt]
                    html = f"<{tag}>{html}</{tag}>"
                elif mt in ("textStyle", "highlight"):
                    style = _mark_style_attrs(mt, mattrs)
                    if style:
                        html = f'<span style="{html_escape(style, quote=True)}">{html}</span>'
            if href:
                html = f'<a href="{html_escape(href, quote=True)}">{html}</a>'
            out.append(html)
        elif t == "hardBreak":
            out.append("<br>")
    return "".join(out)


def _json_block_style(attrs):
    decls = []
    if attrs.get("textAlign"):
        decls.append(f"text-align: {attrs['textAlign']}")
    if attrs.get("indent"):
        decls.append(f"margin-left: {18 * attrs['indent']}pt")
    if attrs.get("tight"):
        decls.append("margin-top: 0; margin-bottom: 0")
    return f' style="{html_escape("; ".join(decls), quote=True)}"' if decls else ""


def _json_blocks_to_html(nodes, num_state=None, depth=0, raw_tabs=False):
    """Walks the sanitized ProseMirror JSON tree, computing the same section
    numbers the live editor's ListMarkers decoration plugin renders (see
    _ListNumberingState above and static/src/listNumbering.js), and emits an
    HTML string with each numbered <li>'s marker as literal text -- mirrors
    _docx_render_blocks' recursion below, just building HTML instead of docx
    paragraphs. Neither exporter can rely on a live browser: DOCX is
    assembled directly via python-docx, and PDF's fitz.Story is a
    lightweight HTML/CSS engine of unverified ::before/counter support."""
    out = []
    for node in nodes:
        t = node.get("type")
        attrs = node.get("attrs") or {}
        content = node.get("content") or []
        if t == "heading":
            level = attrs.get("level", 1)
            out.append(f"<h{level}{_json_block_style(attrs)}>{_json_inline_to_html(content, raw_tabs)}</h{level}>")
        elif t == "paragraph":
            out.append(f"<p{_json_block_style(attrs)}>{_json_inline_to_html(content, raw_tabs)}</p>")
        elif t == "blockquote":
            out.append(f"<blockquote>{_json_blocks_to_html(content, depth=depth, raw_tabs=raw_tabs)}</blockquote>")
        elif t == "horizontalRule":
            out.append("<hr>")
        elif t == "codeBlock":
            out.append(f"<pre><code>{html_escape(_flatten_json_text(node))}</code></pre>")
        elif t == "image":
            # fitz.Story's CSS support doesn't include auto-margin block
            # centering (verified empirically -- margin-left/right:auto on
            # the <img> itself left it flush left), so alignment is done
            # the way any renderer is virtually guaranteed to support:
            # text-align on a wrapping paragraph around a plain (non-block)
            # <img>.
            decls = []
            if attrs.get("width"):
                decls.append(f"width:{attrs['width']}px")
                decls.append(f"height:{attrs.get('height', 'auto')}px")
            style = f' style="{html_escape("; ".join(decls), quote=True)}"' if decls else ""
            align = attrs.get("align", "left")
            img = f'<img src="{html_escape(attrs.get("src", ""), quote=True)}"{style}>'
            if attrs.get("annexLink"):
                img = f'<a href="#snipimg:{html_escape(attrs["annexLink"], quote=True)}">{img}</a>'
            out.append(f'<p class="img-p" style="text-align:{align}">{img}</p>')
        elif t == "table":
            out.append(_table_to_html(node, raw_tabs))
        elif t == "pageRow":
            cells = "".join(f"<td>{_json_blocks_to_html(c.get('content') or [], raw_tabs=raw_tabs)}</td>" for c in content)
            out.append(f'<table class="page-row"><tr>{cells}</tr></table>')
        elif t == "bulletList":
            out.append(f"<ul>{_json_blocks_to_html(content, depth=depth + 1, raw_tabs=raw_tabs)}</ul>")
        elif t == "orderedList":
            child_depth = depth + 1
            child_state = num_state or _ListNumberingState(attrs.get("numCascade"), attrs.get("numLevels"))
            child_state.enter_list(child_depth, attrs.get("start"))
            out.append(f"<ol>{_json_blocks_to_html(content, num_state=child_state, depth=child_depth, raw_tabs=raw_tabs)}</ol>")
        elif t == "listItem":
            marker = ""
            if num_state is not None:
                num_state.next_value(depth)
                marker = html_escape(num_state.marker_text(depth))
            first = content[0] if content else None
            rest = content[1:]
            first_html = _json_inline_to_html(first.get("content") or [], raw_tabs) if first and first.get("type") in ("paragraph", "heading") else ""
            out.append(f"<li>{marker}{first_html}{_json_blocks_to_html(rest, num_state=num_state, depth=depth, raw_tabs=raw_tabs)}</li>")
    return "".join(out)


def _table_grid_widths(table):
    """Pixel width of each grid column of a table node, from its first row's cells' `colwidth`s; None where a column
    has no width saved."""
    widths = []
    for cell in (table["content"][0].get("content") or []):
        a = cell.get("attrs") or {}
        span = a.get("colspan", 1)
        cw = a.get("colwidth") or []
        widths += [cw[i] if i < len(cw) else None for i in range(span)]
    return widths


def fit_tables(node, content_px):
    """`node` with every table's saved column widths scaled down, when they add up to more than `content_px`, so the
    table fits the page's text column."""
    if not isinstance(node, dict) or "content" not in node:
        return node
    if node.get("type") == "table":
        widths = _table_grid_widths(node)
        total = sum(w for w in widths if w)
        if widths and all(widths) and total > content_px:
            k = content_px / total
            rows = []
            for row in node["content"]:
                cells = []
                for cell in row.get("content") or []:
                    a = dict(cell.get("attrs") or {})
                    if a.get("colwidth"):
                        a["colwidth"] = [max(1, int(w * k)) for w in a["colwidth"]]
                    cells.append({**cell, "attrs": a})
                rows.append({**row, "content": cells})
            node = {**node, "content": rows}
    return {**node, "content": [fit_tables(c, content_px) for c in node["content"]]}


TABLE_CELL_FRAME_PT = 9.75  # a cell's horizontal padding (2 x 4.5pt) and right border, see REPORT_PDF_CSS
_NBSP_EM = 0.278  # width of a no-break space in Helvetica, in ems


def _table_width_spacer(width_pt):
    """fitz.Story sizes table columns from their content and ignores every width setting, so a column's saved width
    is imposed by a first-row cell holding an invisible line of no-break spaces that wide (1pt text, no height)."""
    n = max(1, round(width_pt / _NBSP_EM))
    return f'<div class="tw">{"&nbsp;" * n}</div>'


def _table_to_html(table, raw_tabs=False):
    """A table as HTML for the PDF. Rows are kept whole across pages (page-break-inside: avoid)."""
    widths = _table_grid_widths(table)
    fixed = widths and all(widths)
    rows = []
    for ri, row in enumerate(table.get("content") or []):
        height = (row.get("attrs") or {}).get("height")
        cells = []
        col = 0
        for cell in row.get("content") or []:
            a = cell.get("attrs") or {}
            span = a.get("colspan", 1)
            tag = "th" if cell.get("type") == "tableHeader" else "td"
            style = []
            if height:
                style.append(f"height:{height * 0.75:.1f}pt")
            span_attrs = (f' colspan="{span}"' if span > 1 else "") + (f' rowspan="{a["rowspan"]}"' if a.get("rowspan", 1) > 1 else "")
            style_attr = f' style="{";".join(style)}"' if style else ""
            spacer = _table_width_spacer(sum(widths[col:col + span]) * 0.75 - TABLE_CELL_FRAME_PT) if ri == 0 and fixed else ""
            cells.append(f"<{tag}{span_attrs}{style_attr}>{spacer}{_json_blocks_to_html(cell.get('content') or [], raw_tabs=raw_tabs)}</{tag}>")
            col += span
        rows.append(f'<tr style="page-break-inside:avoid{f";height:{height * 0.75:.1f}pt" if height else ""}">{"".join(cells)}</tr>')
    width = f"{sum(widths) * 0.75:.1f}pt" if fixed else "100%"
    return f'<table class="rt" style="width:{width}">{"".join(rows)}</table>'


def _flatten_json_text(node):
    if node.get("type") == "text":
        return node.get("text", "")
    return "".join(_flatten_json_text(c) for c in node.get("content") or [])


def page_number_label(i, pn):
    """The number shown on page index `i` (0-based) of the numbered pages, or None if that page carries none.
    With pn["alternate"] only every other page (the even indexes, the rectos of a double-sided print) is numbered,
    the first at or after the start page; the numbers run on without gaps."""
    skip = pn["skip"]
    if not pn.get("alternate"):
        return i - skip + pn["first"] if i >= skip else None
    lo = skip + skip % 2
    return (i - lo) // 2 + pn["first"] if i >= lo and i % 2 == 0 else None


def stamp_page_numbers(doc, pn, m, offset=0):
    """Draws page numbers onto the already-built PDF `doc`, from page index
    pn["skip"] on (numbered from 1; `doc`'s first page is page `offset` of the
    run being numbered), centred vertically in the header or
    footer margin band `m` (a sanitize_margins dict) and against its
    left/centre/right edge, in the chosen font, size and colour, optionally
    inside a circle or rectangle. The number gets a box just wide enough for
    it (and the outline); the text itself is laid out by insert_htmlbox in a
    slightly wider rect so a font-metrics mismatch can't wrap it."""
    if pn["position"] == "none":
        return
    vert, _, horiz = pn["position"].partition("-")
    band = m["header"] if vert == "top" else m["footer"]
    if band <= 0:
        return  # no room in the margin to draw into
    fs = pn["fontSize"]
    color = pn["color"]
    rgb = tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    css = f"font-family: {pn['font']}, Helvetica, Arial, sans-serif; font-size: {fs}pt; color: {color}; margin: 0; text-align: center;"
    box_h = fs * 1.6
    for i in range(max(pn["skip"] - offset, 0), doc.page_count):
        number = page_number_label(offset + i, pn)
        if number is None:
            continue
        page = doc[i]
        r = page.rect
        label = str(number)
        box_w = max(box_h, fitz.get_text_length(label, fontsize=fs) + fs * 0.6) if pn["shape"] != "none" else fitz.get_text_length(label, fontsize=fs)
        left, right = r.x0 + m["left"], r.x1 - m["right"]
        x0 = {"left": left, "center": (left + right - box_w) / 2, "right": right - box_w}[horiz]
        mid = r.y0 + band / 2 if vert == "top" else r.y1 - band / 2
        box = fitz.Rect(x0, mid - box_h / 2, x0 + box_w, mid + box_h / 2)
        if pn["shape"] == "circle":
            page.draw_oval(box, color=rgb, width=1)
        elif pn["shape"] == "rectangle":
            page.draw_rect(box, color=rgb, width=1)
        drop = PAGE_NUMBER_TEXT_DROP * fs
        page.insert_htmlbox(box + (-fs, drop, fs, drop), f'<p style="{css}">{label}</p>')


def _link_rects(pdf_bytes, found):
    """[(page index, "<document id>:<page>", rect)] for the snippet links the story reported in `found`
    ((page index, href, rect) per piece of linked content): one rect per reference text line and one per image,
    the image's taken from the PDF itself since the story's own rect for it is offset."""
    out = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for pno in sorted({f[0] for f in found}):
            here = [f for f in found if f[0] == pno]
            images = doc[pno].get_image_info()
            lines = {}
            for _, href, r in here:
                if href.startswith("#snipref:"):
                    key = (href, round(r.y0, 1))
                    lines[key] = lines[key] | r if key in lines else fitz.Rect(r)
            out += [(pno, k[0][len("#snipref:"):], r) for k, r in lines.items()]
            for _, href, r in here:
                if not href.startswith("#snipimg:") or r.width <= 0:
                    continue
                line = next((o for _, h, o in here if h == href and o.width == 0 and abs(o.x0 - r.x0) < 0.6), None)
                box = next((fitz.Rect(i["bbox"]) for i in images
                            if abs(i["bbox"][0] - r.x0) < 0.6 and abs(i["bbox"][2] - r.x1) < 0.6
                            and (line is None or line.y0 - 1 <= i["bbox"][3] <= line.y1 + 1)), None)
                if box is not None:
                    out.append((pno, href[len("#snipimg:"):], box))
    return out


def render_report_pdf(title, doc_json, margins=None, page_numbers=None, links=None):
    """The report as a PDF. A list passed as `links` is filled with (page index, "<document id>:<page>", rect)
    for each element carrying an "annexLink" attr."""
    m = sanitize_margins(margins)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (m["left"], m["header"], -m["right"], -m["footer"])
    doc_json = fit_tables(split_page_rows(doc_json, where.width * 96 / 72), (where.width - 2 * PDF_BODY_INSET_PT - 2) * 96 / 72)
    # Tabs are padded out to the editor's 30pt stops (fitz.Story has no tab-size); the body is 11pt Helvetica.
    numbered_body_html = _tabs_to_stops(_json_blocks_to_html(doc_json.get("content") or [], raw_tabs=True), "Helvetica", 11)

    full_html = f"<html><head><style>{REPORT_PDF_CSS}</style></head><body>{numbered_body_html}</body></html>"

    pn = sanitize_page_numbers(page_numbers)
    story = fitz.Story(html=full_html)
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    more, pno, found = 1, 0, []
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        if links is not None:
            def collect(p):
                if p.href:
                    found.append((pno, p.href, fitz.Rect(p.rect)))
            story.element_positions(collect, {"page": pno})
        story.draw(device)
        writer.end_page()
        pno += 1
    writer.close()
    if links is not None:
        links.extend(_link_rects(buf.getvalue(), found))
    # fitz.Story writes embedded images uncompressed (~11 MB for a 200 dpi page), so the file is always re-saved deflated.
    with fitz.open(stream=buf.getvalue(), filetype="pdf") as numbered:
        if pn["position"] != "none":
            stamp_page_numbers(numbered, pn, m)
        return numbered.tobytes(garbage=4, deflate=True)


# ---------------------------------------------------------------------------
# Word (.docx) export
#
# python-docx has no HTML/JSON importer, so this walks the sanitized
# ProseMirror JSON tree (see sanitize_report_doc above) directly and builds
# the document node by node.
# ---------------------------------------------------------------------------

DOCX_HEADING_STYLE = {1: "Heading 1", 2: "Heading 2", 3: "Heading 3", 4: "Heading 4"}


def _docx_image_stream(src):
    if not src or not src.startswith("data:image/"):
        return None
    try:
        header, b64 = src.split(",", 1)
        return io.BytesIO(base64.b64decode(b64))
    except (ValueError, base64.binascii.Error):
        return None


def _docx_add_hyperlink(paragraph, url, text, fmt):
    part = paragraph.part
    r_id = part.relate_to(url, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True)
    hyperlink = paragraph._p.makeelement(qn("w:hyperlink"), {qn("r:id"): r_id})
    run_el = paragraph._p.makeelement(qn("w:r"), {})
    rpr = paragraph._p.makeelement(qn("w:rPr"), {})
    color = paragraph._p.makeelement(qn("w:color"), {qn("w:val"): "1155CC"})
    underline = paragraph._p.makeelement(qn("w:u"), {qn("w:val"): "single"})
    rpr.append(color)
    rpr.append(underline)
    if fmt.get("bold"):
        rpr.append(paragraph._p.makeelement(qn("w:b"), {}))
    if fmt.get("italic"):
        rpr.append(paragraph._p.makeelement(qn("w:i"), {}))
    run_el.append(rpr)
    text_el = paragraph._p.makeelement(qn("w:t"), {})
    text_el.text = text
    text_el.set(qn("xml:space"), "preserve")
    run_el.append(text_el)
    hyperlink.append(run_el)
    paragraph._p.append(hyperlink)


def _docx_apply_run_format(run, fmt):
    run.bold = bool(fmt.get("bold"))
    run.italic = bool(fmt.get("italic"))
    run.underline = bool(fmt.get("underline"))
    run.font.strike = bool(fmt.get("strike"))
    if fmt.get("font"):
        run.font.name = fmt["font"]
    if fmt.get("size"):
        run.font.size = Pt(fmt["size"])
    if fmt.get("code"):
        run.font.name = "Courier New"
    if fmt.get("color"):
        try:
            run.font.color.rgb = RGBColor.from_string(fmt["color"].lstrip("#")[:6].ljust(6, "0"))
        except ValueError:
            pass


EMU_PER_CSS_PX = 9525  # 914400 EMU/inch / 96 CSS px/inch


def _docx_add_image(attrs, paragraph, max_width_emu):
    stream = _docx_image_stream(attrs.get("src"))
    if stream is None:
        return
    native = attrs.get("nativeSize")  # (width, height) of the picture a stand-in stands for
    if isinstance(attrs.get("width"), (int, float)) and attrs["width"] > 0:
        # Editor-resized (or snippet-computed) width, in the same CSS px
        # convention used everywhere else in this app -- reflects what the
        # user actually saw/set, unlike the image file's own native size.
        width = Emu(int(attrs["width"] * EMU_PER_CSS_PX))
    elif native:
        width = Emu(native[0])
    else:
        try:
            width = Emu(int(DocxImage.from_blob(stream.getvalue()).width))
        except Exception:
            return
    if max_width_emu:
        width = Emu(min(int(width), max_width_emu))
    # The height that keeps the picture's shape, worked out as python-docx does.
    height = Emu(round(native[1] * (float(width) / float(native[0])))) if native else None
    stream.seek(0)
    run = paragraph.add_run()
    run.add_picture(stream, width=width, height=height)


def _docx_run_format_from_marks(marks):
    fmt = {}
    for mark in marks:
        t = mark.get("type")
        attrs = mark.get("attrs") or {}
        if t in ("bold", "italic", "underline", "strike", "code"):
            fmt[t] = True
        elif t == "textStyle":
            if attrs.get("color"):
                fmt["color"] = attrs["color"]
            if attrs.get("fontFamily"):
                fmt["font"] = _docx_clean_font_name(attrs["fontFamily"].split(",")[0].strip())
            size = re.match(r"([\d.]+)(pt|px)", str(attrs.get("fontSize") or ""))
            if size:
                fmt["size"] = float(size.group(1)) * (0.75 if size.group(2) == "px" else 1)
    return fmt


def _docx_render_inline(nodes, paragraph, max_width_emu):
    for node in nodes:
        t = node.get("type")
        if t == "text":
            fmt = _docx_run_format_from_marks(node.get("marks") or [])
            href = next((m["attrs"]["href"] for m in node.get("marks") or [] if m.get("type") == "link"), None)
            text = node.get("text", "")
            if href and text:
                _docx_add_hyperlink(paragraph, href, text, fmt)
            elif text:
                run = paragraph.add_run(text)
                _docx_apply_run_format(run, fmt)
        elif t == "hardBreak":
            paragraph.add_run().add_break()
        elif t == "image":
            _docx_add_image(node.get("attrs") or {}, paragraph, max_width_emu)


# ---------------------------------------------------------------------------
# Multilevel numbering ("section numbers") -- shared by the PDF and DOCX
# exporters below. Mirrors the template/restart-or-continue attributes the
# live editor's OrderedList node carries (numCascade/numLevels/start -- see
# static/src/listNumbering.js): a template is `numCascade`/`numLevels` on
# the outermost <orderedList> of a nesting chain, and a restart/continue
# override is the native `start` attribute on any <orderedList> (mid-list
# restarts split the list into two sibling nodes -- see
# splitListForRestart-equivalent logic in listNumbering.js). Neither
# exporter can rely on the live browser's own rendering, so both compute the
# same numbers here in Python instead and render them as literal marker
# text.
# ---------------------------------------------------------------------------
LIST_MAX_LEVELS = 6
LIST_WRAPS = {
    "none": ("", ""),
    "period": ("", "."),
    "paren": ("(", ")"),
    "trail": ("", ")"),
}


def _to_alpha(n, upper=False):
    s = ""
    while n > 0:
        n -= 1
        s = chr(97 + (n % 26)) + s
        n //= 26
    return s.upper() if upper else s


_ROMAN_TABLE = [
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
    (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
]


def _to_roman(n, upper=False):
    s = ""
    for value, sym in _ROMAN_TABLE:
        while n >= value:
            s += sym
            n -= value
    return s.upper() if upper else s


def _format_counter_value(n, type_):
    if type_ == "alpha":
        return _to_alpha(n)
    if type_ == "upalpha":
        return _to_alpha(n, upper=True)
    if type_ == "roman":
        return _to_roman(n)
    if type_ == "uproman":
        return _to_roman(n, upper=True)
    return str(n)


def _normalize_levels(levels):
    """levels[i] = {"type", "wrap"} for level i+1 -- falls back to plain
    decimal/period (the default, untemplated look) for any level without an
    explicit entry, matching the editor's own default when numLevels is
    absent."""
    out = []
    for i in range(LIST_MAX_LEVELS):
        lvl = levels[i] if isinstance(levels, list) and i < len(levels) and isinstance(levels[i], dict) else None
        out.append(lvl if lvl else {"type": "decimal", "wrap": "period"})
    return out


class _ListNumberingState:
    """One of these per top-level <orderedList>, threaded through the
    orderedList/listItem recursion of both exporters below. Tracks a
    running per-level counter, including any restart/continue override
    found in an element's own `start` attribute -- mirrors the ListMarkers
    decoration plugin's ListNumberingState in static/src/listNumbering.js."""

    def __init__(self, cascade, levels):
        self.cascade = bool(cascade)
        self.levels = _normalize_levels(levels)
        self.counters = [0] * LIST_MAX_LEVELS

    def enter_list(self, depth, start):
        if isinstance(start, int):
            self.counters[depth - 1] = start - 1

    def next_value(self, depth):
        self.counters[depth - 1] += 1
        return self.counters[depth - 1]

    def marker_text(self, depth):
        start = 1 if self.cascade else depth
        parts = []
        for i in range(start, depth + 1):
            lvl = self.levels[i - 1]
            pre, suf = LIST_WRAPS.get(lvl.get("wrap"), LIST_WRAPS["period"])
            parts.append(pre + _format_counter_value(self.counters[i - 1], lvl.get("type")) + suf)
        return "".join(parts) + " "


DOCX_TEXT_ALIGN = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}


def _docx_render_table(node, doc, max_width_emu):
    """A table node as a Word table: gridded, column widths from the saved ones (scaled to fit the text column),
    each row at least its saved height and not splittable across pages."""
    placed, taken = [], set()  # (row, col, rowspan, colspan, cell)
    for ri, row in enumerate(node.get("content") or []):
        col = 0
        for cell in row.get("content") or []:
            while (ri, col) in taken:
                col += 1
            a = cell.get("attrs") or {}
            rs, cs = a.get("rowspan", 1), a.get("colspan", 1)
            taken.update((ri + i, col + j) for i in range(rs) for j in range(cs))
            placed.append((ri, col, rs, cs, cell))
            col += cs
    nrows = len(node.get("content") or [])
    ncols = max((c + cs for _, c, _, cs, _ in placed), default=0)
    if not nrows or not ncols:
        return
    widths = [None] * ncols
    for _, c, _, cs, cell in placed:
        cw = (cell.get("attrs") or {}).get("colwidth") or []
        for j in range(cs):
            if j < len(cw):
                widths[c + j] = cw[j]
    total = sum(widths) if all(widths) else 0
    px_budget = max_width_emu / EMU_PER_CSS_PX
    scale = min(1, px_budget / total) if total else 1

    table = doc.add_table(rows=nrows, cols=ncols)
    table.style = "Table Grid"
    table.autofit = False
    for row_el, row in zip(table.rows, node.get("content")):
        tr_pr = row_el._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:cantSplit"))
        height = (row.get("attrs") or {}).get("height")
        if height:
            row_el.height = Pt(height * 0.75)
            row_el.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    if total:
        for j, w in enumerate(widths):
            table.columns[j].width = Emu(int(w * scale * EMU_PER_CSS_PX))
    for ri, col, rs, cs, cell in placed:
        target = table.cell(ri, col)
        if rs > 1 or cs > 1:
            target = target.merge(table.cell(ri + rs - 1, col + cs - 1))
        if total:
            target.width = Emu(int(sum(widths[col:col + cs]) * scale * EMU_PER_CSS_PX))
        target._tc.remove(target.paragraphs[0]._p)
        _docx_render_blocks(cell.get("content") or [], target, max_width_emu)
        if not target.paragraphs:
            target.add_paragraph()
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def _docx_render_blocks(nodes, doc, max_width_emu, num_state=None, depth=0):
    for node in nodes:
        t = node.get("type")
        attrs = node.get("attrs") or {}
        content = node.get("content") or []

        if t == "heading":
            p = doc.add_paragraph(style=DOCX_HEADING_STYLE.get(attrs.get("level", 1), "Heading 1"))
            p.alignment = DOCX_TEXT_ALIGN.get(attrs.get("textAlign"))
            _docx_render_inline(content, p, max_width_emu)
        elif t == "horizontalRule":
            doc.add_paragraph().add_run("—" * 20)
        elif t == "paragraph":
            p = doc.add_paragraph()
            p.alignment = DOCX_TEXT_ALIGN.get(attrs.get("textAlign"))
            # Standard spacing is a 1em gap after the paragraph; "tight" has none.
            p.paragraph_format.space_after = Pt(0 if attrs.get("tight") else 11)
            if attrs.get("indent"):
                p.paragraph_format.left_indent = Pt(18 * attrs["indent"])
            _docx_render_inline(content, p, max_width_emu)
        elif t == "blockquote":
            for child in content:
                if child.get("type") == "paragraph":
                    p = doc.add_paragraph(style="Intense Quote")
                    _docx_render_inline(child.get("content") or [], p, max_width_emu)
                else:
                    _docx_render_blocks([child], doc, max_width_emu)
        elif t == "bulletList":
            _docx_render_blocks(content, doc, max_width_emu, depth=depth + 1)
        elif t == "orderedList":
            child_depth = depth + 1
            child_state = num_state or _ListNumberingState(attrs.get("numCascade"), attrs.get("numLevels"))
            child_state.enter_list(child_depth, attrs.get("start"))
            _docx_render_blocks(content, doc, max_width_emu, num_state=child_state, depth=child_depth)
        elif t == "listItem":
            first = content[0] if content else None
            rest = content[1:]
            if num_state is not None:
                num_state.next_value(depth)
                p = doc.add_paragraph(style="List Paragraph")
                p.paragraph_format.left_indent = Pt(18 * depth)
                p.paragraph_format.first_line_indent = Pt(-18)
                p.add_run(num_state.marker_text(depth))
            else:
                p = doc.add_paragraph(style="List Bullet")
            if first and first.get("type") in ("paragraph", "heading"):
                _docx_render_inline(first.get("content") or [], p, max_width_emu)
            elif first:
                rest = [first] + rest
            _docx_render_blocks(rest, doc, max_width_emu, num_state=num_state, depth=depth)
        elif t == "codeBlock":
            run = doc.add_paragraph().add_run(_flatten_json_text(node))
            run.font.name = "Courier New"
        elif t == "table":
            _docx_render_table(node, doc, max_width_emu)
        elif t == "pageRow":
            table = doc.add_table(rows=1, cols=len(content))
            table.autofit = False
            for cell, spec in zip(table.rows[0].cells, content):
                cell.width = Emu(int((_page_cell_width(spec) + PAGE_ROW_GAP_PX) * EMU_PER_CSS_PX))
                cell._tc.remove(cell.paragraphs[0]._p)
                _docx_render_blocks(spec.get("content") or [], cell, max_width_emu)
                if not cell.paragraphs:
                    cell.add_paragraph()
            doc.add_paragraph().paragraph_format.space_after = Pt(0)
        elif t == "image":
            p = doc.add_paragraph()
            p.alignment = {
                "center": WD_ALIGN_PARAGRAPH.CENTER,
                "right": WD_ALIGN_PARAGRAPH.RIGHT,
            }.get(attrs.get("align"), WD_ALIGN_PARAGRAPH.LEFT)
            _docx_add_image(attrs, p, max_width_emu)


def _docx_field_run(paragraph, tag, text=None, **attrs):
    run = paragraph.add_run()
    el = OxmlElement(tag)
    for key, val in attrs.items():
        el.set(qn(key), val)
    if text is not None:
        el.text = text
        el.set(qn("xml:space"), "preserve")
    run._r.append(el)
    return run


def _docx_add_page_field(paragraph):
    """Inserts a plain Word PAGE field: { PAGE }. The literal "1" is only the
    cached display value Word shows before it first recalculates fields."""
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "begin"})
    _docx_field_run(paragraph, "w:instrText", " PAGE ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "separate"})
    paragraph.add_run("1")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "end"})


def _docx_add_conditional_page_field(paragraph, skip, first=1):
    """Inserts { IF { PAGE } > skip "{ = { PAGE } - skip + first - 1 }" "" } -- Word
    evaluates this per rendered page, so it correctly hides the number on
    the first `skip` pages (and restarts the visible count at `first` right after)
    regardless of where python-docx's own generation loop happened to put
    paragraph/section boundaries (which don't correspond to physical pages
    -- only Word's own layout does)."""
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "begin"})
    _docx_field_run(paragraph, "w:instrText", " IF ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "begin"})
    _docx_field_run(paragraph, "w:instrText", " PAGE ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "end"})
    _docx_field_run(paragraph, "w:instrText", f' > {skip} "')
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "begin"})
    _docx_field_run(paragraph, "w:instrText", " = ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "begin"})
    _docx_field_run(paragraph, "w:instrText", " PAGE ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "end"})
    delta = first - 1 - skip
    _docx_field_run(paragraph, "w:instrText", f" {'+' if delta >= 0 else '-'} {abs(delta)} ")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "end"})
    _docx_field_run(paragraph, "w:instrText", '" "" ')
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "separate"})
    paragraph.add_run("")
    _docx_field_run(paragraph, "w:fldChar", **{"w:fldCharType": "end"})


def _docx_clean_font_name(name):
    """Strips the CSS-quoting single quotes multi-word font values carry
    (e.g. "'Times New Roman'", matching the #pageNumberFontInput option
    values in reports.html) -- python-docx's run.font.name wants the bare
    family name, not a CSS font-family value."""
    return name.strip("'") if isinstance(name, str) else name


def _docx_apply_page_numbers(doc, page_numbers):
    position = page_numbers.get("position", "none")
    if position == "none":
        return
    vert, _, horiz = position.partition("-")
    align = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
    }[horiz]

    section = doc.sections[0]
    container = section.header if vert == "top" else section.footer
    container.is_linked_to_previous = False
    paragraph = container.paragraphs[0] if container.paragraphs else container.add_paragraph()
    paragraph.alignment = align

    skip = page_numbers.get("skip", 0)
    first = page_numbers.get("first", 1)
    if skip > 0 or first != 1:
        _docx_add_conditional_page_field(paragraph, skip, first)
    else:
        _docx_add_page_field(paragraph)

    font_name = _docx_clean_font_name(page_numbers.get("font"))
    font_size = page_numbers.get("fontSize")
    color = page_numbers.get("color")
    for run in paragraph.runs:
        if color:
            run.font.color.rgb = RGBColor.from_string(color[1:].upper())
        if page_numbers.get("shape", "none") != "none":
            # Word has no simple circle around a field, so both shapes come out as a box.
            bdr = OxmlElement("w:bdr")
            for attr, val in (("val", "single"), ("sz", "6"), ("space", "1"), ("color", color[1:].upper())):
                bdr.set(qn(f"w:{attr}"), val)
            run._r.get_or_add_rPr().append(bdr)
        if font_name:
            run.font.name = font_name
        if font_size:
            run.font.size = Pt(font_size)

    # Word normally shows a field's *cached* value until it's recalculated
    # (on manual refresh, or a print); force recalculation on open so the
    # page numbers are correct the first time the file is viewed.
    update_fields = OxmlElement("w:updateFields")
    update_fields.set(qn("w:val"), "true")
    doc.settings.element.append(update_fields)


def _docx_new_unnumbered_section(doc):
    """Starts a new section on the next odd (front) page, with an empty header and footer so the report's page
    numbers stop; Word adds the blank page before it when needed."""
    section = doc.add_section(WD_SECTION.ODD_PAGE)
    section.header.is_linked_to_previous = False
    section.footer.is_linked_to_previous = False
    return section


def _docx_set_tab_stops(doc):
    """Word's default tab stop is 0.5in; the editors use 40px (30pt), so set that for tabs to line up as when editing."""
    doc.settings.element.find(qn("w:defaultTabStop")).set(qn("w:val"), "600")


def render_report_docx(title, doc_json, margins=None, page_numbers=None, annexure_pages=None, list_of_documents=None,
                       images=None):
    """`list_of_documents`: (ctx, rows) as for list_of_documents_docx; added as editable text after the report, before
    the annexure pages (which are images). Neither is page-numbered, as they carry their own numbers.
    `annexure_pages`: [(width, height in points, load)] as from _annexure_page_images, put in as stand-ins of `images`
    (an export_stream.DocxImages), whose stream() then writes the finished file from the bytes returned here."""
    doc = DocxDocument()
    doc.styles["Normal"].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(11)
    _docx_set_tab_stops(doc)

    section = doc.sections[0]
    m = sanitize_margins(margins)
    section.left_margin = Pt(m["left"])
    section.right_margin = Pt(m["right"])
    section.top_margin = Pt(m["header"])
    section.bottom_margin = Pt(m["footer"])
    max_width_emu = int(section.page_width - section.left_margin - section.right_margin)
    max_height_emu = int(section.page_height - section.top_margin - section.bottom_margin)
    report_layout = (section.page_width, section.page_height, section.left_margin, section.right_margin,
                     section.top_margin, section.bottom_margin)

    _docx_apply_page_numbers(doc, sanitize_page_numbers(page_numbers))

    doc_json = split_page_rows(doc_json, max_width_emu / EMU_PER_CSS_PX)
    _docx_render_blocks(doc_json.get("content") or [], doc, max_width_emu)
    if list_of_documents:
        list_section = _docx_new_unnumbered_section(doc)
        list_width = _docx_set_list_of_documents_layout(list_section)
        _docx_add_list_of_documents(doc, *list_of_documents, list_width)
    if annexure_pages:
        annex_section = _docx_new_unnumbered_section(doc)
        (annex_section.page_width, annex_section.page_height, annex_section.left_margin, annex_section.right_margin,
         annex_section.top_margin, annex_section.bottom_margin) = report_layout
        _docx_add_annexure_pages(doc, annexure_pages, images, max_width_emu, max_height_emu)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


ANNEXURE_DOCX_DPI = 130


def _docx_add_annexure_pages(doc, pages, images, max_width_emu, max_height_emu):
    """Appends each annexure page as an image on a page of its own, scaled to fit the text area."""
    for n, (width, height, load) in enumerate(pages):
        scale = min(max_width_emu / width, max_height_emu / height)
        p = doc.add_paragraph()
        p.paragraph_format.page_break_before = n > 0  # the first follows the new section's own page break
        p.paragraph_format.space_after = Pt(0)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.add_run().add_picture(io.BytesIO(images.stand_in(("annexure", n), load, "JPEG")),
                                width=Emu(int(width * scale)), height=Emu(int(height * scale)))


def _page_jpeg(page):
    """A PyMuPDF page as the picture the Word export shows it as."""
    data = page.get_pixmap(dpi=ANNEXURE_DOCX_DPI).tobytes("jpeg", jpg_quality=85)
    fitz.TOOLS.store_shrink(100)  # MuPDF would otherwise keep every page's decoded images
    return data


@app.context_processor
def inject_notifications():
    """The title bar's notification bell (templates/_notifications.html)."""
    if not getattr(g, "user", None):
        return {}
    return {"notification_count": storage.count_notifications(g.user.id)}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    # A signed-out visitor lands on the public content aggregation page
    # instead of being sent to sign in -- see auth.PUBLIC_ENDPOINTS.
    if g.user is None:
        return redirect(url_for("public_view"))
    return render_template("index.html")


@app.route("/api/settings/advanced", methods=["PUT"])
def api_set_show_advanced():
    """Saves whether this user has "View advanced features" turned on."""
    show = (request.get_json(silent=True) or {}).get("show")
    if not isinstance(show, bool):
        return jsonify({"error": "show must be true or false"}), 400
    storage.set_show_advanced(g.user.id, show)
    return jsonify({"show": show})


def can_arrange_sections(owner_id):
    """Whether the user may change the section layout of `owner_id`'s workspace (None or their own id: theirs). In a
    collaborator's, that takes a create or edit role on one of the collaborator's causes, or edit access to a case in one."""
    if g.user.is_guest:
        return False
    return owner_id in (None, g.user.id) or bool(creation_targets(owner_id))


def with_hidden(order, before, visible):
    """A collaborator's order of the items they can see, with the others put back at the places they had."""
    merged = list(order)
    for place, item in enumerate(before):
        if item not in visible:
            merged.insert(place, item)
    return merged


def _workspace_sections(kind, items_key, load, save):
    """GET and PUT of a section layout, which belongs to a workspace: ?owner= names a collaborator's, else it is the
    user's own. The URL names it, not the account cookie, so that a page left open keeps saving to the workspace it
    shows. A collaborator is sent only the items they can see, and their save keeps the others where they were."""
    owner = request.args.get("owner", type=int) or g.user.id
    shared = owner != g.user.id
    if shared and not any(a["id"] == owner for a in collaborator_accounts()):
        raise DocumentError("That user hasn't shared anything with you", 403)
    visible = storage.accessible_ids(g.user.id, kind) if shared else None

    if request.method == "GET":
        sections = load(owner)
        if shared:
            sections = [{**sec, items_key: [i for i in sec[items_key] if i in visible]} for sec in sections]
        return jsonify(sections)

    if shared and not can_arrange_sections(owner):
        raise DocumentError("You don't have permission to change the buckets in this workspace", 403)
    data = request.get_json(silent=True)
    if not isinstance(data, list) or len(data) > 100:
        return jsonify({"error": "buckets must be a list"}), 400
    clean = []
    for sec in data:
        if not (isinstance(sec, dict) and isinstance(sec.get("id"), str) and isinstance(sec.get("name"), str)
                and isinstance(sec.get(items_key), list)):
            return jsonify({"error": "invalid bucket"}), 400
        clean.append({
            "id": sec["id"][:40], "name": sec["name"].strip()[:80],
            items_key: [i[:100] for i in sec[items_key][:2000] if isinstance(i, str)],
        })
    if not shared:
        save(owner, clean)
        return jsonify(clean)
    clean = [{**sec, items_key: [i for i in sec[items_key] if i in visible]} for sec in clean]
    before = {sec["id"]: sec[items_key] for sec in load(owner)}
    save(owner, [{**sec, items_key: with_hidden(sec[items_key], before.get(sec["id"], []), visible)} for sec in clean])
    return jsonify(clean)


def _into_bucket(owner_id, doc_id, name):
    """Puts a document in the bucket of that name on the workspace's documents page, making the bucket if need be."""
    sections = storage.get_document_sections(owner_id)
    bucket = next((s for s in sections if s["name"] == name), None)
    if bucket is None:
        bucket = {"id": new_object_id()[:40], "name": name, "documents": []}
        sections.append(bucket)
    bucket["documents"].append(doc_id)
    storage.set_document_sections(owner_id, sections)


@app.route("/api/report-sections", methods=["GET", "PUT"])
def api_report_sections():
    """A workspace's reports-page sections (names, order, and which report
    cards sit in each; unlisted reports are in the implicit General)."""
    return _workspace_sections("report", "reports", storage.get_report_sections, storage.set_report_sections)


@app.route("/api/document-sections", methods=["GET", "PUT"])
def api_document_sections():
    """A workspace's documents-page sections (names, order, and which document
    cards sit in each; unlisted documents are in the implicit General)."""
    return _workspace_sections("source", "documents", storage.get_document_sections, storage.set_document_sections)


ACCOUNT_FIELD_MAX_CHARS = 100
PHOTO_MAX_PIXELS = 512
CERTIFICATE_MAX_BYTES = 10 * 1024 * 1024
CERTIFICATE_MAX_PAGES = 10
CERTIFICATE_MAX_PIXELS = 2000  # the longer side of an uploaded image, or of a PDF page as shown
# What a user can say they are on the My account page, by uploading what shows it (one file or several, kept
# together). "one" is how it reads in a sentence, "label" beside the switch.
PROFESSIONS = {
    "advocate": {"one": "an advocate", "label": "an advocate (lawyer)",
                 "upload": "your credentials as one, such as your enrolment certificate"},
    "doctor": {"one": "a doctor", "label": "a doctor", "upload": "your medical registration certificates"},
}
DEFAULT_COUNTRY = "India"
COUNTRIES = [
    "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia",
    "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium",
    "Belize", "Benin", "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria",
    "Burkina Faso", "Burundi", "Cabo Verde", "Cambodia", "Cameroon", "Canada", "Central African Republic", "Chad",
    "Chile", "China", "Colombia", "Comoros", "Congo", "Costa Rica", "Croatia", "Cuba", "Cyprus", "Czechia",
    "Democratic Republic of the Congo", "Denmark", "Djibouti", "Dominica", "Dominican Republic", "Ecuador", "Egypt",
    "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini", "Ethiopia", "Fiji", "Finland", "France",
    "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece", "Grenada", "Guatemala", "Guinea", "Guinea-Bissau",
    "Guyana", "Haiti", "Honduras", "Hungary", "Iceland", "India", "Indonesia", "Iran", "Iraq", "Ireland", "Israel",
    "Italy", "Ivory Coast", "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati", "Kuwait", "Kyrgyzstan",
    "Laos", "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania", "Luxembourg",
    "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands", "Mauritania", "Mauritius",
    "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco", "Mozambique", "Myanmar",
    "Namibia", "Nauru", "Nepal", "Netherlands", "New Zealand", "Nicaragua", "Niger", "Nigeria", "North Korea",
    "North Macedonia", "Norway", "Oman", "Pakistan", "Palau", "Palestine", "Panama", "Papua New Guinea", "Paraguay",
    "Peru", "Philippines", "Poland", "Portugal", "Qatar", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis",
    "Saint Lucia", "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Sao Tome and Principe",
    "Saudi Arabia", "Senegal", "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia",
    "Solomon Islands", "Somalia", "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan",
    "Suriname", "Sweden", "Switzerland", "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste",
    "Togo", "Tonga", "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan", "Tuvalu", "Uganda", "Ukraine",
    "United Arab Emirates", "United Kingdom", "United States", "Uruguay", "Uzbekistan", "Vanuatu", "Vatican City",
    "Venezuela", "Vietnam", "Yemen", "Zambia", "Zimbabwe",
]


@app.route("/account")
def account_view():
    profile = storage.get_profile(g.user.id)
    country = profile["country"] or DEFAULT_COUNTRY
    # A country saved earlier as free text stays selectable, so it isn't silently replaced.
    options = COUNTRIES if country in COUNTRIES or country == "Other" else [country] + COUNTRIES
    return render_template("account.html", profile=profile, countries=options, country=country, cities=CITIES_BY_COUNTRY,
                           default_cities=DEFAULT_CITY_BY_COUNTRY,
                           professions=PROFESSIONS, certificates=storage.list_certificates(g.user.id))


@app.route("/account/photo")
def account_photo():
    photo = storage.get_photo(g.user.id)
    if photo is None:
        abort(404)
    return Response(photo, mimetype="image/jpeg", headers={"Cache-Control": "private, no-cache"})


@app.route("/api/account/details", methods=["PUT"])
def api_account_details():
    body = request.get_json(silent=True) or {}
    values = []
    for field in ("full_name", "city", "country"):
        value = body.get(field, "")
        if not isinstance(value, str) or len(value.strip()) > ACCOUNT_FIELD_MAX_CHARS:
            raise DocumentError(f"Each detail must be at most {ACCOUNT_FIELD_MAX_CHARS} characters.", 400)
        values.append(value.strip())
    storage.set_profile(g.user.id, *values)
    return jsonify({"ok": True})


@app.route("/api/account/photo", methods=["POST", "DELETE"])
def api_account_photo():
    if request.method == "DELETE":
        storage.set_photo(g.user.id, None)
        return jsonify({"ok": True})
    upload = request.files.get("photo")
    if upload is None:
        raise DocumentError("Please choose a photo.", 400)
    try:
        img = Image.open(upload.stream)
        img = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise DocumentError("That file isn't an image we can read. Please choose a JPEG or PNG photo.", 400)
    img.thumbnail((PHOTO_MAX_PIXELS, PHOTO_MAX_PIXELS))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)  # re-encoding also drops any metadata or embedded payload
    storage.set_photo(g.user.id, out.getvalue())
    return jsonify({"ok": True})


def _certificate_from(data: bytes) -> tuple[bytes, int]:
    """(what to keep of an uploaded advocate's certificate, its number of pages): a PDF as it is, an image re-encoded as
    a JPEG. Whether it really is a certificate is not checked."""
    unreadable = DocumentError("That file can't be read. Please upload a PDF, or a JPEG or PNG image.", 400)
    if data.startswith(b"%PDF-"):
        try:
            with fitz.open(stream=data, filetype="pdf") as d:
                if d.needs_pass:
                    raise DocumentError("That PDF needs a password. Please upload one without a password.", 400)
                pages = d.page_count
                if not 1 <= pages <= CERTIFICATE_MAX_PAGES:
                    raise DocumentError(f"A certificate may have at most {CERTIFICATE_MAX_PAGES} pages.", 400)
                for page in d:  # every page must be one that can be shown
                    page.get_pixmap(matrix=fitz.Matrix(0.1, 0.1))
        except DocumentError:
            raise
        except Exception:
            raise unreadable
        finally:
            fitz.TOOLS.store_shrink(100)
        return data, pages
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise unreadable
    img.thumbnail((CERTIFICATE_MAX_PIXELS, CERTIFICATE_MAX_PIXELS))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue(), 1


@app.route("/account/certificate/<profession>/<int:certificate_id>")
def account_certificate(profession, certificate_id):
    """One page (?page=N) of one of the signed-in user's own certificates, as an image."""
    found = storage.get_certificate(g.user.id, profession, certificate_id)
    page = request.args.get("page", 1, type=int)
    if found is None or not 1 <= page <= found[1]:
        abort(404)
    data, mimetype = found[0], "image/jpeg"
    if data.startswith(b"%PDF-"):
        with fitz.open(stream=data, filetype="pdf") as d:
            rect = d[page - 1].rect
            zoom = min(2.0, CERTIFICATE_MAX_PIXELS / max(rect.width, rect.height))
            data, mimetype = d[page - 1].get_pixmap(matrix=fitz.Matrix(zoom, zoom)).tobytes("png"), "image/png"
        fitz.TOOLS.store_shrink(100)
    return Response(data, mimetype=mimetype, headers={"Cache-Control": "private, no-store"})


@app.route("/api/account/certificate/<profession>", methods=["POST", "DELETE"])
@app.route("/api/account/certificate/<profession>/<int:certificate_id>", methods=["DELETE"])
def api_account_certificate(profession, certificate_id=None):
    """Uploading certificates is how a user says they are an advocate or a doctor; deleting the last of them (one by
    one, or all at once) takes that back."""
    if profession not in PROFESSIONS:
        abort(404)
    if request.method == "DELETE":
        storage.delete_certificates(g.user.id, profession, certificate_id)
        return jsonify({"ok": True})
    if request.form.get("affirm") != "yes":
        raise DocumentError(f"Please affirm that you are {PROFESSIONS[profession]['one']} and that this proves your right to practise as one.", 400)
    uploads = request.files.getlist("certificate")
    if not uploads:
        raise DocumentError("Please choose your certificate.", 400)
    if len(uploads) > CERTIFICATE_MAX_PAGES:
        raise DocumentError("Too many files were chosen.", 400)
    files, left = [], CERTIFICATE_MAX_BYTES
    for upload in uploads:
        data = upload.stream.read(left + 1)
        if not data:
            raise DocumentError("Please choose your certificate: one of the files is empty.", 400)
        if len(data) > left:
            raise DocumentError(f"An upload must be at most {CERTIFICATE_MAX_BYTES // (1024 * 1024)} MB in all.", 400)
        left -= len(data)
        files.append(data)
    parts = [_certificate_from(data) for data in files]
    kept = storage.add_certificates(g.user.id, profession, parts, CERTIFICATE_MAX_PAGES)
    if kept is None:
        raise DocumentError(f"Your certificates as {PROFESSIONS[profession]['one']} may have at most {CERTIFICATE_MAX_PAGES} pages in all.", 400)
    return jsonify({"ok": True, "certificates": kept})


@app.route("/api/account/password", methods=["POST"])
def api_account_password():
    body = request.get_json(silent=True) or {}
    old, new, confirm = (str(body.get(k) or "") for k in ("old_password", "new_password", "confirm_password"))
    # The challenge is checked (and used up) first, so old passwords can't be guessed without solving one per try.
    if not auth.captcha_passed(str(body.get("captcha_id") or ""), str(body.get("captcha_answer") or "")):
        raise DocumentError("The characters you typed didn't match the image. Please try the new one.", 400)
    if not g.user.check_password(old[:auth.PASSWORD_MAX_CHARS]):
        raise DocumentError("Your current password is incorrect.", 403)
    if len(new) < auth.PASSWORD_MIN_CHARS:
        raise DocumentError(f"Your new password must be at least {auth.PASSWORD_MIN_CHARS} characters long.", 400)
    if len(new) > auth.PASSWORD_MAX_CHARS:
        raise DocumentError("That password is too long.", 400)
    if new != confirm:
        raise DocumentError("The two new passwords don't match.", 400)
    storage.set_password_hash(
        g.user.id, auth.User.hash_password(new), auth._hash_token(request.cookies.get(auth.SESSION_COOKIE, "")),
    )
    return jsonify({"ok": True})


def _page_count(doc_id, raw_type):
    """(number of pages, normalized type) of a document the user may view."""
    norm_type = _check_pdf_access(doc_id, raw_type)
    return _page_counts([{"id": doc_id, "type": norm_type}])[doc_id], norm_type


def _page_counts(docs):
    """{id: number of pages} of these {"id", "type"} documents, each counted once and remembered. Access is not
    checked: give only documents the user may view, such as those of an _annexure_payload."""
    counts = storage.page_counts([d["id"] for d in docs])
    for d in docs:
        if d["id"] not in counts:
            counts[d["id"]] = _count_pages(d["id"], d["type"])
            storage.set_page_count(d["id"], counts[d["id"]])
    return counts


def _count_pages(doc_id, raw_type):
    """The number of pages, without loading the whole document."""
    try:
        f = storage.open_document_pdf(doc_id)
    except storage.StorageError as exc:
        raise DocumentError(str(exc), 500) from exc
    try:
        import pypdfium2 as pdfium
        with _pdfium_lock:
            doc = pdfium.PdfDocument(f)
            try:
                return len(doc)
            finally:
                doc.close()
    except DocumentError:
        raise
    except Exception:
        app.logger.warning("PDFium could not read %s; falling back to PyMuPDF", doc_id, exc_info=True)
    finally:
        f.close()
    pdf_bytes, _ = _get_pdf_bytes(doc_id, raw_type)
    with fitz.open(stream=pdf_bytes, filetype="pdf") as d:
        return d.page_count


@app.route("/annotations")
def page_view():
    doc_id = request.args.get("doc", "")
    raw_type = request.args.get("type", "pdf")

    if not doc_id:
        # ?owner= opens the list in that collaborator's account (the back link from a document they shared).
        switch = switch_account_to(request.args.get("owner", type=int))
        if switch:
            return switch
        return render_template("annotations.html", doc_id="", docs=attach_owners("source", scoped_source_docs()), default_cause=default_cause_for_display(), can_create=can_create_here(),
                               sections_owner=viewing_owner_id(), can_arrange=can_arrange_sections(viewing_owner_id()))

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        raise DocumentError("page must be an integer", 400)

    page_count, norm_type = _page_count(doc_id, raw_type)
    if page_count == 0:
        raise DocumentError("Document has no pages", 400)
    page = max(1, min(page, page_count))
    if not g.user.is_guest:  # a key holder has no account to remember it against
        storage.record_document_view(g.user.id, doc_id)

    # Build "/render/__PAGE__"-style URL templates (page=1 always exists; the
    # literal "/1" segment right after the fixed route prefix is unambiguous
    # since doc_id can never contain "/", so this string-replace is safe).
    render_url_base = url_for("api_render", doc_id=doc_id, page=1, type=raw_type).replace("/render/1", "/render/__PAGE__")
    render_url_base += f"&r={storage.get_document_rev(doc_id)}"  # changes when a page is rotated, so cached images are not reused
    annotations_url_base = url_for("api_annotations", doc_id=doc_id, page=1, type=raw_type).replace(
        "/annotations/1", "/annotations/__PAGE__"
    )
    snippet_url_base = url_for("api_create_snippet", doc_id=doc_id, page=1, type=raw_type).replace(
        "/snippet/1", "/snippet/__PAGE__"
    )

    return render_template(
        "annotations.html",
        doc_id=doc_id,
        doc_type=raw_type,
        norm_type=norm_type,
        source_docs=switchable_source_docs(doc_id),
        recent_doc_ids=recent_document_ids(),
        doc_title=storage.get_document_title(doc_id),
        doc_description=storage.get_document_description(doc_id),
        description_url=url_for("api_doc_description", doc_id=doc_id),
        can_edit=has_role("source", doc_id, "editor"),
        can_transfer=has_role("source", doc_id, "owner") and not g.user.is_guest
            and any(u != g.user.id for u in storage.document_cause_owner_ids(doc_id)),
        can_split=has_role("source", doc_id, "owner") and not g.user.is_guest,
        can_ocr=has_role("source", doc_id, "editor") and not g.user.is_guest,
        split_url=url_for("api_doc_split", doc_id=doc_id),
        splitting=storage.is_document_splitting(doc_id),
        has_pre_ocr=storage.has_pre_ocr_original(doc_id),
        has_ocr_files=bool(storage.ocr_output_names(doc_id)),
        ocr_label=ocr.get_engine().label if ocr.get_engine().available() else "",
        ocr_notice=ocr.get_engine().notice,
        ai_user_needed="" if g.user.ai_user else AI_USER_NEEDED,
        shared_with_me=is_shared_with_me("source", doc_id),
        owner_link_id=owner_link_id("source", doc_id),
        has_reports=bool(in_viewed_account("report", storage.list_reports(g.user.id))),
        can_create=can_create_here(),
        title_url=url_for("api_doc_title", doc_id=doc_id),
        page=page,
        page_count=page_count,
        render_url_base=render_url_base,
        annotations_url_base=annotations_url_base,
        snippet_url_base=snippet_url_base,
    )


@app.route("/reports")
def documents_view():
    if not request.args.get("report"):
        # ?owner= opens the list in that collaborator's account (the back link from a report they shared).
        switch = switch_account_to(request.args.get("owner", type=int))
        if switch:
            return switch
    source_docs = list_source_docs()

    report_id = request.args.get("report", "")
    if report_id:
        check_report_id(report_id)
        require_role("report", report_id)
        if not storage.report_exists(report_id):
            raise DocumentError(f"No report with id {report_id!r}", 404)

    can_edit = bool(report_id) and has_role("report", report_id, "editor")

    report_cause_titles = []
    if report_id:
        this_report = add_cause_titles([r for r in storage.list_reports(g.user.id) if r["id"] == report_id])
        if this_report:
            report_cause_titles = this_report[0]["cause_titles"]
            # "Insert from": only documents in the report's cause(s) -- plus
            # the report's own source document, so it stays selectable.
            report_causes = set(this_report[0]["all_cause_ids"])
            source_docs = [
                d for d in source_docs
                if d["id"] == this_report[0]["source_doc"] or report_causes & set(d["all_cause_ids"])
            ]

    preselect_source = request.args.get("source", "")
    preselect_type = request.args.get("type", "pdf")
    if preselect_source:
        check_doc_id(preselect_source)
        if not any(d["id"] == preselect_source for d in source_docs):
            preselect_source = ""

    return render_template(
        "reports.html",
        source_docs=source_docs,
        recent_doc_ids=recent_document_ids(),
        default_cause=default_cause_for_display(),
        report_id=report_id,
        can_edit=can_edit,
        shared_with_me=bool(report_id) and is_shared_with_me("report", report_id),
        owner_link_id=owner_link_id("report", report_id) if report_id else None,
        can_create=can_create_here(),
        sections_owner=viewing_owner_id(),
        can_arrange=can_arrange_sections(viewing_owner_id()),
        report_cause_titles=report_cause_titles,
        preselect_source=preselect_source,
        preselect_type=preselect_type,
    )


@app.route("/annexures")
def annexures_view():
    report_id = request.args.get("annexure", "")
    check_report_id(report_id)
    require_role("report", report_id)
    report = storage.get_report(report_id)
    if report is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)
    return render_template(
        "annexures.html",
        report_id=report_id,
        report_name=report["name"],
        annexure_url=url_for("api_report_annexure", report_id=report_id),
        can_edit=has_role("report", report_id, "editor"),
    )


@app.route("/allegations")
def allegations_view():
    # Allegations are scoped by the user's access to their cause (see
    # api_allegations below); "case" is only an optional hint from the cases workspace to pre-filter the list to
    # allegations linked to that case, not a page the allegation belongs to.
    filter_case_id = request.args.get("case", "")
    if filter_case_id:
        check_report_id(filter_case_id)
        require_role("case", filter_case_id)
        # A link to a collaborator's case opens in their account.
        switch = switch_account_for_cause(storage.get_case(filter_case_id)["cause_id"])
        if switch:
            return switch

    # ?allegation= opens one allegation (a link to something shared with the user, who may not have its cause as their default).
    focus_id = request.args.get("allegation", "")
    if focus_id:
        check_report_id(focus_id)
    shared = False
    if focus_id and not g.user.is_guest:
        allegation = storage.get_allegation(focus_id)
        if allegation is not None:
            switch = switch_account_for_cause(allegation["cause_id"])
            if switch:
                return switch
            # Governed by the better of the cause and allegation roles (see require_allegation_role).
            roles = {storage.get_role(g.user.id, "cause", allegation["cause_id"]), storage.get_role(g.user.id, "allegation", focus_id)}
            shared = "owner" not in roles and bool(roles - {None})
    return render_template("allegations.html", filter_case_id=filter_case_id, focus_allegation_id=focus_id, shared_with_me=shared, can_create=can_create_here())


ACTIVITY_KIND_LABELS = {"cause": "Cause", "case": "Case", "allegation": "Allegation", "report": "Report", "source": "Document"}


@app.route("/activities")
def activities_view():
    """The activity log of the user's current cause (the one picked in the
    title bar), or of ?cause_id=. Only someone who can edit a cause sees who
    has been at it."""
    if g.user.is_guest:
        raise DocumentError("Activity logs aren't available through a Share link", 403)
    cause_id = request.args.get("cause_id") or resolve_default_cause_id()
    check_report_id(cause_id)
    require_role("cause", cause_id, "editor")
    cause = storage.get_cause(cause_id)
    page = request.args.get("page", 1, type=int)
    # The browser records its zone in the "tz" cookie; Indian Standard Time until it has.
    tz = request.cookies.get("tz", "")
    try:
        ZoneInfo(tz)
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
        tz = "Asia/Kolkata"
    return render_template("activities.html", cause_id=cause_id, cause_title=cause["title"] or cause_id, tz=tz,
                           log=storage.list_cause_activity(cause_id, page, tz), kind_labels=ACTIVITY_KIND_LABELS)


@app.route("/cases")
def cases_view():
    # A link to a collaborator's case opens in their account.
    wanted = request.args.get("case", "")
    if wanted and DOC_ID_RE.match(wanted) and not g.user.is_guest:
        case = storage.get_case(wanted)
        switch = switch_account_for_cause(case["cause_id"]) if case and storage.get_role(g.user.id, "case", wanted) else None
        if switch:
            return switch
    return render_template("cases.html", can_create=can_create_cases_here())


@app.route("/case-details")
def case_details_view():
    case_id = request.args.get("case", "")
    shared = bool(DOC_ID_RE.match(case_id)) and is_shared_with_me("case", case_id)
    return render_template("case_details.html", is_admin=g.user.is_admin, shared_with_me=shared)


# ---------------------------------------------------------------------------
# Collaborations: invite another user by email; once they accept, share
# objects you own with them (viewer or editor) -- see
# db/migrations/015_collaborations.sql.
# ---------------------------------------------------------------------------

STATUS_LABELS = {"sent": "Invitation Sent", "received": "Invitation Received", "confirmed": "Confirmed"}
ADMIN_ROLE_PHRASES = {"viewer": "view it", "creator": "view it and create things under it", "editor": "edit it"}
APPROVAL_LINK_LIFETIME = timedelta(days=7)
APPROVAL_MAILS_PER_HOUR = 20


def approval_token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def own_collaboration(collaboration_id, *, confirmed=False):
    """The collaboration with this id, provided the user is a party to it
    (else the usual 404), plus the other party's id."""
    row = storage.get_collaboration(collaboration_id)
    if row is None or g.user.id not in (row["inviter_id"], row["invitee_id"]):
        raise DocumentError("No such collaboration", 404)
    if confirmed and row["status"] != "confirmed":
        raise DocumentError("That collaboration hasn't been accepted yet", 400)
    other_id = row["invitee_id"] if row["inviter_id"] == g.user.id else row["inviter_id"]
    return row, other_id


@app.route("/collaborations")
def collaborations_view():
    return render_template("collaborations.html")


@app.route("/api/collaborations/captcha")
def api_collaborations_captcha():
    return jsonify(auth.new_captcha())


@app.route("/api/collaborations", methods=["GET", "POST"])
def api_collaborations():
    if request.method == "GET":
        cards = storage.list_collaborations(g.user.id)
        for card in cards:
            card["status_label"] = STATUS_LABELS[card["status"]]
            if card["status"] == "confirmed":
                card["shared_by_me"] = storage.list_shared_objects(g.user.id, card["other_id"])
                card["shared_with_me"] = storage.list_shared_objects(card["other_id"], g.user.id)
            del card["other_id"]
        return jsonify({"collaborations": cards, "shareable": storage.list_owned_objects(g.user.id),
                        "approvals": storage.list_invitations_to_approve(g.user.id), "workspace": invite_workspace()})

    body = request.get_json(silent=True) or {}
    email = auth.normalize_email(body.get("email"))
    # The challenge is checked (and used up) first, so an unsolved one can't
    # be used to find out which emails are registered.
    if not auth.captcha_passed(str(body.get("captcha_id") or ""), str(body.get("captcha_answer") or "")):
        raise DocumentError("The characters you typed didn't match the image. Please try the new one.", 400)
    if not auth.EMAIL_RE.match(email) or len(email) > auth.EMAIL_MAX_CHARS:
        raise DocumentError("Please enter a valid email address.", 400)
    invitee = storage.get_user_by_email(email)
    if invitee is None:
        raise DocumentError("That email address is not currently associated with a user of this website.", 404)
    if invitee["id"] == g.user.id:
        raise DocumentError("You can't invite yourself to collaborate.", 400)
    existing = storage.find_collaboration(g.user.id, invitee["id"])
    if existing is not None:
        if existing["status"] == "confirmed":
            raise DocumentError("You are already collaborating with that user.", 409)
        if existing["inviter_id"] == g.user.id:
            raise DocumentError("You have already invited that user.", 409)
        raise DocumentError("That user has already invited you -- accept their invitation below.", 409)
    if storage.create_collaboration(g.user.id, invitee["id"]) is None:
        raise DocumentError("You have already invited that user.", 409)
    # Tell the invitee. Capped per address so deleting and re-sending
    # invitations can't be used to flood someone's inbox.
    if storage.record_signup_attempt(
        "mail:invite:" + invitee["email"].lower(), auth.MAIL_LIMIT_PER_ADDRESS, auth.MAIL_LIMIT_WINDOW_SECONDS,
    ):
        _, site_name, _ = mailer.site_for_host(request.host)
        mailer.send_action_email(
            request.host, invitee["email"], f"{g.user.email} invited you to collaborate on {site_name}",
            f"{g.user.email} has invited you to collaborate on {site_name}. "
            "Sign in to accept or decline the invitation.",
            "View the invitation", mailer.base_url(request.host) + url_for("collaborations_view"),
            "Nothing is shared with them unless you accept and choose what to share. "
            "If you don't know this person, you can ignore this email.",
        )
    return jsonify({"ok": True})


@app.route("/api/collaborations/seen", methods=["POST"])
def api_collaborations_seen():
    """The user has looked at the page: their accepted invitations stop
    counting as notifications."""
    storage.mark_acceptances_seen(g.user.id)
    return jsonify({"ok": True})


@app.route("/api/collaboration/<int:collaboration_id>", methods=["DELETE"])
def api_collaboration_item(collaboration_id):
    """Withdraws an invitation you sent, declines one you received, or ends
    a confirmed collaboration -- which also removes everything either of you
    had shared with the other."""
    row, other_id = own_collaboration(collaboration_id)
    if row["status"] == "confirmed":
        storage.end_collaboration(collaboration_id, g.user.id, other_id)
    else:
        storage.delete_pending_collaboration(collaboration_id, g.user.id)
    return jsonify({"ok": True})


@app.route("/api/collaboration/<int:collaboration_id>/accept", methods=["POST"])
def api_collaboration_accept(collaboration_id):
    row, _ = own_collaboration(collaboration_id)
    if row["invitee_id"] != g.user.id or not storage.accept_collaboration(collaboration_id, g.user.id):
        raise DocumentError("There is no invitation here for you to accept", 400)
    return jsonify({"ok": True})


@app.route("/api/collaboration/<int:collaboration_id>/access", methods=["PUT"])
def api_collaboration_access(collaboration_id):
    """Sets which of the user's own objects the collaborator can see/edit:
    {"cause": {"<id>": "viewer" | "creator" | "editor", ...}, "case": {...}, ...}. Each
    kind given is replaced wholesale; a kind left out is untouched."""
    _, other_id = own_collaboration(collaboration_id, confirmed=True)
    body = request.get_json(silent=True) or {}
    grants = {}
    for kind in storage.SHARE_KINDS:
        if kind not in body:
            continue
        wanted = body[kind]
        if not isinstance(wanted, dict) or any(
            not isinstance(oid, str) or role not in storage.share_roles(kind) for oid, role in wanted.items()
        ):
            raise DocumentError(f"Invalid access list for {kind}", 400)
        grants[kind] = wanted
    storage.set_shared_objects(g.user.id, other_id, grants)
    return jsonify({"shared_by_me": storage.list_shared_objects(g.user.id, other_id)})


# ---------------------------------------------------------------------------
# Admin invitations: a site admin with edit access to another user's object
# invites someone to it on the owner's behalf. The owner approves, and the
# invitee accepts the owner's collaboration, before any access is given -- see
# db/migrations/075_admin_invitations.sql.
# ---------------------------------------------------------------------------

def can_invite_for_owner(kind, object_id):
    """A signed-in site admin who has edit access to the object but doesn't own it (an owner shares it directly)."""
    if g.user.is_guest or not g.user.is_admin:
        return False
    owner_id = storage.object_owner(kind, object_id)
    return owner_id is not None and owner_id != g.user.id


def invite_workspace():
    """What the Collaborations page needs while the user works in a collaborator's account, else None:
    {"owner_id", "owner", "items", "collaborators"}. The last two are None unless the user is an admin: the owner's
    objects they can share (see shareable_items_of), and the owner's other collaborators with what each can reach
    among those."""
    owner_id = viewing_owner_id()
    if owner_id is None:
        return None
    items = collaborators = None
    if g.user.is_admin:
        items = shareable_items_of(owner_id)
        editable = {(i["kind"], i["id"]) for i in items}
        collaborators = [
            {"id": c["other_id"], "email": c["email"],
             "shared": {kind: [o for o in objects if (kind, o["id"]) in editable]
                        for kind, objects in storage.list_shared_objects(owner_id, c["other_id"]).items()}}
            for c in storage.list_collaborations(owner_id)
            if c["status"] == "confirmed" and c["other_id"] != g.user.id
        ]
    return {"owner_id": owner_id, "owner": storage.user_names([owner_id]).get(owner_id, ""), "items": items,
            "collaborators": collaborators}


def admin_grantable_roles(kind, role):
    """The roles an admin holding `role` on another owner's object may give others on it -- never more than their
    own: all of them with edit access; view, or view and create, on a cause they can only view and create in."""
    if role == "editor":
        return storage.share_roles(kind)
    if role == "creator" and kind == "cause":
        return ("viewer", "creator")
    return ()


def shareable_items_of(owner_id):
    """The owner's objects the user, as an admin, can share: [{"kind", "id", "title", "roles"}]."""
    return [{"kind": kind, "id": o["id"], "title": o["title"], "roles": admin_grantable_roles(kind, o["role"])}
            for kind, objects in storage.list_shared_objects(owner_id, g.user.id).items()
            for o in objects if admin_grantable_roles(kind, o["role"])]


@app.route("/api/workspace/<int:owner_id>/collaborator/<int:user_id>/access", methods=["PUT"])
def api_workspace_access(owner_id, user_id):
    """An admin changes what one of the owner's collaborators can do with the owner's objects the admin can share:
    {"cause": {"<id>": "viewer" | "creator" | "editor" | "" (none)}, ...}, naming only what changes. It applies at
    once; the owner is emailed."""
    if not g.user.is_admin or not any(a["id"] == owner_id for a in collaborator_accounts()):
        raise DocumentError("Only an admin can change another owner's collaborations", 403)
    collaboration = storage.find_collaboration(owner_id, user_id)
    if user_id == g.user.id or collaboration is None or collaboration["status"] != "confirmed":
        raise DocumentError("No such collaborator", 404)
    body = request.get_json(silent=True) or {}
    items = {(i["kind"], i["id"]): i for i in shareable_items_of(owner_id)}
    held = {(kind, o["id"]): o["direct"] for kind, objects in storage.list_shared_objects(owner_id, user_id).items()
            for o in objects}
    changes = {}
    for kind, wanted in body.items():
        if kind not in storage.SHARE_KINDS or not isinstance(wanted, dict):
            raise DocumentError("Invalid access list", 400)
        for object_id, role in wanted.items():
            item = items.get((kind, object_id))
            if item is None:
                raise DocumentError("You can only change access to items you can share", 403)
            if role != "" and role not in storage.share_roles(kind):
                raise DocumentError("Invalid role for this kind of object", 400)
            current = held.get((kind, object_id))
            if any(r and r not in item["roles"] for r in (role, current)):  # nor take away more than they could give
                raise DocumentError("You can't give or change more access than you have yourself", 403)
        changes[kind] = wanted
    done = storage.change_access(owner_id, user_id, changes)
    if done:
        names = {"": "no access", "viewer": "view", "creator": "view and create", "editor": "edit"}
        listed = "; ".join(f"the {ACCESS_LABELS[kind]} \u201c{items[kind, object_id]['title']}\u201d: {names[old]} \u2192 {names[new]}"
                           for kind, object_id, old, new in done)
        _, site_name, _ = mailer.site_for_host(request.host)
        mail_about_invitation(
            storage.user_email(owner_id), f"An admin changed access to your items on {site_name}",
            f"{g.user.email} (an admin) changed what {storage.user_email(user_id)} can do with your items: {listed}.",
            "Review your collaborators", "These changes are already in effect. You can undo them on your "
            "Collaborations page.", bucket="change", limit=APPROVAL_MAILS_PER_HOUR,
        )
    return jsonify({"changed": len(done)})




def mail_about_invitation(to_email, subject, message, button, footer, path=None,
                          bucket="invite", limit=auth.MAIL_LIMIT_PER_ADDRESS):
    """An email pointing at `path` (else the Collaborations page), capped per address like other invitations."""
    if storage.record_signup_attempt(f"mail:{bucket}:{to_email.lower()}", limit, auth.MAIL_LIMIT_WINDOW_SECONDS):
        mailer.send_action_email(request.host, to_email, subject, message, button,
                                 mailer.base_url(request.host) + (path or url_for("collaborations_view")), footer)


@app.route("/api/admin-invitations/<kind>/<object_id>", methods=["GET", "POST"])
def api_admin_invitations(kind, object_id):
    kind = key_kind(kind)
    # A cause the admin can only view and create in can be shared that far; anything else takes edit access.
    roles = ()
    if g.user.is_admin and kind == "cause" and storage.get_role(g.user.id, kind, object_id) == "creator":
        roles = admin_grantable_roles(kind, "creator")
    else:
        require_key_manager(kind, object_id)  # edit access
        if can_invite_for_owner(kind, object_id):
            roles = storage.share_roles(kind)
    if not roles:
        raise DocumentError("Only an admin with access to share this can invite people on the owner's behalf", 403)
    if request.method == "GET":
        return jsonify({"invitations": storage.list_invitations_made(g.user.id, kind, object_id),
                        "roles": roles})

    body = request.get_json(silent=True) or {}
    email = auth.normalize_email(body.get("email"))
    role = body.get("role")
    if role not in roles:
        raise DocumentError("Invalid role for this kind of object", 400)
    if not auth.EMAIL_RE.match(email) or len(email) > auth.EMAIL_MAX_CHARS:
        raise DocumentError("Please enter a valid email address.", 400)
    invitee = storage.get_user_by_email(email)
    if invitee is None:
        raise DocumentError("That email address is not currently associated with a user of this website.", 404)
    owner_id = storage.object_owner(kind, object_id)
    if invitee["id"] == g.user.id:
        raise DocumentError("You can't invite yourself.", 400)
    if invitee["id"] == owner_id:
        raise DocumentError("That is the owner.", 400)
    current = storage.get_role(invitee["id"], kind, object_id)
    if current is not None and ROLE_RANK[current] >= ROLE_RANK[role]:
        raise DocumentError("That person already has this access or more.", 409)
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + APPROVAL_LINK_LIFETIME
    if storage.create_admin_invitation(owner_id, invitee["id"], g.user.id, kind, object_id, role,
                                       approval_token_hash(token), expires) is None:
        raise DocumentError("That person already has an invitation waiting for this.", 409)

    what = f"the {ACCESS_LABELS[kind]} \u201c{storage.object_title(kind, object_id)}\u201d"
    _, site_name, _ = mailer.site_for_host(request.host)
    mail_about_invitation(
        storage.user_email(owner_id), f"Approve an invitation on {site_name}?",
        f"{g.user.email} (an admin) wants to invite {invitee['email']}, on your behalf, to {what} "
        f"with permission to {ADMIN_ROLE_PHRASES[role]}. Nothing is shared unless you approve.",
        "Review the invitation",
        f"The button works without signing in, once, for {APPROVAL_LINK_LIFETIME.days} days. Anyone who has it can "
        "answer for you, so don't forward this email. You can also answer on your Collaborations page.",
        url_for("invitation_approval", token=token),
        # Its own allowance: each invitation has its own link, and only admins cause these.
        bucket="approve", limit=APPROVAL_MAILS_PER_HOUR,
    )
    return jsonify({"ok": True}), 201


def own_admin_invitation(invitation_id, *parties):
    """The invitation, provided the user is one of `parties` ("owner_id", "proposer_id") to it (else a 404)."""
    row = storage.get_admin_invitation(invitation_id)
    if row is None or g.user.id not in [row[p] for p in parties]:
        raise DocumentError("No such invitation", 404)
    return row


@app.route("/api/admin-invitation/<int:invitation_id>", methods=["DELETE"])
def api_admin_invitation_item(invitation_id):
    """The owner declines an invitation, or the admin who made it withdraws it."""
    row = own_admin_invitation(invitation_id, "owner_id", "proposer_id")
    status = "declined" if row["owner_id"] == g.user.id else "cancelled"
    if not storage.close_admin_invitation(invitation_id, status):
        raise DocumentError("That invitation is no longer open", 409)
    return jsonify({"ok": True})


@app.route("/api/admin-invitation/<int:invitation_id>/approve", methods=["POST"])
def api_admin_invitation_approve(invitation_id):
    row = own_admin_invitation(invitation_id, "owner_id")
    result = approve_invitation(row)
    if result is None:
        raise DocumentError("That invitation is no longer open", 409)
    return jsonify({"result": result})


def approve_invitation(row):
    """Approves for the invitation's owner; "granted", "invited" (the invitee has been emailed to accept) or None if it
    can't be approved any more."""
    owner_id = row["owner_id"]
    if storage.object_owner(row["kind"], row["object_id"]) != owner_id:
        return None
    result = storage.approve_admin_invitation(row["id"], owner_id)
    if result == "invited":
        owner_email = storage.user_email(owner_id)
        _, site_name, _ = mailer.site_for_host(request.host)
        mail_about_invitation(
            storage.user_email(row["invitee_id"]), f"{owner_email} invited you to collaborate on {site_name}",
            f"{owner_email} has invited you to collaborate on {site_name}. Sign in to accept or decline the invitation.",
            "View the invitation", "If you don't know this person, you can ignore this email.",
        )
    return result


@app.route("/approve-invitation/<token>", methods=["GET", "POST"])
def invitation_approval(token):
    """The owner's emailed link: no sign-in, the token is the proof. Opening it only shows the invitation (a mail
    scanner following the link decides nothing); the buttons POST the answer."""
    _, site_name, _ = mailer.site_for_host(request.host)

    def message(title, text, status=200):
        return render_template("auth_message.html", site_name=site_name, title=title, message=text,
                               link_url=url_for("collaborations_view"), link_text="Sign in to review"), status

    invalid = ("Link not valid", "This link has expired, was already used, or the invitation is no longer open.", 400)
    row = storage.get_admin_invitation_by_token(approval_token_hash(token))
    if row is None or storage.object_owner(row["kind"], row["object_id"]) != row["owner_id"]:
        return message(*invalid)
    if request.method == "GET":
        return render_template("invitation_approval.html", site_name=site_name,
                               invitation=storage.describe_admin_invitation(row), noun=ACCESS_LABELS[row["kind"]],
                               permission=ADMIN_ROLE_PHRASES[row["role"]])
    decision = request.form.get("decision")
    if decision == "decline":
        if not storage.close_admin_invitation(row["id"], "declined"):
            return message(*invalid)
        return message("Invitation declined", "Nothing has been shared.")
    if decision != "approve":
        return message(*invalid)
    result = approve_invitation(row)
    if result is None:
        return message(*invalid)
    return message("Invitation approved", "Access has been given." if result == "granted"
                   else "They have been emailed, and get access once they accept.")


# ---------------------------------------------------------------------------
# Secret keys: the owner of a cause, case, allegation, report or document
# shares it with anyone holding one of its keys (see
# db/migrations/018_secret_keys.sql and auth.unlock). Deleting a key
# unshares; switching it off suspends it.
# ---------------------------------------------------------------------------

# kind -> (page path, query parameter) of the URL a key opens
KEY_PAGE_URLS = {
    "cause": ("cases_view", "cause"),
    "case": ("cases_view", "case"),
    "allegation": ("allegations_view", "allegation"),
    "report": ("documents_view", "report"),
    "source": ("page_view", "doc"),
}


def key_kind(raw):
    if raw not in storage.SHARE_KINDS:
        raise DocumentError(f"Invalid kind: {raw!r}", 400)
    return raw


def require_key_manager(kind, object_id):
    """Only a signed-in user -- the owner, or a collaborator with edit access -- may see, create or delete an
    object's secret keys; someone who got in with a key (a guest) may not, even with edit access."""
    if g.user.is_guest:
        raise DocumentError("You don't have permission to share this", 403)
    if kind == "allegation":
        allegation = storage.get_allegation(object_id)
        if allegation is None:
            raise_no_access(kind, object_id, f"No allegation with id {object_id!r}")
        require_allegation_role(allegation, "editor")
    else:
        require_role(kind, object_id, "editor")


@app.route("/api/keys/<kind>/<object_id>", methods=["GET", "POST"])
def api_object_keys(kind, object_id):
    kind = key_kind(kind)
    require_key_manager(kind, object_id)
    if request.method == "GET":
        endpoint, param = KEY_PAGE_URLS[kind]
        url = url_for(endpoint, _external=True, **{param: object_id})
        keys = [{**k, "url": url, "edit_reports": [c["id"] for c in storage.get_key_children(kind, k["id"])]}
                for k in storage.list_object_keys(kind, object_id)]
        return jsonify({"keys": keys, "editable_reports": editable_reports_under(kind, object_id),
                        "can_invite": can_invite_for_owner(kind, object_id)})

    body = request.get_json(silent=True) or {}
    if body.get("permission") not in storage.key_permissions(kind):
        raise DocumentError("Invalid permission for this kind of object", 400)
    reports = checked_key_reports(kind, object_id, body.get("edit_reports"))
    created = storage.create_key(g.user.id, kind, object_id, body["permission"])
    if reports:
        storage.set_key_children(kind, created["id"], [("report", r) for r in reports])
    return jsonify({"ok": True}), 201


def editable_reports_under(kind, object_id):
    """{"id", "name"} of the reports beneath a cause, case or allegation that
    the user may let a link on it edit (they must be able to edit them
    themselves), by name."""
    reach = storage.key_reach(kind, object_id)
    items = [{"id": r["id"], "name": r["name"] or r["id"]} for r in storage.list_reports(g.user.id)
             if r["id"] in reach and ROLE_RANK[r["role"]] >= ROLE_RANK["editor"]]
    items.sort(key=lambda r: r["name"].lower())
    return items


def checked_key_reports(kind, object_id, raw):
    """The report ids a link may be given edit access to: reports beneath its
    object that the user can edit. Their linked documents come with them."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
        raise DocumentError("edit_reports must be a list of report ids", 400)
    allowed = {r["id"] for r in editable_reports_under(kind, object_id)}
    if any(r not in allowed for r in raw):
        raise DocumentError("A link can only allow editing reports beneath it that you can edit", 400)
    return list(dict.fromkeys(raw))


@app.route("/api/key/<kind>/<int:key_id>/reports", methods=["PUT"])
def api_object_key_reports(kind, key_id):
    """Replaces the list of reports (beyond what its permission gives) that a link lets its holders edit."""
    kind = key_kind(kind)
    object_id = storage.get_key_object(kind, key_id)
    if object_id is None:
        raise DocumentError("No such key", 404)
    require_key_manager(kind, object_id)
    reports = checked_key_reports(kind, object_id, (request.get_json(silent=True) or {}).get("edit_reports"))
    storage.set_key_children(kind, key_id, [("report", r) for r in reports])
    return jsonify({"edit_reports": reports})


@app.route("/api/key/<kind>/<int:key_id>", methods=["DELETE"])
def api_object_key_item(kind, key_id):
    kind = key_kind(kind)
    object_id = storage.get_key_object(kind, key_id)
    if object_id is None:
        raise DocumentError("No such key", 404)
    require_key_manager(kind, object_id)
    storage.delete_key_by_id(kind, key_id)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# API: document upload
# ---------------------------------------------------------------------------

class _MultipartFile:
    """Incrementally parses a multipart/form-data request body from the socket and exposes the
    `file` part as (filename, chunk iterator), so an upload is never held whole in memory or spooled
    to disk: each chunk can be encrypted and written as it arrives."""

    READ = 64 * 1024

    def __init__(self, req):
        from werkzeug.sansio.multipart import MultipartDecoder
        boundary = req.mimetype_params.get("boundary")
        if req.mimetype != "multipart/form-data" or not boundary:
            raise DocumentError("No file uploaded (expected multipart field 'file')", 400)
        self._stream = req.stream
        self._decoder = MultipartDecoder(boundary.encode("ascii", "ignore"), max_form_memory_size=1024 * 1024)
        self._done = False

    def _events(self):
        from werkzeug.sansio.multipart import NeedData
        while True:
            event = self._decoder.next_event()
            if isinstance(event, NeedData):
                if self._done:
                    raise DocumentError("Malformed upload", 400)
                data = self._stream.read(self.READ)
                self._decoder.receive_data(data or None)
                self._done = not data
                continue
            yield event

    def find_file(self, field="file"):
        """Advance to the named file part; returns (filename, chunks) or (None, None)."""
        from werkzeug.sansio.multipart import Data, Epilogue, File
        events = self._events()
        for event in events:
            if isinstance(event, Epilogue):
                return None, None
            if isinstance(event, File) and event.name == field:
                def chunks():
                    for e in events:
                        if isinstance(e, Data):
                            if e.data:
                                yield e.data
                            if not e.more_data:
                                return
                        else:
                            raise DocumentError("Malformed upload", 400)
                return event.filename, chunks()
        return None, None


def _check_pdf_stream(f):
    """Raises DocumentError unless the seekable file object holds a readable PDF with pages. Reads
    only what it needs (the header, the cross-reference data and the page tree)."""
    from pypdf import PdfReader
    f.seek(0)
    if b"%PDF-" not in f.read(1024):
        raise DocumentError("File is not a valid PDF", 400)
    try:
        count = len(PdfReader(f, strict=False).pages)
    except Exception as exc:
        raise DocumentError(f"File is not a valid PDF: {exc}", 400) from exc
    if count == 0:
        raise DocumentError("PDF has no pages", 400)


_office_lock = threading.Lock()  # one conversion at a time: each can take a few hundred MB


def _office_to_pdf(chunks, ext):
    """The PDF for an uploaded Word or Excel file, as an iterator of pieces; the file is piped to the converter as it
    arrives (see office_convert.convert)."""
    if not _office_lock.acquire(blocking=False):
        raise DocumentError("Another Word or Excel file is being converted. Try again in a minute.", 503)
    try:
        yield from office_convert.convert(chunks, ext)
    except office_convert.ConversionError as exc:
        raise DocumentError(str(exc), 400) from exc
    finally:
        _office_lock.release()


@app.route("/api/documents/upload", methods=["POST"])
def api_upload_document():
    # Deliberately not request.files: that would hold the whole upload in memory. The body is read
    # from the socket in small pieces and encrypted straight into storage (see _MultipartFile).
    filename, chunks = _MultipartFile(request).find_file("file")
    if not filename:
        raise DocumentError("No file uploaded (expected multipart field 'file')", 400)

    ext = Path(filename).suffix.lower()
    norm_type = UPLOAD_EXTENSIONS.get(ext)
    if norm_type is None:
        if ext == ".doc":
            raise DocumentError("Old-style .doc files can't be converted. Save it as .docx or PDF and upload that.", 400)
        raise DocumentError(f"Unsupported file type {ext!r}. Upload a PDF, Word (.docx) or Excel (.xlsx, .xls) file.", 400)

    title = Path(filename).stem.strip()[:200]
    doc_id = new_object_id()
    converted = ext in office_convert.EXTENSIONS
    if converted:
        # Stored as the PDF made from it; the Word or Excel file itself is not kept.
        chunks = _office_to_pdf(chunks, ext)
        ext = ".pdf"

    link = default_cause_link()
    owner_id, editor_id = g.user.id, None
    if viewing_owner_id() is not None:
        # Uploaded into the collaborator's workspace: they own it; the uploader keeps editing it.
        owner_id, editor_id = viewing_owner_id(), g.user.id
    storage.create_document_streaming(
        doc_id, ext.lstrip("."), chunks, owner_id=owner_id, link=link, validate=_check_pdf_stream, editor_id=editor_id,
        title=title,
    )
    if converted:
        storage.set_document_description(
            doc_id, f"Converted from {Path(filename).name}. Layout can differ from the original."[:500])

    return jsonify({"id": doc_id, "type": norm_type, "filename": f"{doc_id}{ext}"})


# ---------------------------------------------------------------------------
# API: document info / rendering
# ---------------------------------------------------------------------------

@app.route("/api/doc/<doc_id>/info")
def api_doc_info(doc_id):
    f, _ = _open_pdf(doc_id, request.args.get("type", "pdf"))
    log_activity("view", "source", doc_id)
    sizes = None
    try:
        sizes = _pdfium_page_sizes(f)
    except Exception:
        app.logger.warning("PDFium could not read %s; falling back to PyMuPDF", doc_id, exc_info=True)
    finally:
        f.close()
    if sizes is None:
        pdf_bytes, _ = _get_pdf_bytes(doc_id, request.args.get("type", "pdf"))
        with fitz.open(stream=pdf_bytes, filetype="pdf") as d:
            sizes = [(p.rect.width, p.rect.height) for p in d]
    pages = [{"width": w, "height": h} for w, h in sizes]
    return jsonify({"page_count": len(pages), "pages": pages})


@app.route("/api/doc/<doc_id>/title", methods=["POST"])
def api_doc_title(doc_id):
    check_doc_id(doc_id)
    require_role("source", doc_id, "editor")
    if storage.get_document_type(doc_id) is None:
        raise DocumentError(f"No document with id {doc_id!r}", 404)

    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "").strip()[:200] or doc_id
    storage.set_document_title(doc_id, title)
    log_activity("save", "source", doc_id, "Title")
    return jsonify({"title": title})


@app.route("/api/doc/<doc_id>/description", methods=["POST"])
def api_doc_description(doc_id):
    check_doc_id(doc_id)
    require_role("source", doc_id, "editor")
    if storage.get_document_type(doc_id) is None:
        raise DocumentError(f"No document with id {doc_id!r}", 404)

    body = request.get_json(silent=True) or {}
    description = " ".join(str(body.get("description") or "").split())[:500]
    storage.set_document_description(doc_id, description)
    log_activity("save", "source", doc_id, "Description")
    return jsonify({"description": description})


@app.route("/api/doc/<doc_id>/transfer-ownership", methods=["POST"])
def api_transfer_document_ownership(doc_id):
    """Hands a document the user owns over to the owner of the workspace (cause) it sits in. One way only."""
    check_doc_id(doc_id)
    require_role("source", doc_id, "owner")
    if g.user.is_guest:
        raise DocumentError("You don't have permission to transfer this document", 403)
    targets = [u for u in storage.document_cause_owner_ids(doc_id) if u != g.user.id]
    if not targets:
        raise DocumentError("This document is already in your own workspace", 400)
    storage.transfer_document_ownership(doc_id, g.user.id, targets[0])
    log_activity("save", "source", doc_id, "Ownership transferred to the workspace owner")
    return jsonify({"ok": True})


@app.route("/api/document/<doc_id>", methods=["DELETE"])
def api_delete_document(doc_id):
    """The document's owner may delete it, and so may whoever created it, while they still have access to it."""
    check_doc_id(doc_id)
    if require_role("source", doc_id) != "owner" and storage.get_document_creator(doc_id) != g.user.id:
        raise DocumentError("You don't have permission to delete this document", 403)
    if storage.get_document_type(doc_id) is None:
        raise DocumentError(f"No document with id {doc_id!r}", 404)
    _refuse_during_ocr(doc_id)

    storage.delete_document(doc_id)
    _pdfium_forget(doc_id)
    _page_png_cache_forget(doc_id)
    return jsonify({"ok": True})


def _split_response(split):
    """What the splitter strip needs to know about a document's split job (None: never split)."""
    if split is None:
        return {"state": "none"}
    plan = split["plan"]
    return {
        "state": split["status"],  # building | committed | done
        "documents": [{"id": s["id"], "title": s["title"], "start": s["start"], "end": s["end"],
                       "url": url_for("page_view", doc=s["id"], type="pdf", page=1)} for s in plan["segments"]],
        "interrupted": split["status"] != "done" and not splitter.is_running(split["id"]),
    }


@app.route("/api/doc/<doc_id>/split", methods=["GET", "POST"])
def api_doc_split(doc_id):
    """GET: the document's split job, if any (also restarts one that was cut short). POST {"points": [page, ...]}:
    splits the document -- each point is the first page of a new document, page 1 being the first implicitly. The
    document is locked from the moment this returns until the split is done; poll GET to see it finish."""
    check_doc_id(doc_id)
    if request.method == "GET":
        require_role("source", doc_id, "viewer")
        split = storage.get_document_split(doc_id)
        if split is not None and split["status"] != "done" and not splitter.is_running(split["id"]):
            splitter.start(split["id"])  # cut short by a restart and not resumed yet
        return jsonify(_split_response(split))

    require_role("source", doc_id, "owner")  # it rewrites other people's reports and annexures too
    if g.user.is_guest:
        raise DocumentError("You don't have permission to split this document", 403)
    body = request.get_json(silent=True) or {}
    points = body.get("points")
    if not isinstance(points, list):
        raise DocumentError("Body must contain a 'points' list of page numbers", 400)
    _refuse_during_ocr(doc_id)
    page_count, _ = _page_count(doc_id, request.args.get("type", "pdf"))
    try:
        split = storage.begin_split(doc_id, points, page_count, g.user.id)
    except storage.SplitError as exc:
        raise DocumentError(str(exc), 400) from exc
    log_activity("save", "source", doc_id, f"Split into {len(split['plan']['segments'])} documents")
    splitter.start(split["id"])
    response = jsonify(_split_response(split))
    response.status_code = 202
    return response


def _forget_cached_pdf(doc_id):
    _pdfium_forget(doc_id)
    _page_png_cache_forget(doc_id)


def _refuse_during_ocr(doc_id):
    if ocr_job.is_running(doc_id):
        raise DocumentError("This document is being OCR'd. Try again when that is done.", 409)


_text_pages_cache = collections.OrderedDict()  # (doc_id, rev) -> 0-based pages with no text
_TEXT_PAGES_CACHE_MAX = 200


def _pre_ocr_pages_without_text(doc_id):
    """As _pages_without_text()[0], for the pre-OCR original."""
    import pypdfium2 as pdfium
    missing = []
    with storage.open_pre_ocr_original(doc_id) as f, _pdfium_lock:
        doc = pdfium.PdfDocument(f)
        try:
            for i in range(len(doc)):
                page = doc[i]
                textpage = page.get_textpage()
                if not textpage.count_chars():
                    missing.append(i)
                textpage.close()
                page.close()
        finally:
            doc.close()
    return missing


def _pages_without_text(doc_id):
    """(0-based pages with no text, page count), reading the document a page at a time."""
    key = (doc_id, storage.get_document_rev(doc_id))
    found = _text_pages_cache.get(key)
    if found is None:
        with _pdfium_lock:
            doc = _pdfium_cached_doc(doc_id)
            missing, count = [], len(doc)
        for i in range(count):
            with _pdfium_lock:  # a page at a time, so that pages can still be drawn meanwhile
                page = _pdfium_cached_doc(doc_id)[i]
                textpage = page.get_textpage()
                if not textpage.count_chars():
                    missing.append(i)
                textpage.close()
                page.close()
        found = _text_pages_cache[key] = (missing, count)
        while len(_text_pages_cache) > _TEXT_PAGES_CACHE_MAX:
            _text_pages_cache.popitem(last=False)
    return found


def _black_out_for_ocr(doc_id, pdf):
    """Removes from the pikepdf document `pdf` what is under the document's blackouts, and draws them, before it
    is sent to be read. Returns False if there are none."""
    any_blackout = False
    for key, raw in storage.get_all_annotations(doc_id).items():
        if not key.isdigit() or not 1 <= int(key) <= len(pdf.pages):
            continue
        blackouts = annexure_annotations_to_draw(raw, "blackouts")
        if not blackouts:
            continue
        one = pikepdf.new()
        one.pages.append(pdf.pages[int(key) - 1])
        buf = io.BytesIO()
        one.save(buf)
        one.close()
        with fitz.open(stream=buf.getvalue(), filetype="pdf") as d:
            page = d[0]
            rotation = page.rotation
            page.set_rotation(0)
            shown = _on_unrotated_page(blackouts, rotation) if rotation else blackouts
            redact_under_blackouts(page, shown, page.rect)
            for a in shown:
                page.draw_rect(fitz.Rect(a["x"] * page.rect.width, a["y"] * page.rect.height,
                                         (a["x"] + a["w"]) * page.rect.width, (a["y"] + a["h"]) * page.rect.height),
                               color=None, fill=(0, 0, 0))
            page.set_rotation(rotation)
            done = d.tobytes(garbage=3, deflate=True)
        new = pikepdf.open(io.BytesIO(done))
        pdf.pages.insert(int(key) - 1, new.pages[0])
        del pdf.pages[int(key)]
        any_blackout = True
    if any_blackout:
        splitter.drop_page_references(pdf)
    return any_blackout


def _text_kind(doc_id):
    """'text', 'image' or 'mixed': whether all, none or some of the PDF's pages have text. It is read from its own
    open file, not the page cache, so listing many documents doesn't push out the one being viewed."""
    import pypdfium2 as pdfium
    with storage.open_document_pdf(doc_id) as f:
        with _pdfium_lock:
            doc = pdfium.PdfDocument(f)
            count = len(doc)
        try:
            seen = set()
            for i in range(count):
                with _pdfium_lock:  # a page at a time, so that pages can still be drawn meanwhile
                    page = doc[i]
                    textpage = page.get_textpage()
                    seen.add(textpage.count_chars() > 0)
                    textpage.close()
                    page.close()
                if len(seen) == 2:
                    return "mixed"
        finally:
            with _pdfium_lock:
                doc.close()
    return "text" if seen == {True} else "image"


@app.route("/api/doc/<doc_id>/text-kind")
def api_doc_text_kind(doc_id):
    """For the documents page, which asks for one document at a time where this isn't recorded yet."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"), "viewer")
    rev = storage.get_document_rev(doc_id)
    kind = _text_kind(doc_id)
    storage.set_document_text_kind(doc_id, kind, rev)
    return jsonify({"kind": kind})


@app.route("/api/doc/<doc_id>/ocr", methods=["GET", "POST"])
def api_doc_ocr(doc_id):
    """GET: whether the document has text, which of its pages have none, and how an OCR job is going. POST (owner or
    editor, not through a Share link): makes it searchable. Those pages are read by the OCR service, from a copy with blacked-out parts removed, and
    the document is replaced by one with the text added as an invisible layer; the old file is kept."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"), "viewer" if request.method == "GET" else "editor")
    if request.method == "GET":
        job = ocr_job.status(doc_id) or {"state": None}
        missing, count = _pages_without_text(doc_id)
        redo = storage.may_redo_ocr(doc_id)
        return jsonify({**job, "missing": len(missing), "pages": count, "has_text": len(missing) < count, "redo": redo,
                        "done_before": not redo and storage.has_pre_ocr_original(doc_id)})
    if g.user.is_guest:
        raise DocumentError("You don't have permission to OCR this document", 403)
    require_ai_user()
    if storage.is_document_splitting(doc_id):
        raise DocumentError("This document is being split.", 409)
    engine = ocr.get_engine()
    if not engine.available():
        raise DocumentError("OCR isn't set up on this server", 503)
    redo = storage.may_redo_ocr(doc_id)
    if not redo and storage.has_pre_ocr_original(doc_id):
        raise DocumentError("This document has already been OCR'd", 409)
    missing = _pre_ocr_pages_without_text(doc_id) if redo else _pages_without_text(doc_id)[0]
    if not missing:
        raise DocumentError("Every page of this document already has text", 400)
    try:
        ocr_job.start(doc_id, engine, missing, _black_out_for_ocr, _heavy_lock, _pdfium_lock, _forget_cached_pdf, redo)
    except ocr_job.Busy as exc:
        raise DocumentError(str(exc), 409) from exc
    log_activity("save", "source", doc_id, f"Sent to {engine.label} for OCR")
    response = jsonify(ocr_job.status(doc_id))
    response.status_code = 202
    return response


def _lines_into_blocks(runs):
    """Blocks for text that came without any: lines running the same way that overlap along the line and are less
    than a line apart are put together. Approximate, especially for forms and tables."""
    block_of = list(range(len(runs)))

    def find(i):
        while block_of[i] != i:
            block_of[i] = block_of[block_of[i]]
            i = block_of[i]
        return i

    for i, a in enumerate(runs):
        for j in range(i):
            b = runs[j]
            if a["rot"] != b["rot"]:
                continue
            along, size, across, thick = ("y", "h", "x", "w") if a["rot"] % 180 else ("x", "w", "y", "h")
            overlaps = a[along] < b[along] + b[size] and b[along] < a[along] + a[size]
            gap = max(a[across] - b[across] - b[thick], b[across] - a[across] - a[thick])
            if overlaps and gap < 0.8 * min(a[thick], b[thick]):
                block_of[find(i)] = find(j)
    groups = {}
    for i, run in enumerate(runs):
        groups.setdefault(find(i), []).append(run)
    blocks = []
    for lines in groups.values():
        x0, y0 = min(r["x"] for r in lines), min(r["y"] for r in lines)
        x1, y1 = max(r["x"] + r["w"] for r in lines), max(r["y"] + r["h"] for r in lines)
        rot = lines[0]["rot"]
        order = {0: lambda r: (r["y"], r["x"]), 90: lambda r: (-r["x"], r["y"]),
                 180: lambda r: (-r["y"], -r["x"]), 270: lambda r: (r["x"], -r["y"])}[rot]
        blocks.append({"text": "\n".join(r["t"] for r in sorted(lines, key=order)), "kind": "",
                       "x": x0, "y": y0, "w": round(x1 - x0, 5), "h": round(y1 - y0, 5)})
    return sorted(blocks, key=lambda b: (b["y"], b["x"]))


def _turned_blocks(page_blocks, rotation_now):
    """OCR blocks (read when the page's rotation was page_blocks["rotation"]) on the page as it is turned now."""
    turn = (rotation_now - page_blocks["rotation"]) % 360
    out = []
    for b in page_blocks["blocks"]:
        x0, y0, x1, y1 = b["x0"], b["y0"], b["x1"], b["y1"]
        if turn == 90:
            x0, y0, x1, y1 = 1 - y1, x0, 1 - y0, x1
        elif turn == 180:
            x0, y0, x1, y1 = 1 - x1, 1 - y1, 1 - x0, 1 - y0
        elif turn == 270:
            x0, y0, x1, y1 = y0, 1 - x1, y1, 1 - x0
        out.append({"text": b["text"], "kind": b["kind"], "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0})
    return out


@app.route("/api/doc/<doc_id>/blocks/<int:page>")
def api_page_blocks(doc_id, page):
    """A page's text as blocks: the ones OCR read if it has them, otherwise its lines grouped. A Share-link
    visitor to a page with blackouts gets the grouped lines, which leave out what is under them."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"))
    hidden = []
    if g.user.is_guest:
        hidden = annexure_annotations_to_draw(storage.get_page_annotations(doc_id, page), "blackouts")
    stored = None if hidden else storage.get_ocr_blocks(doc_id).get(str(page - 1))
    if stored:
        with _pdfium_lock:
            doc = _pdfium_cached_doc(doc_id)
            if not 1 <= page <= len(doc):
                raise DocumentError("Page out of range", 404)
            pg = doc[page - 1]
            rotation = pg.get_rotation()
            pg.close()
        blocks = _turned_blocks(stored, rotation)
    else:
        runs = _pdfium_page_text(doc_id, page, hidden)
        if runs is None:
            raise DocumentError("Page out of range", 404)
        blocks = _lines_into_blocks(runs)
    resp = jsonify(blocks)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


_search_cache = collections.OrderedDict()  # (doc_id, rev) -> each page's text runs
_SEARCH_CACHE_MAX = 2
_SEARCH_MAX_HITS = 500


def _document_runs(doc_id):
    """Each page's text runs (see _pdfium_page_text). For a Share-link visitor, without what is blacked out."""
    guest = g.user.is_guest
    key = (doc_id, storage.get_document_rev(doc_id))
    if not guest and key in _search_cache:
        _search_cache.move_to_end(key)
        return _search_cache[key]
    _, count = _pages_without_text(doc_id)
    hidden = storage.get_all_annotations(doc_id) if guest else {}
    pages = [_pdfium_page_text(doc_id, n, annexure_annotations_to_draw(hidden.get(str(n), []), "blackouts"))
             for n in range(1, count + 1)]
    if not guest:
        _search_cache[key] = pages
        while len(_search_cache) > _SEARCH_CACHE_MAX:
            _search_cache.popitem(last=False)
    return pages


def _part_of_run(run, start, end):
    """The box of characters start..end of a run, taking its characters to be equally wide."""
    a, b = start / len(run["t"]), end / len(run["t"])
    if run["rot"] in (180, 270):
        a, b = 1 - b, 1 - a
    box = {k: run[k] for k in ("x", "y", "w", "h")}
    pos, size = ("y", "h") if run["rot"] % 180 else ("x", "w")
    box[pos], box[size] = run[pos] + a * run[size], (b - a) * run[size]
    return {k: round(v, 5) for k, v in box.items()}


@app.route("/api/doc/<doc_id>/search")
def api_doc_search(doc_id):
    """Where `q` occurs in the document's text, ignoring case and allowing it to run from one line into the next:
    {"hits": [{"page": n, "boxes": [...]}, ...], "more": whether there were too many to list}."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"))
    words = request.args.get("q", "").split()
    if not words or len(" ".join(words)) > 200:
        return jsonify({"hits": [], "more": False})
    pattern = re.compile(r"\s+".join(map(re.escape, words)), re.IGNORECASE)
    hits = []
    for number, runs in enumerate(_document_runs(doc_id), start=1):
        text, starts = "", []
        for run in runs:
            starts.append(len(text))
            text += run["t"] + " "
        for match in pattern.finditer(text):
            boxes = [_part_of_run(run, max(match.start() - s, 0), min(match.end() - s, len(run["t"])))
                     for run, s in zip(runs, starts) if match.start() < s + len(run["t"]) and match.end() > s]
            hits.append({"page": number, "boxes": boxes})
            if len(hits) >= _SEARCH_MAX_HITS:
                return jsonify({"hits": hits, "more": True})
    return jsonify({"hits": hits, "more": False})


def _render_region_png(f, page, zoom, annotations, clip=None, load_bytes=None, doc_id=None, png_level=6, max_pixels=None):
    """PNG bytes of `page` (or the `clip` region of it) of the PDF in seekable file `f`, with the
    sanitized `annotations` drawn on. Returns None if the page is out of range. If PDFium cannot read the
    file, falls back to PyMuPDF on `load_bytes()` (the whole document in memory) so odd PDFs still work."""
    try:
        got = _pdfium_render_region(f, page, zoom, clip, doc_id=doc_id, max_pixels=max_pixels)
    except Exception:
        app.logger.warning("PDFium could not render page %s; falling back to PyMuPDF", page, exc_info=True)
        return _fitz_render_region(load_bytes(), page, zoom, annotations, clip)
    if got is None:
        return None
    img, origin, page_size, z = got
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=png_level)
    if not annotations:
        return buf.getvalue()
    return _draw_annotations_on_png(buf.getvalue(), img.size, z, annotations, origin, page_size)


def _draw_annotations_on_png(png, size, zoom, annotations, origin, page_size):
    """Burn annotations into an already-rendered page image (or region of one). The image becomes the
    only content of a small PyMuPDF page, laid out so the whole page's rectangle sits at `origin` within
    it, so the existing drawing code (and, for a Share-link visitor, the redaction that wipes the pixels
    under blackouts) runs unchanged without ever loading the document."""
    px_w, px_h = size
    page_rect = fitz.Rect(-origin[0], -origin[1], page_size[0] - origin[0], page_size[1] - origin[1])
    with fitz.open() as d:
        p = d.new_page(width=px_w / zoom, height=px_h / zoom)
        p.insert_image(p.rect, stream=png)
        draw_annotations_on_page(p, annotations, page_rect)
        return p.get_pixmap(matrix=fitz.Matrix(zoom, zoom)).tobytes("png")


def _fitz_render_region(pdf_bytes, page, zoom, annotations, clip):
    """The original whole-document renderer, kept as a fallback for a PDF that PDFium cannot read."""
    with fitz.open(stream=pdf_bytes, filetype="pdf") as d:
        if not (1 <= page <= d.page_count):
            return None
        p = d[page - 1]
        pr = p.rect
        draw_annotations_on_page(p, annotations, pr)
        rect = pr
        if clip is not None:
            x, y, w, h = clip
            rect = fitz.Rect(pr.x0 + x * pr.width, pr.y0 + y * pr.height,
                             pr.x0 + min(x + w, 1.0) * pr.width, pr.y0 + min(y + h, 1.0) * pr.height) & pr
        z = zoom(rect.width) if callable(zoom) else zoom
        return p.get_pixmap(matrix=fitz.Matrix(z, z), clip=rect).tobytes("png")


# Recently rendered page images, in memory only (decrypted pages are never written to disk), so scrolling
# back over a page, or reopening a document, doesn't render it again. Keyed by everything that changes
# the picture (the annotations drawn are part of the key, so editing one never serves a stale image);
# access to the document is checked before the lookup. Small, because the server has little memory.
_PAGE_PNG_CACHE_MAX_BYTES = 48 * 1024 * 1024
_page_png_cache = collections.OrderedDict()
_page_png_cache_bytes = 0
_page_png_cache_lock = threading.Lock()


def _page_png_cache_get(key):
    with _page_png_cache_lock:
        png = _page_png_cache.get(key)
        if png is not None:
            _page_png_cache.move_to_end(key)
        return png


def _page_png_cache_put(key, png):
    global _page_png_cache_bytes
    if len(png) > _PAGE_PNG_CACHE_MAX_BYTES // 4:
        return
    with _page_png_cache_lock:
        old = _page_png_cache.pop(key, None)
        if old is not None:
            _page_png_cache_bytes -= len(old)
        _page_png_cache[key] = png
        _page_png_cache_bytes += len(png)
        while _page_png_cache_bytes > _PAGE_PNG_CACHE_MAX_BYTES:
            _page_png_cache_bytes -= len(_page_png_cache.popitem(last=False)[1])


def _page_png_cache_forget(doc_id):
    global _page_png_cache_bytes
    with _page_png_cache_lock:
        for key in [k for k in _page_png_cache if k[0] == doc_id]:
            _page_png_cache_bytes -= len(_page_png_cache.pop(key))


# Browsers may reuse a page image for this long without asking the server at all; after that they
# revalidate with the ETag (a 304 when unchanged). The cost: losing access to a document, or a guest
# view's blackouts changing, takes up to this long to show in a browser that already has the page.
_RENDER_MAX_AGE = 180 * 24 * 3600  # six months
_RENDER_CACHE_CONTROL = f"private, max-age={_RENDER_MAX_AGE}"
_RENDER_CLIP_MAX_PIXELS = 14_000_000  # the most pixels in one zoomed-in region; the server has little memory


@app.route("/api/doc/<doc_id>/render/<int:page>")
def api_render(doc_id, page):
    raw_type = request.args.get("type", "pdf")
    try:
        dpi = int(request.args.get("dpi", 150))
    except ValueError:
        dpi = 150
    dpi = max(50, min(dpi, 600))
    # `clip=x,y,w,h` (fractions of the page) renders only that region: the viewer asks for the part of a page
    # on screen at a high dpi when zoomed in, rather than a whole page at that dpi.
    clip = None
    if request.args.get("clip"):
        try:
            clip = tuple(float(v) for v in request.args["clip"].split(","))
            if len(clip) != 4 or not all(0.0 <= v <= 1.0 for v in clip) or clip[2] <= 0 or clip[3] <= 0:
                raise ValueError("bad clip")
        except ValueError:
            raise DocumentError("Invalid clip", 400)
    mode = guest_annotation_mode({"1": "all"}.get(request.args.get("annotations"), request.args.get("annotations")))

    # The browser may keep this image on its own (the user's) disk, but only revalidates it: access
    # to the document is checked here on every request, and the ETag covers everything that
    # changes the picture (uploaded PDFs never change, and annotations drawn are part of the key),
    # so an unchanged page costs a 304 instead of a render and a download. The PDF is not opened
    # until after the 304 check, so a 304 never pays for opening (and decrypting) the file.
    _check_pdf_access(doc_id, raw_type)
    annotations = []
    if mode in ("blackouts", "all"):
        annotations = annexure_annotations_to_draw(storage.get_page_annotations(doc_id, page), mode)
    cache_key = (doc_id, page, dpi, json.dumps(annotations, sort_keys=True, default=str), storage.get_document_rev(doc_id))
    if clip:
        cache_key += (clip,)
    etag = hashlib.sha1(repr(cache_key).encode()).hexdigest()
    if etag in request.if_none_match:
        resp = Response(status=304)
        resp.set_etag(etag)
        resp.headers["Cache-Control"] = _RENDER_CACHE_CONTROL
        return resp

    f, _ = _open_pdf(doc_id, raw_type)  # the render itself uses the open-document cache
    try:
        png_bytes = None if clip else _page_png_cache_get(cache_key)
        if png_bytes is None:
            png_bytes = _render_region_png(f, page, dpi / 72, annotations, clip=clip,
                                           load_bytes=lambda: _get_pdf_bytes(doc_id, raw_type)[0],
                                           doc_id=doc_id, png_level=3,
                                           max_pixels=_RENDER_CLIP_MAX_PIXELS if clip else None)
            # Regions are left to the browser's own cache: they are large and would push whole pages out of ours.
            if png_bytes is not None and not clip:
                _page_png_cache_put(cache_key, png_bytes)
    finally:
        f.close()
    if png_bytes is None:
        raise DocumentError("Page out of range", 404)

    resp = Response(png_bytes, mimetype="image/png")
    resp.set_etag(etag)
    resp.headers["Cache-Control"] = _RENDER_CACHE_CONTROL
    return resp


@app.route("/api/doc/<doc_id>/text/<int:page>")
def api_page_text(doc_id, page):
    """A page's text layer (e.g. from OCR), for the annotator's "Show text". Someone in through a Share link
    does not get the text under blackouts, as in what they download."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"))
    hidden = []
    if g.user.is_guest:
        hidden = annexure_annotations_to_draw(storage.get_page_annotations(doc_id, page), "blackouts")
    runs = _pdfium_page_text(doc_id, page, hidden)
    if runs is None:
        raise DocumentError("Page out of range", 404)
    resp = jsonify(runs)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# ---------------------------------------------------------------------------
# API: annotations (rectangles + freehand strokes)
# ---------------------------------------------------------------------------

@app.route("/api/doc/<doc_id>/annotations")
def api_all_annotations(doc_id):
    """All pages' annotation lists in one call, keyed by page number as a string.

    Used by the continuous-view toggle so opening a multi-page document doesn't
    require one GET per page; single-page mode doesn't need this.
    """
    check_doc_id(doc_id)
    normalize_type(request.args.get("type", "pdf"))
    require_role("source", doc_id)
    return jsonify({page: annotations_with_authors(doc_id, anns)
                    for page, anns in storage.get_all_annotations(doc_id).items()})


@app.route("/api/doc/<doc_id>/annotations/<int:page>", methods=["GET", "POST"])
def api_annotations(doc_id, page):
    check_doc_id(doc_id)
    raw_type = request.args.get("type", "pdf")
    normalize_type(raw_type)
    require_role("source", doc_id, "viewer" if request.method == "GET" else "editor")

    if request.method == "GET":
        return jsonify(annotations_with_authors(doc_id, storage.get_page_annotations(doc_id, page)))

    body = request.get_json(silent=True) or {}
    anns = body.get("annotations")
    if not isinstance(anns, list):
        raise DocumentError("Body must contain an 'annotations' list", 400)

    with annotations_lock:
        stored = storage.get_page_annotations(doc_id, page)
        if isinstance(body.get("base"), list):
            anns = merge_annotations(body["base"], anns, stored)
        anns = stamp_annotations(stored, anns, "guest" if g.user.is_guest else g.user.id)
        storage.set_page_annotations(doc_id, page, anns)
    refreshed = refresh_page_snippets(doc_id, page, raw_type, anns)
    log_activity("save", "source", doc_id, f"Annotations, page {page}")
    return jsonify({"status": "ok", "count": len(anns), "snippets_refreshed": refreshed,
                    "annotated": storage.document_has_annotations(doc_id),
                    "annotations": annotations_with_authors(doc_id, anns)})


@app.route("/api/doc/<doc_id>/rotate/<int:page>", methods=["POST"])
def api_rotate_page(doc_id, page):
    """Turns a page by 180 degrees (for a page scanned upside down), moving its annotations and snippet
    crops with it and re-rendering its snippets."""
    check_doc_id(doc_id)
    raw_type = request.args.get("type", "pdf")
    _check_pdf_access(doc_id, raw_type, "editor")
    _refuse_during_ocr(doc_id)
    try:
        with annotations_lock:
            turned = [{**clean[0], **{k: a[k] for k in ANNOTATION_META if k in a}}
                      for a in storage.get_page_annotations(doc_id, page) if (clean := sanitize_annotations([a]))]
            anns = storage.rotate_document_page(doc_id, page, turned)
    except storage.StorageError as exc:
        raise DocumentError(str(exc), 400) from exc
    _pdfium_forget(doc_id)
    _page_png_cache_forget(doc_id)
    refreshed = refresh_page_snippets(doc_id, page, raw_type, anns)
    log_activity("save", "source", doc_id, f"Rotated page {page} by 180 degrees")
    return jsonify({"status": "ok", "rev": storage.get_document_rev(doc_id), "snippets_refreshed": refreshed})


def turn_png(png, turn):
    """`png` turned clockwise by `turn` (90 or 270 degrees): a snippet cut while the view of its page was
    turned is kept that way up. Any other turn leaves it as it is."""
    method = {90: Image.Transpose.ROTATE_270, 270: Image.Transpose.ROTATE_90}.get(turn)  # PIL counts anticlockwise
    if method is None:
        return png
    out = io.BytesIO()
    Image.open(io.BytesIO(png)).transpose(method).save(out, "PNG")
    return out.getvalue()


def refresh_page_snippets(doc_id, page, raw_type, raw_annotations):
    """Re-renders every snippet on this page against the page's current
    annotations, so the stored PNGs never show stale (edited or deleted)
    markup. Each keeps its crop rectangle and its existing resolution."""
    snippets = storage.list_snippets(doc_id, page=page)
    if not snippets:
        return 0
    f, _ = _open_pdf(doc_id, raw_type, min_role="editor")
    annotations = sanitize_annotations(raw_annotations)
    refreshed = 0
    try:
        for s in snippets:
            r = s["rect"]
            old = storage.read_snippet_bytes(doc_id, s["filename"])
            turn = s["turn"]

            def zoom_for(clip_width_pt, old=old, turn=turn):
                # Keep the resolution the snippet was originally extracted at.
                dpi = 300
                if old and clip_width_pt > 0:
                    size = Image.open(io.BytesIO(old)).size  # a turned snippet's page width runs down it
                    dpi = max(72, min(round(size[1 if turn else 0] / clip_width_pt * 72), 900))
                return dpi / 72

            png_bytes = _render_region_png(f, page, zoom_for, annotations, clip=(r["x"], r["y"], r["w"], r["h"]),
                                           load_bytes=lambda: _get_pdf_bytes(doc_id, raw_type, min_role="editor")[0])
            if png_bytes is None:
                return 0
            storage.replace_snippet_image(doc_id, s, bool(annotations), turn_png(png_bytes, turn))
            refreshed += 1
    finally:
        f.close()
    return refreshed


# ---------------------------------------------------------------------------
# API: rectangular snippet extraction
# ---------------------------------------------------------------------------

@app.route("/api/doc/<doc_id>/snippet/<int:page>", methods=["POST"])
def api_create_snippet(doc_id, page):
    raw_type = request.args.get("type", "pdf")
    check_doc_id(doc_id)
    require_role("source", doc_id, "editor")  # before the body is looked at, as _open_pdf would

    body = request.get_json(silent=True) or {}
    try:
        x, y, w, h = float(body["x"]), float(body["y"]), float(body["w"]), float(body["h"])
    except (KeyError, TypeError, ValueError):
        raise DocumentError("Body must contain numeric x, y, w, h fractions (0-1)", 400)
    if w <= 0 or h <= 0 or not (0 <= x <= 1 and 0 <= y <= 1):
        raise DocumentError("Invalid rectangle: x, y must be in [0,1] and w, h > 0", 400)

    try:
        dpi = int(body.get("dpi", 300))
    except (TypeError, ValueError):
        dpi = 300
    dpi = max(72, min(dpi, 900))

    annotations = sanitize_annotations(body.get("annotations"))
    annotations += annexure_annotations_to_draw(storage.get_page_annotations(doc_id, page), "blackouts")
    turn = body.get("turn") if body.get("turn") in (90, 270) else 0  # how the page's view was turned

    f, _ = _open_pdf(doc_id, raw_type, min_role="editor")
    try:
        png_bytes = _render_region_png(f, page, dpi / 72, annotations, clip=(x, y, w, h),
                                       load_bytes=lambda: _get_pdf_bytes(doc_id, raw_type, min_role="editor")[0])
    finally:
        f.close()
    if png_bytes is None:
        raise DocumentError("Page out of range", 404)

    entry = storage.create_snippet(doc_id, page, {"x": x, "y": y, "w": w, "h": h}, bool(annotations),
                                  turn_png(png_bytes, turn), created_by=None if g.user.is_guest else g.user.id,
                                  turn=turn)

    result = dict(entry)
    result["url"] = url_for("api_snippet_file", doc_id=doc_id, filename=entry["filename"], type=raw_type)
    return jsonify(result)


def _annotated_pdf_bytes_whole(doc_id, annotated_only):
    """The original implementation: the whole document in PyMuPDF. Kept as the fallback for a PDF qpdf cannot open."""
    with _heavy_lock:
        pdf_bytes, _ = _get_pdf_bytes(doc_id, request.args.get("type", "pdf"))

        data = storage.get_all_annotations(doc_id)

        with fitz.open(stream=pdf_bytes, filetype="pdf") as d:
            annotated_pages = set()
            for page_key, raw_anns in data.items():
                try:
                    page_num = int(page_key)
                except ValueError:
                    continue
                if not (1 <= page_num <= d.page_count):
                    continue
                annotations = sanitize_annotations(raw_anns)
                if not annotations:
                    continue
                p = d[page_num - 1]
                draw_annotations_on_page(p, annotations, p.rect)
                annotated_pages.add(page_num - 1)
            if annotated_only:
                # Pages a snippet was taken from count as annotated too.
                for snip in storage.list_snippets(doc_id):
                    if 1 <= snip["page"] <= d.page_count:
                        annotated_pages.add(snip["page"] - 1)
                if not annotated_pages:
                    raise DocumentError("This document has no annotated or snippet pages.", 400)
                d.select(sorted(annotated_pages))
            # garbage: or what was on a page before its redaction would stay in the file, unused but readable
            annotated_pdf_bytes = d.tobytes(deflate=True, garbage=3)
        pdf_bytes = None  # the source copy isn't needed while the response is sent

    return annotated_pdf_bytes


def _annotated_single_page(src, index, annotations):
    """A one-page pikepdf document: page `index` of the (lazily read) pikepdf document `src` with
    `annotations` burned in. Only that one page is handed to PyMuPDF, so the existing drawing and
    redaction code is reused without loading the rest of the document."""
    import pikepdf
    one = pikepdf.new()
    one.pages.append(src.pages[index])
    buf = io.BytesIO()
    one.save(buf)
    one.close()
    with fitz.open(stream=buf.getvalue(), filetype="pdf") as d:
        p = d[0]
        draw_annotations_on_page(p, annotations, p.rect)
        done = d.tobytes(garbage=3, deflate=True)
    return pikepdf.open(io.BytesIO(done))


def _burn_annotations_into_page(src, index, annotations):
    """Draws `annotations` onto page `index` of the pikepdf document `src`, in place."""
    new = _annotated_single_page(src, index, annotations)
    src.pages.insert(index, new.pages[0])
    del src.pages[index + 1]
    new.close()


class _Turn:
    """This request's turn at the heavy work (see _heavy_lock): taken on creation, given back by release(), which may
    be called more than once."""

    def __init__(self):
        if not _heavy_lock.acquire(blocking=False):
            download_progress.current().step("Waiting for another download or job to finish")
            _heavy_lock.acquire()
        download_progress.current().step("Preparing the file")
        self._held = True

    def release(self):
        if self._held:
            self._held = False
            _heavy_lock.release()


class _Stream:
    """A response body made of the chunks of the generator `chunks()` which, when the response ends for any reason
    (finished, client gone, or never started), closes everything it was built from and calls `release`."""

    def __init__(self, chunks, to_close=(), release=None):
        self._chunks, self._to_close, self._release = chunks, list(to_close), release
        self._gen = None
        self._closed = False

    def __iter__(self):
        self._gen = self._chunks()
        return self._gen

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._gen is not None:
                self._gen.close()
        finally:
            for obj in self._to_close:
                try:
                    obj.close()
                except Exception:
                    pass
            # Let go of the closed documents before `release`: pikepdf's memory is only freed once nothing refers to them.
            self._chunks = self._gen = obj = None
            self._to_close = []
            if self._release is not None:
                self._release()


def _download_stem(doc_id):
    """File-name stem for a download: the document's title (the id is opaque)."""
    return slugify_report_name(storage.get_document_title(doc_id)) or "document"


def _annotated_pdf_response(doc_id, annotated_only):
    raw_type = request.args.get("type", "pdf")
    suffix = "annotated-pages" if annotated_only else "annotated"
    headers = {"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{_download_stem(doc_id)}-{suffix}.pdf"'}

    f, _ = _open_pdf(doc_id, raw_type)
    src = None
    try:
        import pikepdf
        src = pikepdf.open(f)
    except Exception:
        app.logger.warning("qpdf could not open %s; building the annotated PDF in memory", doc_id, exc_info=True)
        f.close()
        with _heavy_lock:
            data = _annotated_pdf_bytes_whole(doc_id, annotated_only)
        log_activity("download", "source", doc_id, "Annotated pages PDF" if annotated_only else "Annotated PDF")
        resp = Response(data, mimetype="application/pdf")
        resp.headers.update(headers)
        return resp

    try:
        page_count = len(src.pages)
        annotated = {}  # 0-based page index -> sanitized annotations
        for page_key, raw_anns in storage.get_all_annotations(doc_id).items():
            try:
                page_num = int(page_key)
            except ValueError:
                continue
            if 1 <= page_num <= page_count:
                annotations = sanitize_annotations(raw_anns)
                if annotations:
                    annotated[page_num - 1] = annotations
        keep = None
        if annotated_only:
            # Pages a snippet was taken from count as annotated too.
            keep = set(annotated)
            for snip in storage.list_snippets(doc_id):
                if 1 <= snip["page"] <= page_count:
                    keep.add(snip["page"] - 1)
            if not keep:
                raise DocumentError("This document has no annotated or snippet pages.", 400)
        for index, annotations in annotated.items():
            _burn_annotations_into_page(src, index, annotations)
        # so no bookmark or link carries an unredacted page into the file
        if g.user.is_guest or any(a["kind"] == "blackout" for anns in annotated.values() for a in anns):
            splitter.drop_page_references(src)
        if keep is not None:
            for index in reversed(range(page_count)):
                if index not in keep:
                    del src.pages[index]
    except BaseException:
        src.close()
        f.close()
        raise

    log_activity("download", "source", doc_id, "Annotated pages PDF" if annotated_only else "Annotated PDF")
    resp = Response(_Stream(lambda: _stream_pikepdf(src), [src, f], release=memtrim.release_memory),
                    mimetype="application/pdf")
    resp.headers.update(headers)
    return resp


@app.route("/api/doc/<doc_id>/download")
def api_download_annotated(doc_id):
    return _annotated_pdf_response(doc_id, annotated_only=False)


@app.route("/api/doc/<doc_id>/download-annotated-pages")
def api_download_annotated_pages(doc_id):
    return _annotated_pdf_response(doc_id, annotated_only=True)


@app.route("/api/doc/<doc_id>/download-original")
def api_download_original(doc_id):
    # The unannotated file would expose what blackouts hide, and a Share-link
    # visitor is unidentified.
    if g.user.is_guest:
        raise DocumentError("The original PDF can't be downloaded through a Share link", 403)
    f, _ = _open_pdf(doc_id, request.args.get("type", "pdf"))
    log_activity("download", "source", doc_id, "Original PDF")
    return _file_response(f, f"{_download_stem(doc_id)}.pdf")


@app.route("/api/doc/<doc_id>/download-pre-ocr")
def api_download_pre_ocr(doc_id):
    """The file as it was before OCR replaced it. For the owner: it holds whatever has been blacked out since."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"), "owner")
    if g.user.is_guest:
        raise DocumentError("The original PDF can't be downloaded through a Share link", 403)
    if not storage.has_pre_ocr_original(doc_id):
        raise DocumentError("This document has no pre-OCR original", 404)
    log_activity("download", "source", doc_id, "Pre-OCR original PDF")
    return _file_response(storage.open_pre_ocr_original(doc_id), f"{_download_stem(doc_id)}-pre-ocr.pdf")


class _ZipSink:
    """What zipfile writes to when a zip is sent as it is made (it can't be seeked back into)."""

    def __init__(self):
        self.data = bytearray()

    def write(self, b):
        self.data += b
        return len(b)

    def flush(self):
        pass

    def take(self):
        out = bytes(self.data)
        self.data.clear()
        return out


@app.route("/api/doc/<doc_id>/download-ocr-files")
def api_download_ocr_files(doc_id):
    """Everything OCR returned (Markdown, HTML, JSON, pictures), as a zip. For the owner."""
    _check_pdf_access(doc_id, request.args.get("type", "pdf"), "owner")
    if g.user.is_guest:
        raise DocumentError("OCR results can't be downloaded through a Share link", 403)
    names = storage.ocr_output_names(doc_id)
    if not names:
        raise DocumentError("No OCR results are stored for this document", 404)
    log_activity("download", "source", doc_id, "OCR results")
    filename = f"{_download_stem(doc_id)}-ocr.zip"

    def stream():  # one file in memory at a time
        sink = _ZipSink()
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as z:
            for name in names:
                z.writestr(name, storage.ocr_output_read(doc_id, name))
                yield sink.take()
        yield sink.take()

    resp = Response(stream(), mimetype="application/zip")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


def _file_response(f, filename):
    """Sends the open (decrypting) file `f` as a download, and closes it."""

    def stream():  # decrypted a few chunks at a time, never the whole file
        try:
            while chunk := f.read(256 * 1024):
                yield chunk
        finally:
            f.close()

    resp = Response(stream(), mimetype="application/pdf")
    resp.headers["Content-Length"] = str(f.seek(0, io.SEEK_END))
    f.seek(0)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


@app.route("/api/doc/<doc_id>/snippets")
def api_list_snippets(doc_id):
    check_doc_id(doc_id)
    normalize_type(request.args.get("type", "pdf"))
    role = require_role("source", doc_id)
    page = request.args.get("page", type=int)

    # Who made a snippet is for the owner's side panel only.
    meta = storage.list_snippets(doc_id, page=page, include_creator=(role == "owner"))
    raw_type = request.args.get("type", "pdf")
    for m in meta:
        m["url"] = url_for("api_snippet_file", doc_id=doc_id, filename=m["filename"], type=raw_type)
    return jsonify(meta)


@app.route("/api/doc/<doc_id>/snippet/<snippet_id>", methods=["DELETE"])
def api_delete_snippet(doc_id, snippet_id):
    check_doc_id(doc_id)
    normalize_type(request.args.get("type", "pdf"))
    require_role("source", doc_id, "editor")
    if not storage.delete_snippet(doc_id, snippet_id):
        raise DocumentError(f"No snippet with id {snippet_id}", 404)
    return jsonify({"status": "ok"})


@app.route("/api/doc/<doc_id>/snippet/<snippet_id>/rect", methods=["POST"])
def api_set_snippet_rect(doc_id, snippet_id):
    """Resizes a snippet's crop (fractions of the page). Its image is re-rendered by the page's next
    annotation save, which the viewer makes straight after."""
    check_doc_id(doc_id)
    normalize_type(request.args.get("type", "pdf"))
    require_role("source", doc_id, "editor")
    body = request.get_json(silent=True) or {}
    try:
        x, y, w, h = (float(body[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        raise DocumentError("Body must contain numeric x, y, w, h fractions (0-1)", 400)
    if not (0 <= x < 1 and 0 <= y < 1 and w > 0 and h > 0 and x + w <= 1.0001 and y + h <= 1.0001):
        raise DocumentError("Invalid rectangle", 400)
    if not storage.set_snippet_rect(doc_id, snippet_id, {"x": x, "y": y, "w": w, "h": h}):
        raise DocumentError(f"No snippet with id {snippet_id}", 404)
    return jsonify({"status": "ok"})


@app.route("/api/reports", methods=["GET", "POST"])
def api_reports():
    if request.method == "GET":
        items = storage.list_reports(g.user.id)
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        if viewing_owner_id() is not None:
            # A collaborator's account: all of their reports that the user can reach.
            return jsonify(add_cause_titles(in_viewed_account("report", items)))
        return jsonify(add_cause_titles(items, default_cause_only()))

    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()[:200]
    if not name:
        raise DocumentError("A report name is required", 400)

    source_doc = str(body.get("source_doc") or "")
    source_type = "pdf"
    if source_doc:
        check_doc_id(source_doc)
        source_type = normalize_type(body.get("source_type", "pdf"))
        if not storage.document_exists(source_doc) or not has_role("source", source_doc, "viewer"):
            source_doc, source_type = "", "pdf"

    report_id = new_object_id()
    now = datetime.now(timezone.utc).isoformat()
    data = {
        "name": name,
        "doc": {"type": "doc", "content": []},
        "source_doc": source_doc,
        "source_type": source_type,
        "margins": dict(REPORT_DEFAULT_MARGINS),
        "pageNumbers": dict(REPORT_DEFAULT_PAGE_NUMBERS),
        "created_at": now,
        "updated_at": now,
    }
    owner_id, editor_id = g.user.id, None
    if viewing_owner_id() is not None:
        # Created in the collaborator's workspace: they own it; the creator keeps editing it.
        owner_id, editor_id = viewing_owner_id(), g.user.id
    storage.save_report(report_id, data, owner_id=owner_id, link=default_cause_link(), editor_id=editor_id)
    return jsonify({"id": report_id, **data})


@app.route("/api/report/<report_id>", methods=["GET", "POST", "DELETE"])
def api_report(report_id):
    check_report_id(report_id)
    role = require_role("report", report_id, "editor" if request.method == "POST" else "viewer")
    # As for a document: its owner may delete a report, and so may whoever created it, while they still have access.
    if request.method == "DELETE" and role != "owner" and storage.get_report_creator(report_id) != g.user.id:
        raise DocumentError("You don't have permission to delete this report", 403)
    existing = storage.get_report(report_id)
    if existing is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)

    if request.method == "GET":
        log_activity("view", "report", report_id)
        resp = dict(existing)
        resp["margins"] = sanitize_margins(existing.get("margins"))
        resp["pageNumbers"] = sanitize_page_numbers(existing.get("pageNumbers"))
        return jsonify(resp)

    if request.method == "DELETE":
        storage.delete_report(report_id)
        return jsonify({"ok": True})

    body = request.get_json(silent=True) or {}
    name = str(body.get("name", existing.get("name", ""))).strip()[:200]
    if not name:
        raise DocumentError("A report name is required", 400)

    source_doc = str(body.get("source_doc", existing.get("source_doc", "")))
    source_type = "pdf"
    if source_doc:
        check_doc_id(source_doc)
        source_type = normalize_type(body.get("source_type", existing.get("source_type", "pdf")))
        linkable = source_doc == existing.get("source_doc") or has_role("source", source_doc, "viewer")
        if not linkable or not storage.document_exists(source_doc):
            source_doc, source_type = "", "pdf"

    doc_json = sanitize_report_doc(body.get("doc", existing.get("doc")))
    margins = sanitize_margins(body.get("margins"), existing.get("margins"))
    page_numbers = sanitize_page_numbers(body.get("pageNumbers"), existing.get("pageNumbers"))
    data = {
        "name": name,
        "doc": doc_json,
        "source_doc": source_doc,
        "source_type": source_type,
        "margins": margins,
        "pageNumbers": page_numbers,
        "created_at": existing.get("created_at", datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    storage.save_report(report_id, data)
    log_activity("save", "report", report_id)
    return jsonify(data)


@app.route("/api/report/<report_id>/copy", methods=["POST"])
def api_report_copy(report_id):
    """Copies a report (content, page setup, source document, annexure and
    cause/case associations) to a new one named "Copy n of <title>", with the
    lowest n not already used by a report this user can see."""
    check_report_id(report_id)
    require_role("report", report_id, "viewer")
    if not can_create_items():
        raise DocumentError("You don't have permission to create reports", 403)
    existing = storage.get_report(report_id)
    if existing is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)

    listed = storage.list_reports(g.user.id)
    taken = {r["name"] for r in listed}
    n = 1
    while f"Copy {n} of {existing['name']}"[:200] in taken:
        n += 1
    name = f"Copy {n} of {existing['name']}"[:200]

    now = datetime.now(timezone.utc).isoformat()
    data = {
        "name": name,
        "doc": existing["doc"],
        "source_doc": existing.get("source_doc", ""),
        "source_type": existing.get("source_type", "pdf"),
        "margins": sanitize_margins(existing.get("margins")),
        "pageNumbers": sanitize_page_numbers(existing.get("pageNumbers")),
        "created_at": now,
        "updated_at": now,
    }
    new_id = new_object_id()
    original = next((r for r in listed if r["id"] == report_id), None)
    links = [("cause", c) for c in (original or {}).get("cause_ids", [])]
    links += [("case", c) for c in (original or {}).get("case_ids", [])]
    storage.save_report(new_id, data, owner_id=g.user.id, link=links[0] if links else default_cause_link())
    # The copy gets its own images (they belong to a report row, which now exists).
    localized = localize_report_images(data["doc"], new_id)
    if localized != data["doc"]:
        storage.save_report(new_id, {**data, "doc": localized})
    for target_kind, target_id in links[1:]:
        storage.link_to("report", new_id, target_kind, target_id)
    annexure = storage.get_annexure(report_id)
    if annexure:
        storage.save_annexure(new_id, annexure)
    return jsonify({"id": new_id, "name": name, "original_name": existing["name"]})


PAGE_RANGE_RE = re.compile(r"^\s*\d+\s*(-\s*\d+\s*)?(,\s*\d+\s*(-\s*\d+\s*)?)*$")


def parse_page_range(text, page_count):
    """Pages (1-based, ascending, unique, clipped to the document) that a
    custom range like "1-3, 7" names; None if it isn't a valid range."""
    if not PAGE_RANGE_RE.match(text or ""):
        return None
    pages = set()
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        lo, hi = int(lo), int(hi or lo)
        if lo < 1 or hi < lo:
            return None
        pages.update(range(lo, min(hi, page_count) + 1))
    return sorted(pages)


ANNEXURE_ANNOTATION_MODES = ("none", "blackouts", "all")


def annexure_annotations_to_draw(raw, mode):
    """The sanitized annotations an annexure in `mode` shows."""
    anns = sanitize_annotations(raw)
    if mode == "blackouts":
        return [a for a in anns if a["kind"] == "blackout"]
    return anns if mode == "all" else []


def guest_annotation_mode(mode):
    """Someone in through a Share link (a key session) is unidentified, so
    whatever they download keeps the blackouts that hide PII: "none" (or
    anything unrecognised) becomes "blackouts" for them."""
    return "blackouts" if g.user.is_guest and mode not in ("blackouts", "all") else mode


# ---- Annexure "List of Documents" ----------------------------------------
# An optional unnumbered index placed before the annexed pages: the report's
# case's cause title (nine blank lines when there isn't one), a centred
# "List of Documents" heading, and a Sl.No. / Particulars / Pg.Nos. table.

LIST_OF_DOCUMENTS_BLANK_LINES = 9
CAUSE_TITLE_DEFAULT_FONT, CAUSE_TITLE_DEFAULT_SIZE = "Times New Roman", 14  # as in the cause title editor


def _cause_title_parties(case, side):
    names = [p["name"].strip() for p in case.get("parties", []) if p["side"] == side and p["name"].strip()]
    if case.get("cause_title_one_line_parties"):
        return f"{names[0]} and Ors." if len(names) > 1 else "".join(names)
    return "\n".join(f"{i + 1}. {n}" for i, n in enumerate(names)) if len(names) > 1 else "".join(names)


def _cause_title_template_doc(body):
    """A template body is a ProseMirror doc (JSON string); older ones are plain text, one paragraph per line."""
    if isinstance(body, str) and body.lstrip().startswith("{"):
        try:
            doc = json.loads(body)
            if isinstance(doc, dict) and doc.get("type") == "doc":
                return doc
        except ValueError:
            pass
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}
                                       for line in str(body).splitlines() or [""]]}


def generate_cause_title_doc(case, templates):
    """Mirror of static/cause-title.js generateCauseDoc: the case's template with its placeholders filled in."""
    template = next((t for t in templates if t["id"] == case.get("cause_title_template_id")), templates[0] if templates else None)
    if template is None:
        return {"type": "doc", "content": [{"type": "paragraph"}]}
    values = {
        "COURT_NAME": (case.get("court") or "").upper() or "[COURT_NAME]",
        "COURT_LOCATION": (case.get("court_location") or "").upper() or "[COURT_LOCATION]",
        "CASE_NUMBER": (case.get("case_number") or "").upper() or "[CASE_NUMBER]",
        "PLAINTIFFS": _cause_title_parties(case, "complainant") or "[PLAINTIFFS]",
        "RESPONDENTS": _cause_title_parties(case, "respondent") or "[RESPONDENTS]",
    }
    placeholder = re.compile(r"\[(COURT_NAME|COURT_LOCATION|CASE_NUMBER|PLAINTIFFS|RESPONDENTS)\]")

    def substitute(node):
        out = []
        for i, line in enumerate(placeholder.sub(lambda m: values[m.group(1)], node["text"]).split("\n")):
            if i:
                out.append({"type": "hardBreak"})
            if line:
                out.append({**node, "text": line})
        return out

    blocks = []
    for block in _cause_title_template_doc(template["body"]).get("content") or []:
        content = [x for n in block.get("content") or [] for x in (substitute(n) if n.get("type") == "text" else [n])]
        blocks.append({**block, "content": content})
    return {"type": "doc", "content": blocks}


def annexure_list_context(report, include_doc=False):
    """What the List of Documents shows besides the table: the cause title as
    HTML ("" when the report has no case with one), its font, and the court
    location. Taken from the report's first case the user can view.
    `include_doc` also returns the cause title's ProseMirror doc as "causeTitleDoc"."""
    case = next((c for c in (storage.get_case(cid) for cid in report.get("case_ids", []) if has_role("case", cid, "viewer")) if c), None)
    ctx = {"causeTitleHtml": "", "causeFont": "", "causeFontSize": 0, "location": "", "role": ""}
    if case is None:
        return ctx
    ctx["location"] = case.get("court_location") or ""
    ctx["role"] = case.get("case_role") or ""
    templates = storage.list_cause_title_templates()
    doc = case.get("cause_title_doc")
    if isinstance(doc, str):
        try:
            doc = json.loads(doc)
        except ValueError:
            doc = None
    if not doc:
        filled = case.get("court") or case.get("case_number") or case.get("court_location") or any(p["name"].strip() for p in case.get("parties", []))
        if not (filled and templates):
            return ctx
        doc = generate_cause_title_doc(case, templates)
    doc = sanitize_report_doc(doc, CAUSE_TITLE_TEMPLATE_MAX_CHARS)
    ctx["causeTitleHtml"] = _json_blocks_to_html(doc.get("content") or [], raw_tabs=True)  # the page lays tabs out on 40px stops, the PDF via _tabs_to_stops
    if include_doc:
        ctx["causeTitleDoc"] = doc
    ctx["causeFont"] = case.get("cause_title_font") or ""
    ctx["causeFontSize"] = case.get("cause_title_font_size") or 0
    return ctx


def annexure_page_range(start, end, pn):
    """The page numbers shown on annexure pages `start`..`end` (0-based, inclusive), as "a-b"; "-" if none is numbered."""
    skip, first = (pn["skip"], pn["first"]) if pn["position"] != "none" else (0, 1)
    lo = max(start, skip)
    if pn["position"] != "none" and pn.get("alternate"):
        lo += lo % 2          # only the even (recto) pages carry a number
        end -= end % 2
        if lo > end:
            return "-"
        a, b = page_number_label(lo, pn), page_number_label(end, pn)
        return str(a) if a == b else f"{a}-{b}"
    if lo > end:
        return "-"
    a, b = lo - skip + first, end - skip + first
    return str(a) if a == b else f"{a}-{b}"


def annexure_doc_padding(count, pn):
    """1 if a document of `count` pages gets an empty page after it (so the next document starts on the front of
    a sheet), else 0."""
    return count % 2


def annexure_selected_pages(d, page_count):
    """The 1-based source pages of annexed document `d` that the annexure includes."""
    if d["page_mode"] == "all":
        return range(1, page_count + 1)
    if d["page_mode"] == "snippets":
        return [p for p in d["snippet_pages"] if p <= page_count]
    return parse_page_range(d["page_range"], page_count) or []


def _docx_add_list_of_documents(doc, ctx, rows, max_width_emu):
    """Appends the List of Documents to `doc` (see list_of_documents_docx for the arguments)."""
    first_new = len(doc.paragraphs)
    cause = (ctx.get("causeTitleDoc") or {}).get("content")
    if cause:
        _docx_render_blocks(cause, doc, max_width_emu)
        font = _docx_clean_font_name(ctx.get("causeFont") or CAUSE_TITLE_DEFAULT_FONT)
        size = ctx.get("causeFontSize") or CAUSE_TITLE_DEFAULT_SIZE
        for p in doc.paragraphs[first_new:]:
            # As in the PDF, where the List of Documents CSS gives every paragraph no margin and a 1.4 line height.
            p.paragraph_format.space_before = p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.4
            for run in p.runs:
                if run.font.name is None:
                    run.font.name = font
                if run.font.size is None:
                    run.font.size = Pt(size)
    else:
        for _ in range(LIST_OF_DOCUMENTS_BLANK_LINES):
            doc.add_paragraph()
    heading = doc.add_paragraph()
    heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
    heading.paragraph_format.space_before = Pt(16)
    heading.paragraph_format.space_after = Pt(12)
    run = heading.add_run("List of Documents")
    run.bold = run.underline = True

    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, ("Sl.No.", "Particulars", "Pg.Nos.")):
        cell.paragraphs[0].add_run(text).bold = True
    for i, (text, pages) in enumerate(rows, 1):
        for cell, value in zip(table.add_row().cells, (str(i), text, pages)):
            cell.paragraphs[0].add_run(value)
    # Word sizes columns from the table grid, so set it as well as each cell; Sl.No. 12% / Pg.Nos. 16% as in the PDF.
    table.autofit = False
    widths = [int(max_width_emu * 0.12), int(max_width_emu * 0.72), int(max_width_emu * 0.16)]
    for column, width in zip(table.columns, widths):
        column.width = width
    for row in table.rows:
        for cell, width in zip(row.cells, widths):
            cell.width = width
        for j in (0, 2):
            row.cells[j].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER

    place = doc.add_paragraph(ctx.get("location") or "")
    place.paragraph_format.space_before = Pt(56)
    date_line = doc.add_paragraph("Date:")
    if ctx.get("role"):
        # Right-aligned so the user can sign above it.
        date_line.paragraph_format.tab_stops.add_tab_stop(Emu(int(max_width_emu)), WD_TAB_ALIGNMENT.RIGHT)
        date_line.add_run("\t" + ctx["role"])


def _docx_set_list_of_documents_layout(section):
    section.page_width, section.page_height = Pt(595.28), Pt(841.89)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, side, Pt(64))
    return int(section.page_width - section.left_margin - section.right_margin)


def list_of_documents_docx(ctx, rows):
    """The List of Documents as a Word file: `ctx` as from annexure_list_context(include_doc=True), `rows` as for list_of_documents_html."""
    doc = DocxDocument()
    doc.styles["Normal"].font.name = "Times New Roman"
    doc.styles["Normal"].font.size = Pt(12)
    _docx_set_tab_stops(doc)
    _docx_add_list_of_documents(doc, ctx, rows, _docx_set_list_of_documents_layout(doc.sections[0]))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _tab_faces(font):
    """The built-in (regular, bold) font names nearest the CSS font `font`, for measuring text."""
    if "Courier" in font:
        return ("cour", "cobo")
    if any(f in font for f in ("Arial", "Helvetica", "Verdana", "Calibri")):
        return ("helv", "hebo")
    return ("tiro", "tibo")


def _tabs_to_stops(html, font, size):
    """`html` with each raw tab padded with non-breaking spaces up to the next 30pt (40px) tab stop, as the cause title
    editor lays them out; fitz.Story has no tab-size. Text is measured in the nearest built-in font, following bold,
    font-family and font-size spans, so stops are close, not exact."""
    stack = []  # (tag, faces, bold, size) of each open inline element that changes the measuring
    def current():
        return stack[-1][1:] if stack else (_tab_faces(font), False, size)
    def width(text):
        faces, bold, pt = current()
        return fitz.get_text_length(text, fontname=faces[bold], fontsize=pt)
    stop = 30.0
    x = 0.0
    out = []
    for token in re.split(r"(<[^>]*>)", html):
        if token.startswith("<"):
            name = re.match(r"</?\s*([a-z0-9]+)", token, re.I)
            name = name.group(1).lower() if name else ""
            if re.match(r"</?(p|div|h\d|li|ul|ol|blockquote)\b|<br", token):
                x = 0.0
            elif token.startswith("</"):
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] == name:
                        del stack[i:]
                        break
            elif name in ("b", "strong", "span") and not token.endswith("/>"):
                faces, bold, pt = current()
                bold = bold or name != "span"
                m = re.search(r"font-size:\s*([\d.]+)(pt|px)", token)
                if m:
                    pt = float(m.group(1)) * (0.75 if m.group(2) == "px" else 1)
                m = re.search(r"font-family:\s*([^;\"]+)", token)
                if m:
                    faces = _tab_faces(unescape(m.group(1)))
                stack.append((name, faces, bold, pt))
            out.append(token)
            continue
        for piece in re.split(r"(\t)", token):
            if piece == "\t":
                space = width(" ")
                target = (x // stop + 1) * stop
                out.append("&nbsp;" * max(1, round((target - x) / space)))
                x = target  # not x + pad * space: rounding short of the stop would make the next tab pad only one space
            else:
                x += width(unescape(piece))
                out.append(piece)
    return "".join(out)


def list_of_documents_html(ctx, rows):
    """`rows`: [(particulars, page range)]."""
    font, size = ctx["causeFont"] or CAUSE_TITLE_DEFAULT_FONT, ctx["causeFontSize"] or CAUSE_TITLE_DEFAULT_SIZE
    cause_css = f"font-family: {font}, Times, serif; font-size: {size}pt;"
    cause_html = _tabs_to_stops(ctx["causeTitleHtml"], font, size)
    top = f'<div style="{html_escape(cause_css, quote=True)}">{cause_html}</div>' if ctx["causeTitleHtml"] \
        else "<p>&nbsp;</p>" * LIST_OF_DOCUMENTS_BLANK_LINES
    body = "".join(
        f"<tr><td style=\"text-align:center\">{i}</td><td>{html_escape(text)}</td><td style=\"text-align:center\">{html_escape(pages)}</td></tr>"
        for i, (text, pages) in enumerate(rows, 1))
    css = ("body { font-family: Times, serif; font-size: 12pt; line-height: 1.4; color: #000; margin: 0; }"
           " p { margin: 0; } table { border-collapse: collapse; width: 100%; }"
           " td, th { border: 1px solid #000; padding: 5pt; vertical-align: top; text-align: left; }")
    # Story ignores float and table widths, so push the role to the right margin with a run of non-breaking spaces.
    role = ctx.get("role", "")
    measure = lambda text: fitz.get_text_length(text, fontname="tiro", fontsize=12)
    line_width = fitz.paper_rect("a4").width - 2 * 64
    gap = "&nbsp;" * max(1, int((line_width - measure("Date:") - measure(role)) / measure(" ") * 0.9)) if role else ""
    return (f"<html><head><style>{css}</style></head><body>{top}"
            '<p style="text-align:center; margin: 16pt 0 12pt;"><b><u>List of Documents</u></b></p>'
            '<table><tr><th style="width:12%; text-align:center">Sl.No.</th><th>Particulars</th><th style="width:16%; text-align:center">Pg.Nos.</th></tr>'
            f'{body}</table><p style="margin-top: 56pt;">{html_escape(ctx["location"]) or "&nbsp;"}</p>'
            f'<p>Date:{gap}{html_escape(role)}</p></body></html>')


def list_of_documents_pdf(ctx, rows):
    """The List of Documents as an (unnumbered) A4 PDF, flowing onto more pages as needed, with an
    empty page added at the end if it came to an odd number, so what follows starts on the front of a sheet."""
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (64, 64, -64, -64)
    story = fitz.Story(html=list_of_documents_html(ctx, rows))
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    more, count = 1, 0
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
        count += 1
    if count % 2:
        writer.begin_page(mediabox)
        writer.end_page()
    writer.close()
    return buf.getvalue()



def _annexure_payload(report_id, saved, page_numbers=None, annotations=None, doc_numbers=None, list_of_documents=None):
    """The annexure as the page shows it: the saved [{"id", "page_mode", "page_range"}] order,
    with every document the report's snippets come from present (appended if
    missing -- they can't be left out) and each one's snippet pages; documents
    the user can no longer view are dropped. "snippets" mode only makes sense for
    a document with snippet pages; any other falls back to every page."""
    snippet_pages = storage.report_snippet_pages(report_id)
    docs = {d["id"]: d for d in list_source_docs()}
    order = [d for d in saved if d["id"] in docs]
    order += [{"id": d, "page_mode": "all", "page_range": ""} for d in snippet_pages
              if d in docs and d not in {o["id"] for o in order}]
    return {
        "annotations": storage.get_annexure_annotations(report_id) if annotations is None else annotations,
        "pageNumbers": sanitize_page_numbers(page_numbers if page_numbers is not None else storage.get_annexure_page_numbers(report_id),
                                             ANNEXURE_DEFAULT_PAGE_NUMBERS),
        "docNumbers": sanitize_doc_numbers(doc_numbers if doc_numbers is not None else storage.get_annexure_doc_numbers(report_id)),
        "listOfDocuments": {
            "enabled": storage.get_annexure_list_of_documents(report_id) if list_of_documents is None else list_of_documents,
            **annexure_list_context(storage.get_report(report_id) or {}),
        },
        "documents": [
            {"id": o["id"], "title": docs[o["id"]]["title"], "type": docs[o["id"]]["type"],
             "description": docs[o["id"]].get("description", ""), "rev": docs[o["id"]].get("rev", 0),
             "snippet_pages": snippet_pages.get(o["id"], []), "locked": o["id"] in snippet_pages,
             "page_mode": "all" if o["page_mode"] == "snippets" and o["id"] not in snippet_pages else o["page_mode"],
             "page_range": o["page_range"]}
            for o in order
        ],
        "available": [
            {"id": d["id"], "title": d["title"], "type": d["type"], "description": d.get("description", "")}
            for d in docs.values() if d["id"] not in {o["id"] for o in order}
        ],
    }


@app.route("/api/report/<report_id>/annexure", methods=["GET", "POST"])
def api_report_annexure(report_id):
    check_report_id(report_id)
    require_role("report", report_id, "viewer" if request.method == "GET" else "editor")
    if not storage.report_exists(report_id):
        raise DocumentError(f"No report with id {report_id!r}", 404)
    saved = storage.get_annexure(report_id)
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        items = body.get("documents")
        if not isinstance(items, list):
            raise DocumentError("documents must be a list of {id, page_mode, page_range}", 400)
        saved = []
        for item in items:
            d = item.get("id") if isinstance(item, dict) else None
            check_doc_id(d)
            if all(d != x["id"] for x in saved) and has_role("source", d, "viewer") and storage.document_exists(d):
                mode = item.get("page_mode", "all")
                page_range = str(item.get("page_range") or "").strip()
                if mode not in ("all", "snippets", "custom"):
                    raise DocumentError(f"Invalid page mode: {mode!r}", 400)
                if mode == "custom" and parse_page_range(page_range, 1 << 30) is None:
                    raise DocumentError(f"Invalid page range: {page_range!r} (use e.g. 1-3, 7)", 400)
                saved.append({"id": d, "page_mode": mode, "page_range": page_range if mode == "custom" else ""})
        page_numbers = None
        if "pageNumbers" in body:
            page_numbers = sanitize_page_numbers(body["pageNumbers"], storage.get_annexure_page_numbers(report_id))
            storage.save_annexure_page_numbers(report_id, page_numbers)
        doc_numbers = None
        if "docNumbers" in body:
            doc_numbers = sanitize_doc_numbers(body["docNumbers"], storage.get_annexure_doc_numbers(report_id))
            storage.save_annexure_doc_numbers(report_id, doc_numbers)
        list_of_documents = None
        if "listOfDocuments" in body:
            list_of_documents = bool(body["listOfDocuments"])
            storage.save_annexure_list_of_documents(report_id, list_of_documents)
        annotations = None
        if "annotations" in body:
            annotations = body["annotations"]
            if annotations not in ANNEXURE_ANNOTATION_MODES:
                raise DocumentError("annotations must be 'none', 'blackouts' or 'all'", 400)
            storage.save_annexure_annotations(report_id, annotations)
        payload = _annexure_payload(report_id, saved, page_numbers, annotations, doc_numbers, list_of_documents)
        storage.save_annexure(report_id, [{k: d[k] for k in ("id", "page_mode", "page_range")} for d in payload["documents"]])
        log_activity("save", "report", report_id, "Annexure")
        return jsonify(payload)
    return jsonify(_annexure_payload(report_id, saved))


class _NeedWholeDocument(Exception):
    """qpdf could not open one of the source PDFs; the caller falls back to the whole-document builder."""


def _displayed_size(page):
    """(width, height) in points of pikepdf page `page` as displayed: its crop box, turned by /Rotate."""
    x0, y0, x1, y1 = (float(v) for v in page.cropbox)
    w, h = abs(x1 - x0), abs(y1 - y0)
    return (h, w) if int(page.obj.get("/Rotate", 0)) % 180 else (w, h)


ANNEXURE_SEGMENT = 10  # annexure pages put together, written out and let go of at a time; their source is then reopened


def _annexure_plan(payload):
    """(plan, spans) for the annexure, with every source opened once to check access and count its pages. `plan` has one
    entry per page, [(document id or None for an empty page, 1-based source page, annotations to burn in, (width,
    height), document number if it is a document's first page, whether the page is one that gets numbers)]; `spans`
    [(document, first, last index in the plan)] one per document with pages. Raises _NeedWholeDocument if qpdf can't
    open a source."""
    import pikepdf
    mode = guest_annotation_mode(payload["annotations"])
    plan, spans = [], []
    for d in payload["documents"]:
        f, _ = _open_pdf(d["id"], d["type"])
        try:
            try:
                src = pikepdf.open(f)
            except Exception as exc:
                raise _NeedWholeDocument() from exc
            with src:
                pages = annexure_selected_pages(d, len(src.pages))
                if not pages:
                    continue
                drawn = {}
                if mode != "none":
                    for n, raw_anns in storage.get_all_annotations(d["id"]).items():
                        if n.isdigit():
                            drawn[int(n)] = annexure_annotations_to_draw(raw_anns, mode)
                spans.append((d, len(plan), len(plan) + len(pages) - 1))
                for k, p in enumerate(pages):
                    size = _displayed_size(src.pages[p - 1])
                    plan.append((d["id"], p, drawn.get(p), size, len(spans) - 1 if k == 0 else None, True))
                if annexure_doc_padding(len(pages), payload["pageNumbers"]):
                    plan.append((None, 0, None, plan[-1][3], None, True))
        finally:
            f.close()
    if len(plan) % 2:  # always an even total, whatever the page-numbering options; this last empty page is not numbered
        plan.append((None, 0, None, plan[-1][3], None, False))
    return plan, spans


class _AnnexurePages:
    """Puts together the annexure's pages a few at a time, as _annexure_plan lays them out -- annotations burned in,
    page and document numbers stamped, empty pages where due -- holding only those pages and one open source. Pages
    are copied from each source (opened lazily from its decrypting reader), and a source is reopened after every
    ANNEXURE_SEGMENT pages taken from it, since qpdf holds on to what it has read for as long as it is open."""

    def __init__(self, plan, payload):
        self.plan, self.pn, self.dn = plan, payload["pageNumbers"], payload["docNumbers"]
        self._open = None  # (document id, pikepdf document, file, {page object: number} once needed)
        self._taken = 0  # pages taken from it
        self._where = {(e[0], e[1]): i for i, e in enumerate(plan) if e[0] is not None}

    def _source(self, doc_id):
        """The open source document, to take one page from."""
        import pikepdf
        if self._open is None or self._open[0] != doc_id or self._taken >= ANNEXURE_SEGMENT:
            self.close()
            f = storage.open_document_pdf(doc_id)  # access was checked when the plan was made
            self._open, self._taken = (doc_id, pikepdf.open(f), f, None), 0
        self._taken += 1
        return self._open[1]

    def pdf(self, start, stop, link_pages=False):
        """(pages `start` to `stop` - 1 as a pikepdf document, [further documents to close after it]). With
        `link_pages`, a source's link to another of its pages in the annexure is left as the name
        export_stream.PAGE_NAME % (that page's index in the plan), since the page may not be in this document."""
        import pikepdf
        out, opened, overlay_for = pikepdf.new(), [], []
        try:
            for i in range(start, stop):
                doc_id, page, annotations, size, first_of, numbered = self.plan[i]
                if doc_id is None:
                    out.add_blank_page(page_size=size)
                elif annotations:
                    one = _annotated_single_page(self._source(doc_id), page - 1, annotations)
                    opened.append(one)
                    out.pages.append(one.pages[0])
                else:
                    src = self._source(doc_id)
                    internal = self._internal_links(doc_id, src, page) if link_pages else []
                    out.pages.append(src.pages[page - 1])
                    for position, key, target in internal:
                        annotation = out.pages[-1].obj.Annots[position]
                        holder, entry = (annotation, "/Dest") if key == "/Dest" else (annotation.A, "/D")
                        holder[entry] = pikepdf.Array([pikepdf.Name(export_stream.PAGE_NAME % target)] + list(holder[entry])[1:])
                pn, dn = self.pn, self.dn
                number = numbered and pn["position"] != "none" and i >= pn["skip"] and page_number_label(i, pn) is not None
                if number or (dn["enabled"] and first_of is not None):
                    overlay_for.append(i - start)
            if overlay_for:
                overlay = self._overlay(out, start, stop)
                opened.append(overlay)
                for k in overlay_for:
                    out.pages[k].add_overlay(overlay.pages[k])
        except BaseException:
            for obj in [out, *opened]:
                obj.close()
            raise
        return out, opened

    def _internal_links(self, doc_id, src, page):
        """[(annotation's position, "/Dest" or "/A", plan index)] for the links on source page `page` that point to a
        page of the same document that is also in the annexure."""
        import pikepdf
        found = []
        annotations = src.pages[page - 1].obj.get("/Annots")
        if annotations is None:
            return found
        numbers = None
        for position, annotation in enumerate(annotations):
            if not isinstance(annotation, pikepdf.Dictionary) or annotation.get("/Subtype") != "/Link":
                continue
            key, dest = "/Dest", annotation.get("/Dest")
            action = annotation.get("/A")
            if dest is None and isinstance(action, pikepdf.Dictionary) and action.get("/S") == "/GoTo":
                key, dest = "/A", action.get("/D")
            if not (isinstance(dest, pikepdf.Array) and len(dest) and isinstance(dest[0], pikepdf.Dictionary)):
                continue
            if numbers is None:  # worked out once per source, and only for one that has such links
                if self._open[3] is None:
                    self._open = (*self._open[:3], {p.obj.objgen: n for n, p in enumerate(src.pages, 1)})
                numbers = self._open[3]
            target = self._where.get((doc_id, numbers.get(dest[0].objgen)))
            if target is not None:
                found.append((position, key, target))
        return found

    def _overlay(self, out, start, stop):
        """The numbers of plan pages `start` to `stop` - 1 drawn on blank pages the size of the pages of `out` they
        belong to, to be laid over them: the pages' own content is never rewritten."""
        import pikepdf
        pn, dn = self.pn, self.dn
        band = {"left": 36, "right": 36, "header": ANNEXURE_PAGE_NUMBER_BAND, "footer": ANNEXURE_PAGE_NUMBER_BAND}
        entries = self.plan[start:stop]
        firsts = [k for k, e in enumerate(entries) if e[4] is not None]
        with fitz.open() as ov:
            for k, e in enumerate(entries):
                if e[5]:  # only the last page of all goes without a number
                    width, height = _displayed_size(out.pages[k])
                    ov.new_page(width=width, height=height)
            stamp_page_numbers(ov, pn, band, offset=start)
            if firsts:
                stamp_doc_numbers(ov, dn, pn, band, firsts, first_doc=entries[firsts[0]][4])
            return pikepdf.open(io.BytesIO(ov.tobytes(garbage=4, deflate=True)))  # duplicate fonts merged

    def jpeg(self, i):
        """Page `i` as the picture the Word export shows it as."""
        one, opened = self.pdf(i, i + 1)
        buf = io.BytesIO()
        try:
            one.save(buf)
        finally:
            for obj in [one, *opened]:
                obj.close()
        with fitz.open(stream=buf.getvalue(), filetype="pdf") as d:
            return _page_jpeg(d[0])

    def close(self):
        if self._open is not None:
            _, doc, f, _ = self._open
            self._open = None
            doc.close()
            f.close()


def _list_of_documents_front(payload, spans):
    """The List of Documents that goes ahead of the annexed pages, as a pikepdf document, or None if there is none. Its
    pages carry no numbers, and the annexure's numbering takes no account of them."""
    import pikepdf
    if not payload["listOfDocuments"]["enabled"]:
        return None
    dn, pn = payload["docNumbers"], payload["pageNumbers"]
    rows = []
    for n, (d, first, last) in enumerate(spans):
        text = (d["description"] or d["title"]).strip()
        rows.append((f"{doc_number_label(dn, n)} - {text}" if dn["enabled"] else text, annexure_page_range(first, last, pn)))
    with fitz.open(stream=list_of_documents_pdf(payload["listOfDocuments"], rows), filetype="pdf") as doc:
        return pikepdf.open(io.BytesIO(doc.tobytes(garbage=4, deflate=True)))


def _goto_link(page, rect, target, top):
    """A link annotation for the pikepdf page `page`, over `rect` (PyMuPDF page coordinates: origin top left), that
    jumps to height `top` of the page written as object `target`."""
    x0, y0, x1, y1 = (float(v) for v in page.mediabox)
    height = y1 - y0
    return (b"<< /Type /Annot /Subtype /Link /Border [ 0 0 0 ] /Rect [ %f %f %f %f ] /Dest [ %d 0 R /XYZ 0 %f null ] >>"
            % (x0 + rect.x0, y0 + height - rect.y1, x0 + rect.x1, y0 + height - rect.y0, target, top))


def _annexure_parts(draw, count, front, report, links, positions, images):
    """Yields the bytes of the annexure -- after the report's pages, when `report` is given -- a segment at a time. The
    annexed pages are written first, then what goes ahead of them: the order of the objects in a PDF is free."""
    out = export_stream.PdfJoin(images)
    yield from out.head()
    report_pages = []
    if report is not None:
        if len(report.pages) % 2:
            # The annexure starts on the front of a sheet when printed double-sided.
            report.add_blank_page(page_size=_displayed_size(report.pages[-1]))
        report_pages = [(page.obj, out.reserve()) for page in report.pages]
    front_pages = [(page.obj, out.reserve()) for page in front.pages] if front is not None else []
    annexed = [out.reserve() for _ in range(count)]
    targets = dict(enumerate(annexed))
    tops = []  # the height of each annexed page's top edge
    for start in range(0, count, ANNEXURE_SEGMENT):
        segment, opened = draw(start, min(start + ANNEXURE_SEGMENT, count), link_pages=True)
        try:
            tops += [float(page.mediabox[3]) for page in segment.pages]
            pages = [(page.obj, annexed[start + k]) for k, page in enumerate(segment.pages)]
            yield from out.pages(segment, pages, targets=targets)
        finally:
            for obj in [segment, *opened]:
                obj.close()
        fitz.TOOLS.store_shrink(100)
    if front is not None:
        yield from out.pages(front, front_pages)
    if report is not None:
        added = collections.defaultdict(list)
        for pno, key, rect in links or []:
            doc_id, page = key.rsplit(":", 1)
            target = (positions or {}).get((doc_id, int(page)))
            if target is not None:
                added[report_pages[pno][1]].append(_goto_link(report.pages[pno], rect, annexed[target], tops[target]))
        yield from out.pages(report, report_pages, links=added)
    yield from out.finish([number for _, number in report_pages + front_pages] + annexed)


def _annexure_stream(payload, report=None, links=None, positions=None, turn=None, images=None):
    """A streamed response body (a _Stream) for the annexure -- appended to `report` (the report's open pikepdf
    document, which this closes) when given, with `links` ((page index in the report, "<document id>:<page>", rect))
    turned into jumps to the annexed pages, and the report's pictures (`images`, an export_stream.PdfImages) put in
    as it is written. Keeps the turn (`turn`, or one taken here) until the body is closed. Raises _NeedWholeDocument
    (turn given back, report closed) if qpdf can't read a source."""
    turn = turn or _Turn()
    try:
        plan, spans = _annexure_plan(payload)
        front = _list_of_documents_front(payload, spans)
    except BaseException:
        if report is not None:
            report.close()
        turn.release()
        raise
    drawer = _AnnexurePages(plan, payload)
    pages_drawn = _as_this_user(drawer.pdf)
    progress = download_progress.current()

    def draw(start, end, **options):
        progress.step("Adding annexed pages", start, len(plan))
        drawn = pages_drawn(start, end, **options)
        progress.step("Adding annexed pages", end, len(plan))
        return drawn
    parts = lambda: export_stream.in_chunks(_annexure_parts(draw, len(plan), front, report, links, positions, images))
    return _Stream(parts, [obj for obj in (drawer, front, report) if obj is not None], release=turn.release)


def _annexure_page_images(payload):
    """([(width, height in points, load)], to_close) for the annexure's pages as pictures: load() draws a page when the
    Word file reaches it. Raises _NeedWholeDocument if qpdf can't open a source."""
    plan, _ = _annexure_plan(payload)
    drawer = _AnnexurePages(plan, payload)
    draw = _as_this_user(drawer.jpeg)
    progress = download_progress.current()

    def load(i):
        progress.step("Turning annexed pages into images", i + 1, len(plan))
        return draw(i)
    return [(*entry[3], functools.partial(load, i)) for i, entry in enumerate(plan)], [drawer]


def _annexure_page_images_whole(payload):
    """As _annexure_page_images, for a source qpdf cannot open: from the annexure built whole in memory. The caller
    must have its turn."""
    doc = fitz.open(stream=_annexure_pdf_bytes_locked(payload), filetype="pdf")
    return [(page.rect.width, page.rect.height, functools.partial(lambda n: _page_jpeg(doc[n]), page.number))
            for page in doc], [doc]


def _annexure_pdf_bytes_whole(payload):
    """The original whole-document builder, kept as the fallback for a PDF qpdf cannot open. Holds whole
    documents in memory, so one at a time."""
    with _heavy_lock:
        return _annexure_pdf_bytes_locked(payload)


def _annexure_pdf_bytes_locked(payload):
    out = fitz.open()
    mode = guest_annotation_mode(payload["annotations"])
    first_pages = []  # index in `out` of each document's first page
    spans = []  # (document, first, last index in `out`) of each document with pages
    try:
        for d in payload["documents"]:
            pdf_bytes, _ = _get_pdf_bytes(d["id"], d["type"])
            with fitz.open(stream=pdf_bytes, filetype="pdf") as src:
                pages = annexure_selected_pages(d, src.page_count)
                if mode != "none":
                    for n, raw_anns in storage.get_all_annotations(d["id"]).items():
                        if n.isdigit() and 1 <= int(n) <= src.page_count:
                            draw_annotations_on_page(src[int(n) - 1], annexure_annotations_to_draw(raw_anns, mode), src[int(n) - 1].rect)
                if pages:
                    first_pages.append(out.page_count)
                    spans.append((d, out.page_count, out.page_count + len(pages) - 1))
                for p in pages:
                    out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
                if pages and annexure_doc_padding(len(pages), payload["pageNumbers"]):
                    last = out[-1].rect
                    out.new_page(-1, width=last.width, height=last.height)
        pn = payload["pageNumbers"]
        band = {"left": 36, "right": 36, "header": ANNEXURE_PAGE_NUMBER_BAND, "footer": ANNEXURE_PAGE_NUMBER_BAND}
        stamp_page_numbers(out, pn, band)
        stamp_doc_numbers(out, payload["docNumbers"], pn, band, first_pages)
        if payload["listOfDocuments"]["enabled"]:
            # Added after the stamping, so its pages stay unnumbered and the annexure's numbering is unchanged.
            dn = payload["docNumbers"]
            rows = []
            for n, (d, first, last) in enumerate(spans):
                text = (d["description"] or d["title"]).strip()
                rows.append((f"{doc_number_label(dn, n)} - {text}" if dn["enabled"] else text, annexure_page_range(first, last, pn)))
            with fitz.open(stream=list_of_documents_pdf(payload["listOfDocuments"], rows), filetype="pdf") as front:
                out.insert_pdf(front, start_at=0)
        data = out.tobytes(garbage=4, deflate=True)
    finally:
        out.close()
    return data


@app.route("/api/report/<report_id>/annexure/refs")
def api_report_annexure_refs(report_id):
    """The current text of each annexure reference the report editor can show, by document id and source page."""
    check_report_id(report_id)
    require_role("report", report_id, "viewer")
    texts, _, _, meta = annexure_ref_data(report_id)
    return jsonify({"texts": texts, "meta": meta})


@app.route("/api/report/<report_id>/annexure/export")
def api_report_annexure_export(report_id):
    """The saved annexure as one PDF: the annexed documents' pages, in order."""
    check_report_id(report_id)
    require_role("report", report_id)
    report = storage.get_report(report_id)
    if report is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)
    saved = storage.get_annexure(report_id)
    payload = _annexure_payload(report_id, saved)
    if not payload["documents"]:
        raise DocumentError("The annexure is empty — add a document before downloading", 400)
    try:
        body = _annexure_stream(payload)  # streamed: the PDF is never assembled whole in memory
    except _NeedWholeDocument:
        app.logger.warning("qpdf could not open a source of report %s's annexure; building it in memory", report_id, exc_info=True)
        body = _annexure_pdf_bytes_whole(payload)

    log_activity("download", "report", report_id, "Annexure PDF")
    resp = Response(body, mimetype="application/pdf")
    resp.headers["Cache-Control"] = "no-store"
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", report["name"] or report_id).strip("-") or report_id
    resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}-annexure.pdf"'
    return resp


def _annexure_list_rows(payload):
    """The List of Documents rows [(particulars, page range)] for the annexure payload's documents that have pages."""
    dn, pn = payload["docNumbers"], payload["pageNumbers"]
    rows = []
    shown = 0  # annexure pages laid out so far, across documents
    counts = _page_counts(payload["documents"])
    for d in payload["documents"]:
        count = len(annexure_selected_pages(d, counts[d["id"]]))
        if count:
            text = (d["description"] or d["title"]).strip()
            rows.append((f"{doc_number_label(dn, len(rows))} - {text}" if dn["enabled"] else text,
                         annexure_page_range(shown, shown + count - 1, pn)))
            shown += count + annexure_doc_padding(count, pn)
    return rows


@app.route("/api/report/<report_id>/annexure/list.docx")
def api_report_annexure_list_docx(report_id):
    """The annexure's List of Documents as a Word file (whether or not the PDF includes it)."""
    check_report_id(report_id)
    require_role("report", report_id)
    report = storage.get_report(report_id)
    if report is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)
    payload = _annexure_payload(report_id, storage.get_annexure(report_id))
    if not payload["documents"]:
        raise DocumentError("The annexure is empty — add a document before downloading", 400)

    rows = _annexure_list_rows(payload)

    data = list_of_documents_docx(annexure_list_context(report, include_doc=True), rows)
    log_activity("download", "report", report_id, "List of documents (Word)")
    resp = Response(data, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    resp.headers["Cache-Control"] = "no-store"
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", report["name"] or report_id).strip("-") or report_id
    resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}-list-of-documents.docx"'
    return resp


def _report_with_annexure_whole(pdf_bytes, payload, links, positions, total):
    """The report PDF with the annexure merged in and its snippet links added, all in memory (the fallback
    for a source PDF that qpdf cannot open)."""
    annex_bytes = _annexure_pdf_bytes_locked(payload)  # the caller has its turn
    with fitz.open(stream=pdf_bytes, filetype="pdf") as merged, fitz.open(stream=annex_bytes, filetype="pdf") as annex:
        if merged.page_count % 2:
            last = merged[-1].rect  # the annexure starts on the front of a sheet when printed double-sided
            merged.new_page(-1, width=last.width, height=last.height)
        report_pages = merged.page_count
        front = annex.page_count - total  # the List of Documents, ahead of the annexed pages
        merged.insert_pdf(annex)
        for pno, key, rect in links:
            doc_id, page = key.rsplit(":", 1)
            target = positions.get((doc_id, int(page)))
            if target is not None:
                merged[pno].insert_link({"kind": fitz.LINK_GOTO, "from": rect, "page": report_pages + front + target,
                                         "to": fitz.Point(0, 0)})
        return merged.tobytes(garbage=4, deflate=True)


def _report_pdf(data, doc_json, title, refs, linked, images=None):
    """The report alone as (PDF bytes, links): see render_report_pdf. Without an annexure to follow (`linked` false) it
    is made an even number of pages, and links is None. Pictures go in as stand-ins of `images`, if given."""
    texts, meta = refs
    links = [] if linked else None
    pdf_bytes = render_report_pdf(title, inline_doc_images(resolve_snippet_refs(doc_json, texts, linked, meta), images),
                                  data.get("margins"), data.get("pageNumbers"), links)
    if not linked:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            if doc.page_count % 2:  # an even number of pages, so the report ends on the back of a sheet
                last = doc[-1].rect
                doc.new_page(-1, width=last.width, height=last.height)
                pdf_bytes = doc.tobytes(garbage=4, deflate=True)
    return pdf_bytes, links


def _report_pdf_body(report_id, data, doc_json, title, turn):
    """The body of the report's PDF export: streamed where it can be, with its pictures loaded as they are written.
    The turn is given back when the body has been sent, or here if it is all built already."""
    import pikepdf
    payload, positions, total = None, {}, 0
    if request.args.get("annexures") == "1":
        texts, positions, total, meta = annexure_ref_data(report_id)
        payload = _annexure_payload(report_id, storage.get_annexure(report_id))
    else:
        texts, meta = document_ref_data(doc_json)
    # Snippets link to their annexure page only when the annexure is part of the file.
    linked = bool(payload and payload["documents"])
    images = export_stream.PdfImages()
    pdf_bytes, links = _report_pdf(data, doc_json, title, (texts, meta), linked, images)
    report = pikepdf.open(io.BytesIO(pdf_bytes))
    if images and not images.mark(report):
        app.logger.warning("Report %s: not every picture's stand-in was found; building it with the pictures in memory", report_id)
        report.close()
        images = None
        pdf_bytes, links = _report_pdf(data, doc_json, title, (texts, meta), linked)
        report = pikepdf.open(io.BytesIO(pdf_bytes))
    if not linked:
        chunks = (lambda: images.stream(report)) if images else (lambda: _stream_pikepdf(report))
        return _Stream(chunks, [report], release=turn.release)
    try:
        return _annexure_stream(payload, report=report, links=links, positions=positions, turn=turn, images=images)
    except _NeedWholeDocument:
        app.logger.warning("qpdf could not open a source of report %s's annexure; building it in memory", report_id, exc_info=True)
    turn = _Turn()  # _annexure_stream gave it back
    try:
        if images:
            pdf_bytes, links = _report_pdf(data, doc_json, title, (texts, meta), linked)
        return _report_with_annexure_whole(pdf_bytes, payload, links, positions, total)
    finally:
        turn.release()


@app.route("/api/report/<report_id>/export")
def api_report_export(report_id):
    check_report_id(report_id)
    require_role("report", report_id)
    data = storage.get_report(report_id)
    if data is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)

    title = data.get("name") or report_id
    doc_json = data.get("doc")
    if doc_json is None:
        raise DocumentError("This report was saved by an older editor version — open and save it once to upgrade it before exporting", 400)
    if not doc_json.get("content"):
        raise DocumentError("Report is empty — add some content before exporting", 400)

    turn = _Turn()  # one export at a time: each needs a good part of this server's memory
    try:
        body = _report_pdf_body(report_id, data, doc_json, title, turn)
    except BaseException:
        turn.release()
        raise
    log_activity("download", "report", report_id, "PDF" + (" with annexures" if request.args.get("annexures") == "1" else ""))
    resp = Response(body, mimetype="application/pdf")
    resp.headers["Cache-Control"] = "no-store"
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-") or report_id
    resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}.pdf"'
    return resp


@app.route("/api/report/<report_id>/export.docx")
def api_report_export_docx(report_id):
    check_report_id(report_id)
    require_role("report", report_id)
    data = storage.get_report(report_id)
    if data is None:
        raise DocumentError(f"No report with id {report_id!r}", 404)

    title = data.get("name") or report_id
    doc_json = data.get("doc")
    if doc_json is None:
        raise DocumentError("This report was saved by an older editor version — open and save it once to upgrade it before exporting", 400)
    if not doc_json.get("content"):
        raise DocumentError("Report is empty — add some content before exporting", 400)

    # The annexed pages follow the report as images, as in the PDF, unless left out with ?annexures=0.
    if request.args.get("annexures") == "0":
        payload = {"documents": [], "listOfDocuments": {"enabled": False}}
        texts, meta = document_ref_data(doc_json)
        refs = texts, False, meta
    else:
        payload = _annexure_payload(report_id, storage.get_annexure(report_id))
        refs = annexure_ref_texts_meta(report_id)
    # The List of Documents is added as editable text, so the PDF behind the annexure images leaves it out.
    list_of_documents = None
    if payload["documents"] and payload["listOfDocuments"]["enabled"]:
        list_of_documents = (annexure_list_context(data, include_doc=True), _annexure_list_rows(payload))
        payload["listOfDocuments"]["enabled"] = False
    images = export_stream.DocxImages()
    turn = _Turn()  # one export at a time
    to_close = []
    try:
        pages = None
        if payload["documents"]:
            try:
                pages, to_close = _annexure_page_images(payload)
            except _NeedWholeDocument:
                app.logger.warning("qpdf could not open a source of report %s's annexure; building it in memory", report_id, exc_info=True)
                pages, to_close = _annexure_page_images_whole(payload)
        skeleton = render_report_docx(
            title, inline_doc_images(resolve_snippet_refs(doc_json, *refs), images),
            data.get("margins"), data.get("pageNumbers"), pages, list_of_documents, images)
    except BaseException:
        for obj in to_close:
            obj.close()
        turn.release()
        raise

    log_activity("download", "report", report_id, "Word" + (" without annexures" if request.args.get("annexures") == "0" else ""))
    resp = Response(
        _Stream(lambda: images.stream(skeleton), to_close, release=turn.release),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    resp.headers["Cache-Control"] = "no-store"
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-") or report_id
    resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}.docx"'
    return resp


@app.route("/api/source-documents")
def api_source_documents():
    return jsonify(list_source_docs())


CONSUMER_NUMBER_RE = re.compile(r"(?:DC|SC|NC)/|/(?:CC|FA|RP|EA|RA|MA)/", re.I)  # a consumer commission's case numbers


def _tracker_case(case_number, with_court=True) -> dict | None:
    """What the case tracker holds about the case with this number, or None (not in it, or the tracker is not
    mounted or fails: a new case is then just made without the details)."""
    if case_tracker_viewer is None:
        return None
    try:
        return case_tracker_viewer.case_prefill(case_number, with_court=with_court)
    except Exception:
        app.logger.exception("case tracker lookup of %r", case_number)
        return None


def _hearings_by_user(hearings):
    """What the user can change on hearing cards (everything but the tracker's order text), to tell whether a save changed them."""
    return [(h["id"], h.get("date", ""), h.get("title", ""), h.get("summary", ""),
             tuple(d["doc_id"] for d in h.get("submitted_docs", [])), tuple(d["doc_id"] for d in h.get("received_docs", [])))
            for h in hearings]


def merge_tracker_hearings(hearings, tracker_hearings, synced_dates):
    """The case's hearing cards brought up to date with the case tracker's hearings. Returns (cards, tracker dates, changed).
    A tracker hearing on a date that already has a card (one the user made, or one made from the tracker before) only sets
    that card's order_text: no second card, and nothing the user wrote (date, title, summary, documents) is touched. A date
    with no card gets a new one (title from the tracker, empty summary), placed among the dated cards -- unless the tracker
    was consulted about that date before (it is in `synced_dates`), which means the user deleted that card, and it stays
    deleted. Cards the tracker has nothing for are left as they are."""
    cards = [dict(h) for h in hearings]
    by_date = {}
    for h in cards:
        if h.get("date"):
            by_date.setdefault(h["date"], h)
    synced = set(synced_dates)
    changed = False
    for t in tracker_hearings:
        day, text = t["date"], t["order_text"][:HEARING_MAX_ORDER_TEXT_CHARS]
        card = by_date.get(day)
        if card is not None:
            if card.get("order_text", "") != text:
                card["order_text"] = text
                changed = True
        elif day not in synced:
            card = {"id": uuid.uuid4().hex[:12], "date": day, "title": t["title"], "summary": "", "order_text": text,
                    "submitted_docs": [], "received_docs": []}
            cards.insert(next((i for i, h in enumerate(cards) if (h.get("date") or "") > day), len(cards)), card)
            by_date[day] = card
            changed = True
        synced.add(day)
    return cards, sorted(synced), changed or synced != set(synced_dates)


def sync_case_with_tracker(case_id, case, role):
    """Once the user has pulled the tracker's hearings into a case (api_case_tracker_hearings), they are kept up to date: this
    refreshes the case's hearing cards from the tracker when the case is opened (see merge_tracker_hearings), if the user
    may edit it and its number is still one the tracker knows; returns the case as it now is."""
    if ROLE_RANK[role] < ROLE_RANK["editor"] or not case.get("case_number") or case.get("tracker_dates") is None:
        return case
    known = _tracker_case(case["case_number"], with_court=False)
    if not known:
        return case
    cards, dates, changed = merge_tracker_hearings(case.get("hearings", []), known["hearings"], case.get("tracker_dates", []))
    if not changed:
        return case
    try:
        storage.apply_tracker_hearings(case_id, cards, dates)
        return storage.get_case(case_id) or case
    except Exception:
        app.logger.exception("refreshing case %s from the case tracker", case_id)
        return case


def tracker_extras(case) -> dict:
    """What the case tracker says that the case does not store, to show beside the hearings: "next_hearing" (the date the case is
    next listed for, ISO; "" when unknown, already past, or the case is not in the tracker), "next_stage" (what that hearing is
    for) and "hearing_stages" ({date: what the hearing was listed for})."""
    known = _tracker_case(case["case_number"], with_court=False) if case.get("case_number") else None
    known = known or {}
    nxt = known.get("next_hearing", "")
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()  # the courts' day (IST)
    if nxt < today:  # a date that has passed is not "next"
        nxt = ""
    return {"next_hearing": nxt, "next_stage": known.get("next_stage", "") if nxt else "",
            "hearing_stages": {h["date"]: h["stage"] for h in known.get("hearings", []) if h.get("stage")}}


def tracker_hearings_on_offer(case, role) -> int:
    """How many hearings the case tracker has for a case whose hearings the user has not pulled in yet (0: nothing to offer,
    because they have been, the case is not in the tracker, or the user cannot edit the case)."""
    if ROLE_RANK[role] < ROLE_RANK["editor"] or not case.get("case_number") or case.get("tracker_dates") is not None:
        return 0
    known = _tracker_case(case["case_number"], with_court=False)
    return len(known["hearings"]) if known else 0


def default_case_name(case_number, known) -> str:
    """A title for a new case made from its number alone: "KMC case" or "CPA case" (the consumer commissions), by what the
    tracker says or else by how the number looks; otherwise a placeholder to complete."""
    if known:
        return f"{known['court_label']} case"
    if case_number.upper().startswith("KMC"):
        return "KMC case"
    if CONSUMER_NUMBER_RE.search(case_number):
        return "CPA case"
    return "Case before the ..."


@app.route("/api/case-tracker/suggest")
def api_case_tracker_suggest():
    """Case numbers in the case tracker that contain ?q= (for the new-case box); signed-in accounts only, like the tracker."""
    if case_tracker_viewer is None or g.user is None or g.user.is_guest:
        return jsonify([])
    try:
        return jsonify(case_tracker_viewer.suggest_cases(request.args.get("q", "")))
    except Exception:
        app.logger.exception("case tracker suggestions")
        return jsonify([])


@app.route("/api/allegation-cases/order", methods=["POST"])
def api_allegation_cases_order():
    body = request.get_json(silent=True) or {}
    raw_order = body.get("order")
    if not isinstance(raw_order, list):
        raise DocumentError("order must be a list of case ids", 400)
    accessible = {c["id"] for c in storage.list_cases(g.user.id)}
    order = []
    for cid in raw_order[:2000]:
        if isinstance(cid, str) and cid in accessible and cid not in order:
            order.append(cid)
    storage.set_case_order(g.user.id, order)
    return jsonify({"order": order})


@app.route("/api/allegation-cases", methods=["GET", "POST"])
def api_allegation_cases():
    if request.method == "GET":
        allegation_counts = storage.count_allegations_by_case()
        # ?default_cause=1: only the cases under the user's default cause
        # (the one picked in the title bar), which is what the cases and
        # allegations workspaces show -- or, working in a collaborator's account,
        # all of theirs that the user can reach.
        viewing = viewing_owner_id() if request.args.get("default_cause") else None
        only_cause = resolve_default_cause_id(create=False) if request.args.get("default_cause") and viewing is None else None
        items = []
        for case in storage.list_cases(g.user.id):
            if only_cause and case["cause_id"] != only_cause:
                continue
            items.append({
                "id": case["id"],
                "name": case["name"] or case["id"],
                "cause_id": case["cause_id"],
                "court": case["court"],
                "case_number": case["case_number"],
                "summary": case["summary"],
                "allegation_count": allegation_counts.get(case["id"], 0),
                "hearing_count": len(case["hearings"]),
                "role": case["role"],
                "created_at": case["created_at"],
                "updated_at": case["updated_at"],
            })
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        # The user's own drag order: cases they have not placed (new ones) first, then the placed ones in order.
        placed = storage.get_case_order(g.user.id)
        items.sort(key=lambda x: (x["id"] in placed, placed.get(x["id"], 0)))
        items = attach_cause_owners(attach_owners("case", items))
        if viewing is not None:
            items = [i for i in items if i.get("cause_owner_id") == viewing]
        return jsonify(items)

    body = request.get_json(silent=True) or {}
    case_number = _sanitize_text(body.get("case_number"), CASE_MAX_NUMBER_CHARS)
    if not case_number:
        raise DocumentError("A case number is required", 400)
    # A case the case tracker knows (by number, however it is spelt) is filled in from it: its canonical number,
    # court, parties and hearings.
    known = _tracker_case(case_number)
    if known:
        case_number = known["case_number"]
    name = str(body.get("name") or "").strip()[:200] or default_case_name(case_number, known)

    # A case's cause is mandatory: an explicit cause_id wins (the user must
    # be able to edit that cause), else fall back to whichever cause they
    # most recently used -- see resolve_default_cause_id, which is
    # guaranteed to return a real, editable id.
    raw_cause_id = body.get("cause_id")
    cause_id = require_creatable_cause(raw_cause_id) if raw_cause_id else resolve_default_cause_id()
    if viewing_owner_id() is None:
        storage.set_default_cause(g.user.id, cause_id)

    case_id = new_object_id()
    now = datetime.now(timezone.utc).isoformat()
    data = {
        "name": name,
        "cause_id": cause_id,
        "court": _sanitize_text(body.get("court") or (known or {}).get("court"), CASE_MAX_COURT_CHARS),
        "case_number": case_number,
        "summary": _sanitize_text(body.get("summary"), ALLEGATION_MAX_TEXT_CHARS),
        **sanitize_cause_title_settings({}, {}),
        "parties": sanitize_parties(
            [{"side": "complainant", "name": n} for n in (known or {}).get("complainants", [])]
            + [{"side": "respondent", "name": n} for n in (known or {}).get("respondents", [])], []),
        "hearings": [],  # the tracker's hearings are pulled in when the user asks: see api_case_tracker_hearings
        "created_at": now,
        "updated_at": now,
    }
    storage.save_case(case_id, data, owner_id=g.user.id, actor_id=acting_user_id())
    return jsonify({"id": case_id, **attach_cause_owners([data])[0]})


@app.route("/api/allegation-case/<case_id>/hearing-alerts", methods=["PUT"])
def api_case_hearing_alerts(case_id):
    """Saves whether this user is emailed about this case's hearings: their own setting, so viewing the case is enough."""
    check_report_id(case_id)
    require_role("case", case_id)
    on = (request.get_json(silent=True) or {}).get("on")
    if not isinstance(on, bool):
        return jsonify({"error": "on must be true or false"}), 400
    storage.set_case_alerts(g.user.id, case_id, on)
    return jsonify({"on": on})


@app.route("/api/allegation-case/<case_id>/tracker-hearings", methods=["POST"])
def api_case_tracker_hearings(case_id):
    """The "Pull in hearings from the case tracker" button: adds the tracker's hearings to the case's hearing cards (a card
    the user already made for a date only gets its order text) and from then on they are kept in sync when the case is
    opened (sync_case_with_tracker). Returns the case as GET does."""
    check_report_id(case_id)
    role = require_role("case", case_id, "editor")
    existing = storage.get_case(case_id)
    if existing is None:
        raise DocumentError(f"No case with id {case_id!r}", 404)
    known = _tracker_case(existing["case_number"], with_court=False) if existing.get("case_number") else None
    if known is None:
        raise DocumentError("This case is not in the case tracker", 404)
    cards, dates, _ = merge_tracker_hearings(existing.get("hearings", []), known["hearings"], existing.get("tracker_dates") or [])
    storage.apply_tracker_hearings(case_id, cards, dates, edited=False)  # not edited since this pull: "Delete all hearings" is on offer
    log_activity("save", "case", case_id)
    case = storage.get_case(case_id)
    return jsonify({**attach_item_creators(case, ("hearings",)), "role": role, "tracker_hearings_on_offer": 0,
                    **tracker_extras(case)})


@app.route("/api/allegation-case/<case_id>/hearings", methods=["DELETE"])
def api_case_delete_hearings(case_id):
    """The "Delete all hearings" button, for a case that had the wrong hearings pulled in: removes every hearing card (with the
    documents linked to them -- the documents themselves stay) and forgets the tracker pull, so the case is offered it again.
    Returns the case as GET does."""
    check_report_id(case_id)
    role = require_role("case", case_id, "editor")
    if storage.get_case(case_id) is None:
        raise DocumentError(f"No case with id {case_id!r}", 404)
    storage.delete_all_hearings(case_id)
    log_activity("save", "case", case_id, "deleted all hearings")
    case = sync_case_with_tracker(case_id, storage.get_case(case_id), role)  # (not pulled any more: only works out the offer)
    return jsonify({**attach_item_creators(case, ("hearings",)), "role": role,
                    "tracker_hearings_on_offer": tracker_hearings_on_offer(case, role)})


@app.route("/api/allegation-case/<case_id>", methods=["GET", "POST", "DELETE"])
def api_allegation_case(case_id):
    check_report_id(case_id)
    role = require_role("case", case_id, {"GET": "viewer", "DELETE": "owner"}.get(request.method, "editor"))
    existing = storage.get_case(case_id)
    if existing is None:
        raise DocumentError(f"No case with id {case_id!r}", 404)

    if request.method == "GET":
        log_activity("view", "case", case_id)
        existing = sync_case_with_tracker(case_id, existing, role)
        # The Case details page's "Email me about hearings" switch (guests are not emailed, so they get none).
        alerts = {} if g.user.is_guest else {"email_alerts": case_id not in storage.case_alerts_off(g.user.id)}
        return jsonify({**attach_item_creators(existing, ("hearings",)), "role": role, **alerts,
                        "tracker_hearings_on_offer": tracker_hearings_on_offer(existing, role),
                        **tracker_extras(existing)})

    if request.method == "DELETE":
        storage.delete_case(case_id)
        return jsonify({"ok": True})

    body = request.get_json(silent=True) or {}
    name = str(body.get("name", existing.get("name", ""))).strip()[:200]
    if not name:
        raise DocumentError("A case name is required", 400)

    # A case's cause is mandatory. Keeping its current cause needs no
    # further check; moving it under a different one needs edit access to
    # that cause, just like creating a case there would.
    cause_id = body.get("cause_id", existing["cause_id"]) or existing["cause_id"]
    if cause_id != existing["cause_id"]:
        require_creatable_cause(cause_id)
        storage.set_default_cause(g.user.id, cause_id)

    existing_doc_ids = {
        d["doc_id"] for h in existing.get("hearings", []) for d in h["submitted_docs"] + h["received_docs"]
    }

    # Each caller (the allegations editor, the cases workspace) only ever
    # sends the fields it owns -- falling back to the value already saved
    # for everything else (via dict.get's default, not truthiness) means one
    # page's save can never clobber the other's data.
    data = {
        "name": name,
        "cause_id": cause_id,
        "court": _sanitize_text(body.get("court", existing.get("court", "")), CASE_MAX_COURT_CHARS),
        "case_number": _sanitize_text(body.get("case_number", existing.get("case_number", "")), CASE_MAX_NUMBER_CHARS),
        "summary": _sanitize_text(body.get("summary", existing.get("summary", "")), ALLEGATION_MAX_TEXT_CHARS),
        **sanitize_cause_title_settings(body, existing),
        "parties": sanitize_parties(body.get("parties"), existing.get("parties", [])),
        "hearings": sanitize_hearings(body.get("hearings", existing.get("hearings", [])),
                                      linkable_ids("source", existing_doc_ids)),
        "created_at": existing.get("created_at", datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    # The order text belongs to the case tracker's sync: whatever a client sends back is dropped for what is stored.
    stored_order_text = {h["id"]: h.get("order_text", "") for h in existing.get("hearings", [])}
    for h in data["hearings"]:
        h["order_text"] = stored_order_text.get(h["id"], "")
    storage.save_case(case_id, data, actor_id=acting_user_id())
    if data["case_number"] != existing.get("case_number"):
        storage.reset_tracker_dates(case_id)  # another case: its tracker hearings are not the ones pulled in
    elif _hearings_by_user(data["hearings"]) != _hearings_by_user(existing.get("hearings", [])):
        storage.mark_hearings_edited(case_id)  # the user is working on the hearing cards: they have the right case
    log_activity("save", "case", case_id)
    return jsonify(data)


# ---------------------------------------------------------------------------
# API: cause title templates. Anyone can read them (the case details page
# generates a case's cause title from one); only admins manage them.
# ---------------------------------------------------------------------------

@app.route("/api/cause-title-templates", methods=["GET", "POST"])
def api_cause_title_templates():
    if request.method == "GET":
        return jsonify(storage.list_cause_title_templates())
    require_admin()
    name, body = _cause_title_template_fields(request.get_json(silent=True) or {})
    template_id = new_object_id()
    storage.save_cause_title_template(template_id, name, body)
    return jsonify({"id": template_id, "name": name, "body": body})


@app.route("/api/cause-title-template/<template_id>", methods=["PUT", "DELETE"])
def api_cause_title_template(template_id):
    require_admin()
    if template_id not in {t["id"] for t in storage.list_cause_title_templates()}:
        raise DocumentError("No such cause title template", 404)
    if request.method == "DELETE":
        storage.delete_cause_title_template(template_id)
        return jsonify({"ok": True})
    name, body = _cause_title_template_fields(request.get_json(silent=True) or {})
    storage.save_cause_title_template(template_id, name, body)
    return jsonify({"id": template_id, "name": name, "body": body})


def _cause_title_template_fields(data):
    name = _sanitize_text(data.get("name"), 200)
    # The body is a ProseMirror doc (as a JSON string, or an object) from the
    # admin page's rich-text editor.
    raw = data.get("body")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    doc = sanitize_report_doc(raw, CAUSE_TITLE_TEMPLATE_MAX_CHARS)
    if not name or not _doc_has_text(doc):
        raise DocumentError("A template needs a name and some text", 400)
    return name, json.dumps(doc, separators=(",", ":"))


def _doc_has_text(node):
    if node.get("type") == "text":
        return bool(node.get("text", "").strip())
    return any(_doc_has_text(c) for c in node.get("content", []))


# ---------------------------------------------------------------------------
# API: causes -- just a title each (managed from the Cases page's cause
# dropdown). A cause can only be deleted once it has no cases or allegations.
# ---------------------------------------------------------------------------

@app.route("/api/causes", methods=["GET", "POST"])
def api_causes():
    if request.method == "GET":
        items = []
        for cause in storage.list_causes(g.user.id):
            items.append({
                "id": cause["id"],
                "title": cause["title"] or cause["id"],
                "role": cause["role"],
                "created_at": cause["created_at"],
                "updated_at": cause["updated_at"],
            })
        # Causes holding something shared with the user, though not the cause itself: just their names.
        for cause in storage.list_cause_names_only(g.user.id):
            items.append({"id": cause["id"], "title": cause["title"] or cause["id"], "role": "name",
                          "created_at": cause["created_at"], "updated_at": cause["updated_at"]})
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return jsonify(attach_owners("cause", items))

    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "").strip()[:ALLEGATION_MAX_TITLE_CHARS]
    if not title:
        raise DocumentError("A cause title is required", 400)

    cause_id = new_object_id()
    now = datetime.now(timezone.utc).isoformat()
    data = {"title": title, "created_at": now, "updated_at": now}
    storage.save_cause(cause_id, data, owner_id=g.user.id)
    return jsonify({"id": cause_id, **data})


@app.route("/api/cause/<cause_id>", methods=["GET", "POST", "DELETE"])
def api_cause(cause_id):
    check_report_id(cause_id)
    role = require_role("cause", cause_id, {"GET": "viewer", "DELETE": "owner"}.get(request.method, "editor"))
    existing = storage.get_cause(cause_id)
    if existing is None:
        raise DocumentError(f"No cause with id {cause_id!r}", 404)

    if request.method == "GET":
        log_activity("view", "cause", cause_id)
        return jsonify({**existing, "role": role})

    if request.method == "DELETE":
        # Another cause takes over as the default (if this was it) and as the
        # home of any report/source whose only association was this cause.
        fallback_cause_id = resolve_default_cause_id(create=False, exclude_cause_id=cause_id)
        if not fallback_cause_id:
            raise DocumentError("Cannot delete your last remaining cause", 400)
        memory = ai_memory.file_of(cause_id, g.user.id)  # whose it was can't be told once the cause is gone
        try:
            storage.delete_cause(cause_id, fallback_cause_id, g.user.id)
        except psycopg2.errors.ForeignKeyViolation:
            raise DocumentError("The replacement cause was just deleted; try again", 409)
        storage.get_storage_backend().delete(memory)
        return jsonify({"ok": True})

    body = request.get_json(silent=True) or {}
    title = str(body.get("title", existing.get("title", ""))).strip()[:ALLEGATION_MAX_TITLE_CHARS]
    if not title:
        raise DocumentError("A cause title is required", 400)

    data = {
        "title": title,
        "created_at": existing.get("created_at", datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    storage.save_cause(cause_id, data)
    log_activity("save", "cause", cause_id)
    return jsonify(data)


@app.route("/api/cause/<cause_id>/delete-blocker")
def api_cause_delete_blocker(cause_id):
    """{"reason": why this cause can't be deleted right now, or null} -- so the UI can say so
    instead of asking for a confirmation that would only be refused."""
    check_report_id(cause_id)
    require_role("cause", cause_id, "owner")
    return jsonify({"reason": storage.cause_delete_blocker(cause_id, g.user.id)})


# ---------------------------------------------------------------------------
# API: global allegations (each optionally linked to one or more cases)
# ---------------------------------------------------------------------------

@app.route("/api/allegations", methods=["GET", "POST"])
def api_allegations():
    if request.method == "GET":
        # ?default_cause=1: only the allegations under the user's default
        # cause (the one picked in the title bar).
        if request.args.get("default_cause"):
            viewing = viewing_owner_id()
            if viewing is not None:  # a collaborator's account: all of theirs that the user can reach
                return jsonify([a for a in with_allegation_roles(visible_allegations()) if a.get("cause_owner_id") == viewing])
            only_cause = resolve_default_cause_id(create=False)
            return jsonify(with_allegation_roles(storage.list_allegations({only_cause})) if only_cause else [])
        return jsonify(with_allegation_roles(visible_allegations()))

    body = request.get_json(silent=True) or {}
    # An allegation belongs to a cause, and is created either under a case the
    # user can edit (it goes in that case's cause and is linked to the case --
    # editing a case includes creating its allegations), or under an
    # explicit cause_id (the user must be able to create in it), else their
    # default cause.
    raw_cause_id = body.get("cause_id")
    raw_case_id = body.get("case_id")
    case_ids = body.get("case_ids")
    if not raw_cause_id and not raw_case_id and viewing_owner_id() is not None:
        # In a collaborator's account, new allegations go in the picked cause.
        target = creation_target()
        if target is None:
            resolve_default_cause_id()  # raises: nothing to create in
        raw_cause_id = target[1]
    if raw_case_id:
        check_report_id(raw_case_id)
        require_role("case", raw_case_id, "editor")
        cause_id = storage.get_case(raw_case_id)["cause_id"]
        case_ids = [raw_case_id] + [c for c in (case_ids if isinstance(case_ids, list) else []) if c != raw_case_id]
    else:
        cause_id = require_addable_cause(raw_cause_id) if raw_cause_id else resolve_default_cause_id()
    allegation_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat()
    allowed_report_ids = linkable_ids("report")
    inculpatory = sanitize_evidence_list(body.get("inculpatory"), allowed_report_ids)
    exculpatory = sanitize_evidence_list(body.get("exculpatory"), allowed_report_ids)
    valid_evidence_ids = {e["id"] for e in inculpatory} | {e["id"] for e in exculpatory}
    data = {
        "cause_id": cause_id,
        "title": _sanitize_text(body.get("title"), ALLEGATION_MAX_TITLE_CHARS),
        "description": _sanitize_text(body.get("description"), ALLEGATION_MAX_TEXT_CHARS),
        "to_prove": sanitize_to_prove_list(body.get("to_prove"), valid_evidence_ids),
        "inculpatory": inculpatory,
        "exculpatory": exculpatory,
        "case_ids": sanitize_case_ids(case_ids, editable_case_ids()),
        "created_at": now,
        "updated_at": now,
    }
    storage.save_allegation(allegation_id, data, actor_id=acting_user_id())
    storage.grant_owner("allegation", allegation_id, g.user.id)
    return jsonify({"id": allegation_id, **attach_cause_owners([data])[0]})


@app.route("/api/allegation/<allegation_id>", methods=["GET", "POST", "DELETE"])
def api_allegation_item(allegation_id):
    check_report_id(allegation_id)
    existing = storage.get_allegation(allegation_id)
    if existing is None:
        raise DocumentError(f"No allegation with id {allegation_id!r}", 404)
    require_allegation_role(existing, {"GET": "viewer", "DELETE": "owner"}.get(request.method, "editor"))

    if request.method == "GET":
        log_activity("view", "allegation", allegation_id)
        return jsonify(with_allegation_roles([existing])[0])

    if request.method == "DELETE":
        storage.delete_allegation(allegation_id)
        return jsonify({"ok": True})

    with allegations_lock:
        return _save_allegation_item(allegation_id, storage.get_allegation(allegation_id) or existing)


def _save_allegation_item(allegation_id, existing):
    body = keep_unseen(request.get_json(silent=True) or {}, existing)
    allowed_report_ids = linkable_ids(
        "report", (e["report_id"] for e in existing.get("inculpatory", []) + existing.get("exculpatory", []))
    )
    inculpatory = sanitize_evidence_list(body.get("inculpatory", existing.get("inculpatory", [])), allowed_report_ids)
    exculpatory = sanitize_evidence_list(body.get("exculpatory", existing.get("exculpatory", [])), allowed_report_ids)
    valid_evidence_ids = {e["id"] for e in inculpatory} | {e["id"] for e in exculpatory}
    # Keeping its current cause needs no check; moving it needs edit access
    # to the new one.
    cause_id = body.get("cause_id", existing["cause_id"]) or existing["cause_id"]
    if cause_id != existing["cause_id"]:
        require_creatable_cause(cause_id)
    new_case_ids = sanitize_case_ids(body.get("case_ids", existing.get("case_ids", [])),
                                     editable_case_ids() | set(existing.get("case_ids", [])))
    data = {
        "cause_id": cause_id,
        "title": _sanitize_text(body.get("title", existing.get("title", "")), ALLEGATION_MAX_TITLE_CHARS),
        "description": _sanitize_text(body.get("description", existing.get("description", "")), ALLEGATION_MAX_TEXT_CHARS),
        "to_prove": sanitize_to_prove_list(body.get("to_prove", existing.get("to_prove", [])), valid_evidence_ids),
        "inculpatory": inculpatory,
        "exculpatory": exculpatory,
        "case_ids": new_case_ids,
        "created_at": existing.get("created_at", datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    storage.save_allegation(allegation_id, data, actor_id=acting_user_id())
    log_activity("save", "allegation", allegation_id)
    return jsonify({"id": allegation_id, **data})


@app.route("/api/allegations/order", methods=["POST"])
def api_allegations_order():
    body = request.get_json(silent=True) or {}
    raw_order = body.get("order")
    if not isinstance(raw_order, list):
        raise DocumentError("order must be a list of allegation ids", 400)
    candidates = [aid for aid in raw_order[:2000] if isinstance(aid, str) and DOC_ID_RE.match(aid)]
    visible = {x["id"] for x in visible_allegations()}
    full_order = storage.set_allegation_order([aid for aid in candidates if aid in visible])
    order = [aid for aid in full_order if aid in visible]  # never echo ids the user can't see
    return jsonify({"order": order})


@app.route("/api/me/default-cause", methods=["POST"])
def api_default_cause():
    """Picking a cause in the title-bar picker makes it the user's default
    -- the cause every report/source they create is associated with, so it
    has to be one they can edit."""
    body = request.get_json(silent=True) or {}
    if viewing_owner_id() is not None:
        # In a collaborator's account the pick is a cause the user can create in or a case they can edit there, and is
        # remembered in a cookie, leaving the user's own default cause alone.
        picked = body.get("cause_id")
        if not any(t["value"] == picked for t in creation_targets(viewing_owner_id())):
            raise DocumentError("You can't create anything there", 403)
        resp = jsonify({"default_cause_id": picked})
        resp.set_cookie(VIEW_TARGET_COOKIE, picked, max_age=365 * 86400, samesite="Lax", httponly=True, path="/")
        return resp
    cause_id = require_creatable_cause(body.get("cause_id"))
    storage.set_default_cause(g.user.id, cause_id)
    return jsonify({"default_cause_id": cause_id})


# ---------------------------------------------------------------------------
# API: associating a report or source with further causes/cases (it gets
# its first association -- the creator's default cause -- when it's created). Adding or removing one needs
# edit access to both sides. The last association can't be removed, so a
# report/source always stays associated with at least one cause or case.
# ---------------------------------------------------------------------------

def _update_links(kind, object_id):
    check_report_id(object_id) if kind == "report" else check_doc_id(object_id)
    require_role(kind, object_id, "editor")
    body = request.get_json(silent=True) or {}
    target_kind, target_id = require_link_target(body, f"this {ACCESS_LABELS[kind]}", adding=request.method == "POST")
    item = storage.get_report(object_id) if kind == "report" else next(
        (d for d in storage.list_documents(g.user.id) if d["id"] == object_id), None)
    label = ACCESS_LABELS[kind]

    if request.method == "POST":
        storage.link_to(kind, object_id, target_kind, target_id)
    else:
        links = item["cause_ids"] + item["case_ids"]
        if target_id not in item[f"{target_kind}_ids"]:
            raise DocumentError(f"This {label} isn't associated with that {target_kind}", 404)
        if len(links) <= 1:
            raise DocumentError(f"A {label} must stay associated with at least one cause or case", 400)
        storage.unlink_from(kind, object_id, target_kind, target_id)
    return jsonify({"ok": True})


@app.route("/api/report/<report_id>/links", methods=["POST", "DELETE"])
def api_report_links(report_id):
    return _update_links("report", report_id)


@app.route("/api/doc/<doc_id>/links", methods=["POST", "DELETE"])
def api_doc_links(doc_id):
    return _update_links("source", doc_id)


def require_ai_user():
    """For anything that uses an AI service (OCR, and what is added later): the account must be ticked "AI user"."""
    if not g.user.ai_user:
        raise DocumentError(AI_USER_NEEDED, 403)


AI_USER_NEEDED = "Your account isn't enabled for AI features. Ask an administrator to tick \"AI user\" for you."


def require_admin():
    if not g.user.is_admin:
        raise DocumentError("You don't have permission to see this page", 403)


def require_content_creator():
    if not g.user.is_content_creator:
        raise DocumentError("You don't have permission to see this page", 403)


def require_admin_or_content_creator():
    if not (g.user.is_admin or g.user.is_content_creator):
        raise DocumentError("You don't have permission to see this page", 403)


# ---------------------------------------------------------------------------
# Admin: the Users tab (roles + per-user stats). Websites and their
# sections (db/migrations/022_content_platform.sql) are administrator-only
# too, but are edited directly on the public page (public_view).
# ---------------------------------------------------------------------------

WEBSITE_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


@app.route("/admin")
def admin_view():
    require_admin()
    return render_template("admin.html", users=storage.admin_list_users(),
                           title_templates=storage.list_cause_title_templates())


@app.route("/api/admin/ai-runs")
def api_admin_ai_runs():
    """The progress of everyone's full agentic analyses: numbers only, nothing from any case."""
    require_admin()
    def iso(value):
        return value.isoformat() if value else None
    return jsonify({"runs": [{"id": r["job_id"], "user": r["user"], "state": r["state"], "started_at": iso(r["started_at"]),
                              "updated_at": iso(r["updated_at"]), "ended_at": iso(r["ended_at"]), "stats": r["stats"]}
                             for r in storage.ai_runs()]})


@app.route("/api/admin/user/<int:user_id>/roles", methods=["PUT"])
def api_admin_user_roles(user_id):
    require_admin()
    body = request.get_json(silent=True) or {}
    is_admin = bool(body.get("is_admin"))
    is_content_creator = bool(body.get("is_content_creator"))
    if not is_admin and user_id == g.user.id and storage.count_admins() <= 1:
        raise DocumentError("You can't remove your own administrator access while you're the only administrator", 400)
    storage.set_user_roles(user_id, is_admin, is_content_creator, bool(body.get("ai_user")), bool(body.get("agent_user")))
    return jsonify({"ok": True})


@app.route("/api/admin/websites", methods=["POST"])
def api_admin_websites():
    require_admin()
    body = request.get_json(silent=True) or {}
    domain = str(body.get("domain") or "").strip().lower()
    name = str(body.get("name") or "").strip()[:100]
    tagline = str(body.get("tagline") or "").strip()[:300]
    if not WEBSITE_DOMAIN_RE.match(domain):
        raise DocumentError("Enter a valid domain, e.g. example.com", 400)
    if not name:
        raise DocumentError("A website name is required", 400)
    if storage.website_exists(domain):
        raise DocumentError("A website with that domain already exists", 409)
    storage.create_website(domain, domain, name, tagline)
    return jsonify({"id": domain, "domain": domain, "name": name, "tagline": tagline, "sections": []})


@app.route("/api/admin/website/<website_id>", methods=["POST", "DELETE"])
def api_admin_website(website_id):
    require_admin()
    if not storage.website_exists(website_id):
        raise DocumentError(f"No website with id {website_id!r}", 404)
    if request.method == "DELETE":
        storage.delete_website(website_id)
        return jsonify({"ok": True})
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()[:100]
    tagline = str(body.get("tagline") or "").strip()[:300]
    if not name:
        raise DocumentError("A website name is required", 400)
    storage.update_website(website_id, name, tagline)
    return jsonify({"ok": True})


@app.route("/api/admin/website/<website_id>/sections", methods=["POST"])
def api_admin_sections(website_id):
    require_admin()
    if not storage.website_exists(website_id):
        raise DocumentError(f"No website with id {website_id!r}", 404)
    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "").strip()[:100]
    description = str(body.get("description") or "").strip()[:500]
    if not title:
        raise DocumentError("A bucket title is required", 400)
    section_id = f"{slugify_report_name(title)}-{uuid.uuid4().hex[:6]}"
    website = next((w for w in storage.list_websites() if w["id"] == website_id), None)
    position = len(website["sections"]) if website else 0
    storage.create_section(section_id, website_id, title, description, position)
    return jsonify({"id": section_id, "title": title, "description": description, "position": position})


@app.route("/api/admin/website/<website_id>/sections/order", methods=["PUT"])
def api_admin_sections_order(website_id):
    require_admin()
    if not storage.website_exists(website_id):
        raise DocumentError(f"No website with id {website_id!r}", 404)
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise DocumentError("ids must be a list of bucket ids", 400)
    storage.reorder_sections(website_id, ids)
    return jsonify({"ok": True})


@app.route("/api/admin/article/<article_id>/move", methods=["POST"])
def api_admin_article_move(article_id):
    """Drag-and-drop of an article card between sections on the public page."""
    require_admin()
    check_report_id(article_id)
    if not storage.article_exists(article_id):
        raise DocumentError(f"No webpage with id {article_id!r}", 404)
    body = request.get_json(silent=True) or {}
    to_id = body.get("to") or None
    from_id = body.get("from") or None
    for sid in (to_id, from_id):
        if sid is not None and not (isinstance(sid, str) and storage.section_exists(sid)):
            raise DocumentError(f"No bucket with id {sid!r}", 400)
    if to_id is not None and storage.is_legal_tools_section(to_id):
        raise DocumentError("Articles can't be placed in the sign-in panel", 400)
    storage.move_article(article_id, to_id, from_id)
    return jsonify({"ok": True})


@app.route("/api/admin/section/<section_id>/order", methods=["PUT"])
def api_admin_article_order(section_id):
    """The order of the cards in a bucket of the public page."""
    require_admin()
    if not storage.section_exists(section_id):
        raise DocumentError(f"No bucket with id {section_id!r}", 404)
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list) or len(ids) > 2000 or not all(isinstance(i, str) for i in ids):
        raise DocumentError("ids must be a list of article ids", 400)
    storage.reorder_articles(section_id, ids)
    return jsonify({"ok": True})


@app.route("/api/admin/section/<section_id>", methods=["POST", "DELETE"])
def api_admin_section(section_id):
    require_admin()
    if not storage.section_exists(section_id):
        raise DocumentError(f"No bucket with id {section_id!r}", 404)
    if request.method == "DELETE":
        storage.delete_section(section_id)
        return jsonify({"ok": True})
    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "").strip()[:100]
    description = str(body.get("description") or "").strip()[:500]
    if not title:
        raise DocumentError("A bucket title is required", 400)
    position = body.get("position")
    storage.update_section(section_id, title, description, position if isinstance(position, int) else 0)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Articles workspace: a content creator's own webpages -- the same kind of
# Tiptap document a report is (sanitize_report_doc applies unchanged), just
# never paginated, and arranged into website_sections rather than causes.
# See templates/articles.html, static/src/article-editor.js.
# ---------------------------------------------------------------------------

ARTICLE_IMAGE_MAX_PIXELS = 1600
ARTICLE_IMAGE_MAX_BYTES = 200 * 1024  # a webpage's images should be quick to download
ARTICLE_THUMBNAIL_MAX_SIZE = (400, 300)  # width, height -- wherever an image is shown as a thumbnail
ARTICLE_SUMMARY_MAX_CHARS = 300
ARTICLE_MAX_SECTIONS = 50  # generous; just a sanity cap on the client's list


def require_article(article_id):
    """An article this content creator authored -- articles aren't shared,
    so there's no viewer/editor role to check, just ownership."""
    check_report_id(article_id)
    article = storage.get_article(article_id)
    if article is None or article["author_id"] != g.user.id:
        raise DocumentError(f"No webpage with id {article_id!r}", 404)
    return article


def valid_section_ids(raw):
    """The section ids from the client -- possibly across several
    websites, possibly none (an unpublished draft) -- de-duplicated;
    anything listed must name a section that actually exists."""
    if not isinstance(raw, list):
        return []
    section_ids = []
    for item in raw[:ARTICLE_MAX_SECTIONS]:
        section_id = str(item or "").strip()
        if not section_id or section_id in section_ids:
            continue
        if not storage.section_exists(section_id):
            raise DocumentError(f"No bucket with id {section_id!r}", 400)
        section_ids.append(section_id)
    return section_ids


def valid_thumbnail_image_id(raw, article_id):
    """An image id from the client, or None for "no thumbnail" -- anything
    else must be one of this article's own uploaded images."""
    image_id = str(raw or "").strip()
    if not image_id:
        return None
    image = storage.get_article_image(image_id)
    if image is None or image["article_id"] != article_id:
        raise DocumentError(f"No image with id {image_id!r} in this webpage", 400)
    return image_id


@app.route("/articles")
def articles_view():
    require_content_creator()
    article_id = request.args.get("article", "")
    if article_id:
        require_article(article_id)
    return render_template("articles.html", article_id=article_id, websites=storage.list_websites())


@app.route("/api/articles", methods=["GET", "POST"])
def api_articles():
    require_content_creator()
    if request.method == "GET":
        return jsonify(storage.list_articles(g.user.id))

    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "").strip()[:200]
    if not title:
        raise DocumentError("A title is required", 400)
    article_id = f"{slugify_report_name(title)}-{uuid.uuid4().hex[:6]}"
    now = datetime.now(timezone.utc).isoformat()
    data = {
        "title": title, "doc": {"type": "doc", "content": []}, "summary": "",
        "section_ids": [], "published": False, "thumbnail_image_id": None,
        "created_at": now, "updated_at": now,
    }
    storage.create_article(article_id, data, g.user.id)
    return jsonify({"id": article_id, **data})


@app.route("/api/article/<article_id>", methods=["GET", "POST", "DELETE"])
def api_article(article_id):
    require_content_creator()
    existing = require_article(article_id)

    if request.method == "GET":
        return jsonify(existing)
    if request.method == "DELETE":
        storage.delete_article(article_id)
        return jsonify({"ok": True})

    body = request.get_json(silent=True) or {}
    title = str(body.get("title", existing.get("title", ""))).strip()[:200]
    if not title:
        raise DocumentError("A title is required", 400)
    summary = str(body.get("summary", existing.get("summary", ""))).strip()[:ARTICLE_SUMMARY_MAX_CHARS]
    section_ids = valid_section_ids(body.get("section_ids", existing.get("section_ids")))
    published = bool(body.get("published")) and bool(section_ids)
    thumbnail_image_id = valid_thumbnail_image_id(
        body.get("thumbnail_image_id", existing.get("thumbnail_image_id")), article_id,
    )
    doc_json = sanitize_report_doc(body.get("doc", existing.get("doc")))
    data = {
        "title": title, "doc": doc_json, "summary": summary, "section_ids": section_ids,
        "published": published, "thumbnail_image_id": thumbnail_image_id,
        "created_at": existing.get("created_at", datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    storage.save_article(article_id, data)
    return jsonify(data)


@app.route("/api/article/<article_id>/images")
def api_article_images(article_id):
    require_content_creator()
    require_article(article_id)
    images = storage.list_article_images(article_id)
    for image in images:
        image["url"] = url_for("api_article_image", article_id=article_id, image_id=image["id"], thumb=1)
    return jsonify(images)


def _compress_jpeg_under(img, max_bytes):
    """Encodes `img` as JPEG, stepping quality down and, once that's not
    enough, shrinking it further, until the result is at or under
    `max_bytes` -- so an inserted image stays quick to download. Always
    terminates: dimensions shrink each round once quality bottoms out,
    which forces the loop's exit condition within a handful of rounds."""
    quality = 88
    while True:
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality)
        data = out.getvalue()
        if len(data) <= max_bytes or (quality <= 35 and max(img.size) <= 320):
            return data
        if quality > 35:
            quality -= 12
        else:
            img = img.resize((max(1, img.width * 4 // 5), max(1, img.height * 4 // 5)))
            quality = 70


def compress_uploaded_image():
    """The JPEG bytes (at most ARTICLE_IMAGE_MAX_PIXELS a side and
    ARTICLE_IMAGE_MAX_BYTES long) for the "image" file in this request --
    shared by the webpage and report editors' Image buttons."""
    upload = request.files.get("image")
    if upload is None:
        raise DocumentError("Please choose an image.", 400)
    try:
        img = Image.open(upload.stream)
        img = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise DocumentError("That file isn't an image we can read. Please choose a JPEG, PNG or GIF image.", 400)
    img.thumbnail((ARTICLE_IMAGE_MAX_PIXELS, ARTICLE_IMAGE_MAX_PIXELS))
    return _compress_jpeg_under(img, ARTICLE_IMAGE_MAX_BYTES)  # re-encoding also drops any metadata or embedded payload


@app.route("/api/article/<article_id>/image", methods=["POST"])
def api_article_image_upload(article_id):
    require_content_creator()
    require_article(article_id)
    data = compress_uploaded_image()
    image_id = uuid.uuid4().hex[:24]
    storage.create_article_image(article_id, image_id, "image/jpeg", data)
    return jsonify({"id": image_id, "url": url_for("api_article_image", article_id=article_id, image_id=image_id)})


@app.route("/api/report/<report_id>/image", methods=["POST"])
def api_report_image_upload(report_id):
    check_report_id(report_id)
    require_role("report", report_id, "editor")
    if not storage.report_exists(report_id):
        raise DocumentError(f"No report with id {report_id!r}", 404)
    data = compress_uploaded_image()
    image_id = uuid.uuid4().hex[:24]
    storage.create_report_image(report_id, image_id, "image/jpeg", data)
    return jsonify({"id": image_id, "url": url_for("api_report_image", report_id=report_id, image_id=image_id)})


REPORT_IMAGE_URL_RE = re.compile(r"^/media/report-images/([^/]+)/([^/]+)$")


def copy_report_image(src_url, dest_report_id):
    """Copies the report image at `src_url` (a /media/report-images/ URL the
    user can view) into `dest_report_id`; returns the new URL, or None if
    `src_url` isn't such an image or isn't viewable."""
    m = REPORT_IMAGE_URL_RE.match(urlsplit(src_url or "").path)
    if not m or not DOC_ID_RE.match(m.group(1)) or not DOC_ID_RE.match(m.group(2)):
        return None
    src_report, image_id = m.groups()
    if not has_role("report", src_report, "viewer"):
        return None
    image = storage.get_report_image(image_id)
    if image is None or image["report_id"] != src_report:
        return None
    new_id = uuid.uuid4().hex[:24]
    storage.create_report_image(dest_report_id, new_id, image["content_type"], image["data"])
    return url_for("api_report_image", report_id=dest_report_id, image_id=new_id)


def localize_report_images(node, dest_report_id, cache=None):
    """Returns `node` with every image that lives in another report copied
    into `dest_report_id` and re-pointed at the copy."""
    cache = {} if cache is None else cache
    if not isinstance(node, dict):
        return node
    if node.get("type") == "image":
        src = (node.get("attrs") or {}).get("src", "")
        m = REPORT_IMAGE_URL_RE.match(urlsplit(src).path)
        if m and m.group(1) != dest_report_id:
            if src not in cache:
                cache[src] = copy_report_image(src, dest_report_id)
            if cache[src]:
                return {**node, "attrs": {**node["attrs"], "src": cache[src]}}
        return node
    if "content" in node:
        return {**node, "content": [localize_report_images(c, dest_report_id, cache) for c in node["content"]]}
    return node


@app.route("/api/report/<report_id>/image/copy", methods=["POST"])
def api_report_image_copy(report_id):
    """Pasting into a report an image that belongs to another report: the
    editor asks for its own copy, so it survives the source being deleted."""
    check_report_id(report_id)
    require_role("report", report_id, "editor")
    if not storage.report_exists(report_id):
        raise DocumentError(f"No report with id {report_id!r}", 404)
    url = copy_report_image((request.get_json(silent=True) or {}).get("url"), report_id)
    if url is None:
        raise DocumentError("That image can't be copied", 404)
    return jsonify({"url": url})


@app.route("/media/report-images/<report_id>/<image_id>")
def api_report_image(report_id, image_id):
    check_report_id(report_id)
    if not has_role("report", report_id, "viewer"):
        abort(404)
    image = storage.get_report_image(image_id) if DOC_ID_RE.match(image_id) else None
    if image is None or image["report_id"] != report_id:
        abort(404)
    data, mimetype = image["data"], image["content_type"]
    if request.args.get("thumb"):
        data, mimetype = _thumbnail_response_parts(data, mimetype)
    resp = Response(data, mimetype=mimetype)
    resp.headers["Cache-Control"] = "private, max-age=31536000"  # an image's bytes never change
    return resp


def _shrink_to_thumbnail(data):
    """Re-encodes `data` (a JPEG) so it's no larger than
    ARTICLE_THUMBNAIL_MAX_SIZE -- wherever an image is shown as a
    thumbnail (a card, the thumbnail picker) rather than in the article's
    own body, it doesn't need to ship at full article-image size. Falls
    back to the original bytes if they turn out not to be a real image."""
    try:
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
    except (UnidentifiedImageError, OSError):
        return data
    if img.width <= ARTICLE_THUMBNAIL_MAX_SIZE[0] and img.height <= ARTICLE_THUMBNAIL_MAX_SIZE[1]:
        return data
    img.thumbnail(ARTICLE_THUMBNAIL_MAX_SIZE)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def _thumbnail_response_parts(data, mimetype):
    """(bytes, mimetype) for a ?thumb=1 request: _shrink_to_thumbnail's
    output is JPEG whenever it actually resized, else the original."""
    small = _shrink_to_thumbnail(data)
    return (small, mimetype) if small is data else (small, "image/jpeg")


@app.route("/media/article-images/<article_id>/<image_id>")
def api_article_image(article_id, image_id):
    """Serves one of an article's embedded images -- reachable by anyone
    once the article is published (see auth.PUBLIC_ENDPOINTS), else only its
    author, so a draft's images can still be previewed while writing it.
    With ?thumb=1, shrinks it to thumbnail size first (see
    _shrink_to_thumbnail) -- used everywhere the image is shown as a
    thumbnail rather than inline in the article's own body."""
    check_report_id(article_id)
    article = storage.get_article(article_id)
    if article is None:
        abort(404)
    viewer = g.user
    allowed = article["published"] or (viewer is not None and not viewer.is_guest and (viewer.is_admin or viewer.id == article["author_id"]))
    if not allowed:
        abort(404)
    image = storage.get_article_image(image_id)
    if image is None or image["article_id"] != article_id:
        abort(404)
    data = _shrink_to_thumbnail(image["data"]) if request.args.get("thumb") else image["data"]
    resp = Response(data, mimetype=image["content_type"])
    resp.headers["Cache-Control"] = "public, max-age=31536000" if article["published"] else "private, no-cache"
    return resp


# ---------------------------------------------------------------------------
# The public content aggregation page: every website's sections and their
# published articles, tastefully laid out, reachable by anyone -- see
# auth.PUBLIC_ENDPOINTS.
# ---------------------------------------------------------------------------

def current_website():
    """The website matching the host this request came in on (the same
    lookup inject_site_name does for the site name), or a sane default if
    the host isn't recognized (e.g. localhost in development)."""
    host = request.host.split(":")[0].lower().removeprefix("www.")
    site = storage.get_website_by_domain(host)
    if site is not None:
        return site
    sites = storage.list_websites()
    return next((s for s in sites if s["name"] == DEFAULT_SITE_NAME), sites[0] if sites else None)


CASE_TRACKER_PANEL_SITE = "medicalsafety.in"  # the only website whose public page shows the case tracker's panel


def _case_tracker_panel(site) -> dict | None:
    """The case tracker's "At a glance" numbers for the top of the public page -- on the Medical Safety website
    only, and only if the tracker is mounted and has cases. A problem reading them leaves the panel out rather
    than breaking the page."""
    if site["id"] != CASE_TRACKER_PANEL_SITE or case_tracker_viewer is None:
        return None
    try:
        specs = case_tracker_viewer.period_specs()
        chosen = request.args.get("period")
        chosen = chosen if chosen in {k for k, *_ in specs} else "all"
        states = case_tracker_viewer.states()
        state = request.args.get("state")
        if state not in states:
            state = request.cookies.get("state")  # the visitor's last choice, as the tracker's own pages use it
        state = state if state in states else case_tracker_viewer.default_state()
        stats = case_tracker_viewer.front_page_stats(chosen, state)
    except Exception:
        app.logger.exception("case tracker panel for the public page")
        return None
    if not stats["total"]:
        return None
    return {**stats, "states": states, "state": state,
            "state_url": lambda x: url_for("public_view", **{**request.args.to_dict(), "state": x}),
            "periods": [(k, label) for k, label, *_ in specs], "period": chosen,
            "plabel": next(label for k, label, *_ in specs if k == chosen) if chosen != "all" else None,
            "period_url": lambda k: url_for("public_view", **{**request.args.to_dict(), "period": None if k == "all" else k})}


@app.after_request
def remember_public_state(resp):
    """A state chosen on the public page is remembered (the tracker's cookie), so the lists its panel links to show that state."""
    chosen = request.args.get("state")
    if (request.endpoint == "public_view" and case_tracker_viewer is not None and chosen in case_tracker_viewer.states()
            and request.cookies.get("state") != chosen):
        resp.set_cookie("state", chosen, max_age=365 * 86400, samesite="Lax", path=url_for("case_tracker.home"))
        resp.delete_cookie("court", path=url_for("case_tracker.home"))
    return resp


download_progress.init_app(app)  # after the hooks that sign the user in


@app.route("/public")
def public_view():
    site = current_website()
    if site is None:
        raise DocumentError("No website is configured yet", 404)
    if g.user is not None and g.user.is_admin:
        # The administrator edits the page in place: pick any website with
        # ?site=<id>, add sections, drag articles into them.
        websites = storage.list_websites()
        chosen = next((w for w in websites if w["id"] == request.args.get("site")), site)
        return render_template(
            "public.html", website=chosen, admin_edit=True,
            websites=[{"id": w["id"], "name": w["name"], "domain": w["domain"]} for w in websites],
            layout=storage.admin_website_layout(chosen["id"]),
            sections=[], legal_tools=None,
            case_tracker=_case_tracker_panel(chosen),
        )
    return render_template(
        "public.html", website=site,
        sections=storage.public_sections(site["id"]),
        legal_tools=storage.public_legal_tools_section(site["id"]),
        case_tracker=_case_tracker_panel(site),
    )


@app.route("/article/<article_id>")
def public_article(article_id):
    check_report_id(article_id)
    article = storage.get_published_article(article_id)
    if article is None:
        raise DocumentError(f"No published webpage with id {article_id!r}", 404)
    body_html = _json_blocks_to_html((article["doc"] or {}).get("content") or [])
    return render_template("article_view.html", article=article, body_html=body_html)


@app.route("/media/snippets/<doc_id>/<path:filename>")
def api_snippet_file(doc_id, filename):
    check_doc_id(doc_id)
    normalize_type(request.args.get("type", "pdf"))
    if "/" in filename or "\\" in filename:
        abort(400)
    moved = storage.split_media_target(doc_id, filename)  # an address from before the document was split
    if moved is not None:
        doc_id, filename = moved
    if not storage.can_view_snippet_images(g.user.id, doc_id):
        abort(404)
    data = read_media_snippet(doc_id, filename)
    if data is None:
        abort(404)
    mimetype = "image/png"
    if request.args.get("thumb"):
        data, mimetype = _thumbnail_response_parts(data, mimetype)
    resp = Response(data, mimetype=mimetype)
    # Snippet PNGs are rewritten in place when the page's annotations change.
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ---------------------------------------------------------------------------
# The AI workspace (/ai/, see ai_web.py): Claude reads pages through these, always with what is blacked out left out
# of the text and covered in the picture, whoever is asking.
# ---------------------------------------------------------------------------

def _ai_blackouts(doc_id, page):
    return annexure_annotations_to_draw(storage.get_page_annotations(doc_id, page), "blackouts")


AI_ANNOTATION_COLOR = "#7c3aed"


def _ai_highlight(doc_id, page, boxes, user_id, note):
    """Boxes a quoted passage on the page, as an annotation by the AI, and cuts it out as a snippet. Gives what a
    report needs to show it, or None if the person who asked may not annotate the document (or it is being split)."""
    if storage.get_role(user_id, "source", doc_id) not in ("owner", "editor") or storage.is_document_splitting(doc_id):
        return None
    x0 = max(0.0, min(b["x"] for b in boxes) - 0.006)
    y0 = max(0.0, min(b["y"] for b in boxes) - 0.004)
    box = {"x": x0, "y": y0, "w": min(1.0, max(b["x"] + b["w"] for b in boxes) + 0.006) - x0,
           "h": min(1.0, max(b["y"] + b["h"] for b in boxes) + 0.004) - y0}
    with annotations_lock:
        annotations = storage.get_page_annotations(doc_id, page)
        there = any(a.get("by") == "ai" and a.get("kind") == "rect" and all(abs(a[k] - box[k]) < 0.002 for k in box)
                    for a in annotations)
        if not there:
            annotations = annotations + [{"kind": "rect", "color": AI_ANNOTATION_COLOR, **box, "aid": uuid.uuid4().hex[:16],
                                          "by": "ai", "askedBy": user_id, "note": note[:300],
                                          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}]
            storage.set_page_annotations(doc_id, page, annotations)
    # The snippet takes in the whole of each line quoted from, and little of the lines above and below.
    lines = [box] + [r for r in _pdfium_page_text(doc_id, page, _ai_blackouts(doc_id, page)) or []
                     if box["y"] <= r["y"] + r["h"] / 2 <= box["y"] + box["h"]]
    rect = {"x": max(0.0, min(r["x"] for r in lines) - 0.008), "y": max(0.0, box["y"] - 0.002)}
    rect["w"] = min(1.0, max(r["x"] + r["w"] for r in lines) + 0.008) - rect["x"]
    rect["h"] = min(1.0, box["y"] + box["h"] + 0.002) - rect["y"]
    dpi = 300
    with storage.open_document_pdf(doc_id) as f:
        png = _render_region_png(f, page, dpi / 72, sanitize_annotations(annotations),
                                 clip=(rect["x"], rect["y"], rect["w"], rect["h"]),
                                 load_bytes=lambda: storage.get_document_pdf_bytes(doc_id), doc_id=doc_id,
                                 max_pixels=4_000_000)
    if png is None:
        return None
    entry = storage.create_snippet(doc_id, page, rect, True, png, created_by=user_id)
    width, height = Image.open(io.BytesIO(png)).size
    css = 96 / dpi  # its size on the printed page, in the report's pixels
    return {"url": url_for("api_snippet_file", doc_id=doc_id, filename=entry["filename"], type="pdf"),
            "width": round(width * css), "height": round(height * css)}


def _ai_black_out(doc_id, found, user_id):
    """Adds the AI's blackouts, {page: boxes}, for someone who may annotate the document. Gives how many were added,
    or None if they may not (or it is being split)."""
    if storage.get_role(user_id, "source", doc_id) not in ("owner", "editor") or storage.is_document_splitting(doc_id):
        return None
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    made = 0
    for page, boxes in sorted(found.items()):
        with annotations_lock:
            annotations = storage.get_page_annotations(doc_id, page)
            added = []
            for box in boxes:
                if not any(a.get("kind") == "blackout" and all(abs(a[k] - box[k]) < 0.002 for k in box)
                           for a in annotations + added):
                    added.append({"kind": "blackout", "color": "#000000", **box, "aid": uuid.uuid4().hex[:16],
                                  "by": "ai", "askedBy": user_id, "at": now})
            if len(annotations) + len(added) > 500:  # no more than this are drawn: say so rather than seem to hide
                return None
            if added:
                try:
                    storage.set_page_annotations(doc_id, page, annotations + added)
                except storage.DocumentLocked:
                    return None
                made += len(added)
    return made


class AiHelpers:
    part_of_run = staticmethod(_part_of_run)
    black_out = staticmethod(_ai_black_out)

    in_workspace = staticmethod(in_viewed_account)

    @staticmethod
    def workspace_causes():
        """([{"id", "title"}], the id to choose first): the causes of the workspace picked in the title bar, the
        user's own or a collaborator's."""
        owner = viewing_owner_id()
        causes = storage.list_causes(g.user.id)
        if owner is None:
            mine = [{"id": c["id"], "title": c["title"]} for c in causes if c["role"] == "owner"]
            return mine, resolve_default_cause_id(create=False)
        # The collaborator's: those shared with the user, and those holding a case that is (named, though not shared).
        titles = {c["id"]: c["title"] for c in causes + storage.list_cause_names_only(g.user.id)}
        ids = [c["id"] for c in causes] + [c["cause_id"] for c in storage.list_cases(g.user.id)]
        ids = list(dict.fromkeys(ids))
        owners = storage.owner_names("cause", ids)
        theirs = [{"id": i, "title": titles.get(i)} for i in ids if owners.get(i, (None,))[0] == owner]
        target = creation_target()
        return theirs, target[1] if target and target[0] == "cause" else None

    @staticmethod
    def report_target(cause_id):
        """Where a report asked for now would go, to be written later without this request: whose it is, who keeps
        editing it, and its cause. None if the user may not create in the cause."""
        if storage.get_role(g.user.id, "cause", cause_id) not in ("owner", "editor", "creator"):
            return None
        owner = viewing_owner_id()
        return {"owner": owner or g.user.id, "editor": g.user.id if owner else None, "cause": cause_id}

    @staticmethod
    def add_paper(user_id, content, pdf, title, description, pmcid, mark=None):
        """Adds a published article to the cause's documents, as if the user had uploaded it, or gives the one the cause
        already has. (Called while Claude runs: there is no signed-in request here.)"""
        from pypdf import PdfReader
        target = content["target"]
        if storage.get_role(user_id, "cause", target["cause"]) not in ("owner", "editor", "creator"):
            raise ai_materials.ToolError("The user may no longer add documents to this cause.")
        try:
            _check_pdf_stream(io.BytesIO(pdf))
            count = len(PdfReader(io.BytesIO(pdf), strict=False).pages)
        except Exception as exc:
            raise ai_materials.ToolError("The file received is not a readable PDF. Give the link instead.") from exc
        for d in storage.list_documents(user_id):
            if target["cause"] in d["cause_ids"] and (mark or f"/{pmcid}/") in storage.get_document_description(d["id"]):
                return {"id": d["id"], "title": d["title"] or d["id"], "pages": count, "pmcid": pmcid}
        doc_id = new_object_id()
        storage.create_document_streaming(doc_id, "pdf", iter([pdf]), owner_id=target["owner"],
                                          link=("cause", target["cause"]), editor_id=target["editor"], title=title)
        try:
            storage.set_document_description(doc_id, description[:500])
            storage.log_activity("save", "source", doc_id, user_id, "Paper added by AI")
            _into_bucket(target["owner"], doc_id, "AI References")
        except Exception:  # it is added and usable: saying otherwise would only have it added again
            app.logger.exception("Could not describe or log a paper added by AI")
        return {"id": doc_id, "title": title, "pages": count, "pmcid": pmcid}

    @staticmethod
    def write_report(user_id, content, title, markdown, citations, replaces=None):
        """Saves Claude's report, highlighting what it quotes; over the report `replaces`, if given. Returns
        {"id", "name", "saved_at"}."""
        target = content["target"]
        if storage.get_role(user_id, "cause", target["cause"]) not in ("owner", "editor", "creator"):
            raise ai_materials.ToolError("The user may no longer create reports in this cause.")
        made, changed = {}, set()

        def snippet(cite):
            key = (cite["doc_id"], cite["page"], cite["quote"])
            if key not in made:
                try:
                    made[key] = _ai_highlight(cite["doc_id"], cite["page"], cite["boxes"], user_id, cite["quote"])
                except Exception:  # the report still quotes it
                    app.logger.exception("Could not highlight a passage for an AI report")
                    made[key] = None
                if made[key]:
                    changed.add((cite["doc_id"], cite["page"]))
            return made[key]

        now = datetime.now(timezone.utc)
        notice = (f"Written by AI (Claude {content['model'].title()}) on {now:%d %B %Y}, at the request of "
                  f"{storage.user_names([user_id]).get(user_id, 'a user')}. Nobody has checked it: check each "
                  "statement against the documents.")
        held = storage.get_report(replaces) if replaces else None
        report_id = replaces if held else new_object_id()
        name = f"AI: {title}"
        data = {"name": name, "doc": sanitize_report_doc(ai_report.build(notice, markdown, citations, snippet)),
                "source_doc": "", "source_type": "pdf", "margins": dict(REPORT_DEFAULT_MARGINS),
                "pageNumbers": dict(REPORT_DEFAULT_PAGE_NUMBERS),
                "created_at": now.isoformat(), "updated_at": now.isoformat()}
        if held:
            storage.save_report(report_id, {**held, "name": name, "doc": data["doc"], "updated_at": data["updated_at"]})
        else:
            storage.save_report(report_id, data, owner_id=target["owner"], link=("cause", target["cause"]),
                                editor_id=target["editor"])
        saved_at = storage.get_report(report_id)["updated_at"]
        try:
            storage.log_activity("save", "report", report_id, user_id, "Written by AI")
            for doc_id, page in sorted(changed):
                storage.log_activity("save", "source", doc_id, user_id, f"AI annotations, page {page}")
        except Exception:
            app.logger.exception("Could not log an AI report")
        return {"id": report_id, "name": name, "saved_at": saved_at}

    @staticmethod
    def blackouts(doc_id):
        """{page: what is blacked out on it}, to tell whether that has changed."""
        found = {page: annexure_annotations_to_draw(raw, "blackouts")
                 for page, raw in storage.get_all_annotations(doc_id).items()}
        return {page: shapes for page, shapes in found.items() if shapes}

    @staticmethod
    def page_count(doc_id):
        return _page_count(doc_id, "pdf")[0]

    @staticmethod
    def page_runs(doc_id, page):
        return _pdfium_page_text(doc_id, page, _ai_blackouts(doc_id, page))

    @staticmethod
    def page_chars(doc_id, page):
        return _pdfium_page_text(doc_id, page, _ai_blackouts(doc_id, page), chars=True)

    @staticmethod
    def page_png(doc_id, page, width, clip, marks):
        with storage.open_document_pdf(doc_id) as f:
            png = _render_region_png(f, page, lambda w: width / w, _ai_blackouts(doc_id, page) + marks, clip=clip,
                                     load_bytes=lambda: storage.get_document_pdf_bytes(doc_id), doc_id=doc_id,
                                     max_pixels=2_500_000)
        if png is None:
            raise DocumentError("Page out of range", 404)
        return png

    @staticmethod
    def ocr_pages(doc_id):
        """The pages (0-based) a question's OCR would read: those without text, of a document never OCR'd before
        (reading one again is done only by choice, on the annotations page)."""
        if not ocr.get_engine().available() or storage.is_document_splitting(doc_id) \
                or storage.has_pre_ocr_original(doc_id):
            return []
        return _pages_without_text(doc_id)[0]

    @staticmethod
    def ocr_start(doc_id, pages):
        ocr_job.start(doc_id, ocr.get_engine(), pages, _black_out_for_ocr, _heavy_lock, _pdfium_lock,
                      _forget_cached_pdf)

    @staticmethod
    def ocr_notice():
        return ocr.get_engine().notice


class VoiceHelpers:
    """What voice.py needs from here."""
    in_workspace = staticmethod(in_viewed_account)
    viewing_owner_id = staticmethod(viewing_owner_id)
    workspace_name = staticmethod(lambda: next((a["label"] for a in collaborator_accounts() if a["id"] == viewing_owner_id()), ""))
    workspace_causes = staticmethod(AiHelpers.workspace_causes)
    normalize_type = staticmethod(normalize_type)
    page_count = staticmethod(AiHelpers.page_count)
    page_text = staticmethod(_pdfium_page_text)  # (doc_id, page, hidden)
    blackouts = staticmethod(AiHelpers.blackouts)
    snippet_src = SNIPPET_SRC_RE
    visible_allegations = staticmethod(visible_allegations)
    tracker_extras = staticmethod(tracker_extras)
    annotations_with_authors = staticmethod(annotations_with_authors)
    ocr_pages = staticmethod(AiHelpers.ocr_pages)


ai_allegations.lock = allegations_lock
ai_web.init(app, AiHelpers)
voice.init(app, VoiceHelpers)


if __name__ == "__main__":
    import os

    port = int(os.environ.get("PORT", 5050))
    # No reloader: the encryption key is held only in this process's memory, and a
    # reload would start a new process that has to be unlocked again at /encryption-key.
    app.run(host="127.0.0.1", port=port, debug=True, use_reloader=False)

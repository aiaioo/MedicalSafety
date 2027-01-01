"""What the AI workspace gives Claude, and the tools it reads it with (served over MCP by ai_web.py). Everything is
limited to the documents and reports selected for the job, and to what the person who asked may still see. What is
blacked out on a page is left out of its text and covered in its picture."""

from __future__ import annotations

import base64
import collections
import io
import json
import re
import threading
import unicodedata
from datetime import datetime, timezone

from PIL import Image, ImageDraw

import ai_allegations
import ai_full
import ai_record
import ai_think
import ai_jobs
import ai_literature
import ai_memory
import ai_tools_extra
import storage

PAGES_PER_READ = 10
FULL_WIDTH = 900  # pixels of a page picture: enough to read, at about half the tokens of a larger one
OVERVIEW_PAGES, OVERVIEW_WIDTH = 6, 320
MAX_MATCHES = 80
MAX_FETCHES = 15
CHARS_PER_READ = 60_000
REPORT_PART_CHARS = 20_000  # a longer report section is read in parts: too much at once can't be shown to Claude


class ToolError(Exception):
    pass


class Pages:
    """The document pages, through the app's own readers (given by ai_web.init): count(doc_id), runs(doc_id, page)
    (the text, without what is blacked out), chars(doc_id, page) (the same with each character's box),
    png(doc_id, page, width, clip, marks), part(run, start, end) and hidden(doc_id) ({"page": what is blacked out})."""

    def __init__(self, count, runs, png, part, chars, hidden):
        self.count, self.runs, self.png, self.part, self.chars = count, runs, png, part, chars
        self.hidden = hidden


pages: Pages | None = None
add_paper = None  # app.py's: add_paper(user_id, content, pdf, title, description) -> {"id", "title", "pages"}
MAX_PAPERS = 5  # saved for one question
MAX_SEARCHES = 15
blacker = None  # app.py's: blacker(doc_id, {page: boxes}, user_id) -> how many places, or None if not allowed
writer = None  # app.py's: writer(user_id, content, title, markdown, citations) -> {"id", "name"}


# -- report text ------------------------------------------------------------------------------------------------------

def _inline(node) -> str:
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    if node.get("type") in ("image", "snippetRef"):
        return "[snippet]"
    return "".join(_inline(c) for c in node.get("content") or [])


def _lines(node, out: list) -> None:
    kind = node.get("type")
    if kind in ("paragraph", "heading", "tableRow", "image", "snippetRef"):
        text = " | ".join(_inline(c).strip() for c in node.get("content") or []) if kind == "tableRow" else _inline(node)
        if text.strip():
            out.append(text.strip())
        return
    for child in node.get("content") or []:
        _lines(child, out)


def report_sections(doc) -> list[dict]:
    """The report cut at its headings: {"title", "level", "text"}. A section includes its subsections. What comes
    before the first heading is a section of its own, at level 0."""
    blocks = (doc or {}).get("content") or []
    heads = [(i, int((b.get("attrs") or {}).get("level") or 1), _inline(b).strip())
             for i, b in enumerate(blocks) if b.get("type") == "heading"]

    def text(part):
        out: list = []
        for block in part:
            _lines(block, out)
        return "\n".join(out)

    sections = []
    first = heads[0][0] if heads else len(blocks)
    if text(blocks[:first]):
        sections.append({"title": "(beginning)", "level": 0, "text": text(blocks[:first])})
    for n, (start, level, title) in enumerate(heads):
        end = next((i for i, other, _ in heads[n + 1:] if other <= level), len(blocks))
        sections.append({"title": title or "(untitled)", "level": level, "text": text(blocks[start:end])})
    return sections


# -- tools ------------------------------------------------------------------------------------------------------------

def _document(user_id: int, content: dict, doc_id, openable: set | None = None) -> dict:
    """`openable`: the ids the user can open, when the caller looks at many documents."""
    found = next((d for d in content["documents"] if d["id"] == doc_id), None)
    if found is None:
        raise ToolError(f"Document {doc_id!r} is not among the selected ones.")
    if (doc_id not in openable if openable is not None else storage.get_role(user_id, "source", doc_id) is None):
        raise ToolError("The user no longer has access to that document.")
    return found


def _page(doc: dict, page) -> int:
    if not isinstance(page, int) or not 1 <= page <= doc["pages"]:
        raise ToolError(f"{doc['id']} has pages 1 to {doc['pages']}.")
    return page


# Page text already taken out of the PDFs: a script or a search goes through every page of a case, which takes minutes.
# Kept in a file beside each document, encrypted like it, and the lately used ones in memory. It is dropped when the
# PDF changes (its stamp, and forget_text), and each page is taken out afresh if what is blacked out on it differs.
MAX_KEPT_CHARS = 20_000_000  # in memory
_kept: collections.OrderedDict = collections.OrderedDict()  # doc_id -> {"stamp", "pages": {"n": [blacked out, text]}}
_forgotten: dict = {}  # doc_id -> how often, so that text taken out before a change isn't kept after it
_kept_lock = threading.Lock()


def _chars(kept: dict) -> int:
    return sum(len(text) for _, text in kept["pages"].values())


def forget_text(doc_id: str) -> None:
    with _kept_lock:
        _forgotten[doc_id] = _forgotten.get(doc_id, 0) + 1
        _kept.pop(doc_id, None)
        try:
            storage.page_text_delete(doc_id)
        except Exception:  # it is not used with a changed PDF anyway
            ai_jobs.log.warning("Could not remove a document's kept text", exc_info=True)


def page_texts(doc_id: str, numbers, hidden: dict | None = None) -> list[str]:
    """The text of each of these pages, without what is blacked out. `hidden`: the document's blackouts, as from
    pages.hidden, when the caller already has them."""
    hidden = pages.hidden(doc_id) if hidden is None else hidden
    stamp = storage.page_text_stamp(doc_id)
    with _kept_lock:
        before = _forgotten.get(doc_id, 0)
        kept = _kept.get(doc_id)
    if kept is None or kept["stamp"] != stamp:
        try:
            kept = storage.page_text_load(doc_id)
        except Exception:  # damaged: take it out again
            ai_jobs.log.warning("Could not read a document's kept text", exc_info=True)
            kept = {}
        if kept.get("stamp") != stamp:
            kept = {"stamp": stamp, "pages": {}}
    texts, fresh = [], {}
    for number in numbers:
        covered = json.dumps(hidden.get(str(number)) or [], sort_keys=True)
        had = kept["pages"].get(str(number))
        if had is None or had[0] != covered:
            had = fresh[str(number)] = [covered, "\n".join(run["t"] for run in pages.runs(doc_id, number) or [])]
        texts.append(had[1])
    with _kept_lock:
        if _forgotten.get(doc_id, 0) != before:
            return texts  # the document changed meanwhile
        held = _kept.get(doc_id)
        if held and held["stamp"] == stamp:
            kept = held  # another request added to it: add to that
        kept = {"stamp": stamp, "pages": {**kept["pages"], **fresh}}
        _kept[doc_id] = kept
        _kept.move_to_end(doc_id)
        total = sum(map(_chars, _kept.values()))
        while total > MAX_KEPT_CHARS and len(_kept) > 1:
            total -= _chars(_kept.popitem(last=False)[1])
        if fresh:
            try:
                storage.page_text_save(doc_id, kept)
            except Exception:  # the text is there for this request all the same
                ai_jobs.log.warning("Could not keep a document's text", exc_info=True)
    return texts


def page_text(doc_id: str, page: int, hidden: dict | None = None) -> str:
    return page_texts(doc_id, [page], hidden)[0]


def _count(job_id: str, kind: str, item: str = "") -> None:
    """Counts what a question did besides opening pages, for its progress line. `item`: counted once however often."""
    def edit(c):
        done = c.setdefault("activity", {})
        if not item:
            done[kind] = done.get(kind, 0) + 1
        elif item not in done.setdefault(kind, []):
            done[kind].append(item)
    ai_jobs.change(job_id, edit)


def _mark_read(job_id: str, doc_id: str, numbers) -> None:
    def edit(c):
        c["read"][doc_id] = sorted(set(c["read"].get(doc_id, [])) | set(numbers))
    ai_jobs.change(job_id, edit)


def _text(value: str) -> list:
    return [{"type": "text", "text": value}]


def _session_room(content: dict) -> int:
    """How many more pages this session may open (a full analysis only; others aren't limited)."""
    if not content.get("full"):
        return PAGES_PER_READ
    full = content["full"]
    # a few pages are always allowed, so that a session which starts out large still gets somewhere
    if full.get("context", 0) >= ai_full.context_limit(full) and full["session_pages"] >= PAGES_PER_READ:
        raise ToolError("This session has done its share of the reading, as planned: record what you have, " + (
            "then end your turn. You will be started again for the rest." if ai_full.outstanding(content)
            else "then call finish_phase now."))
    return PAGES_PER_READ


def _opened(job_id: str, doc_id: str, numbers: list) -> None:
    def edit(c):
        if not c.get("full"):
            return
        c["full"]["session_pages"] += len(numbers)
        c["full"]["opened"] += [f"{doc_id}:{n}" for n in numbers if f"{doc_id}:{n}" not in c["full"]["opened"]]
    ai_jobs.change(job_id, edit)


def list_materials(job_id, user_id, content, args):
    documents = [{"doc_id": d["id"], "title": d["title"], "pages": d["pages"],
                  "pages_read_before": content["read"].get(d["id"], [])} for d in content["documents"]]
    reports = []
    openable = storage.accessible_ids(user_id, "report")
    for chosen in content["reports"]:
        report = storage.get_report(chosen["id"])
        if report and chosen["id"] in openable:
            sections = report_sections(report["doc"])
            reports.append({"report_id": chosen["id"], "name": report["name"], "sections": [
                {"section": i, "title": s["title"], "chars": len(s["text"])} for i, s in enumerate(sections)
                if chosen["sections"] is None or i in chosen["sections"]]})
    return _text(json.dumps({"documents": documents, "reports": reports}, ensure_ascii=False))


def read_pages(job_id, user_id, content, args):
    doc = _document(user_id, content, args.get("doc_id"))
    first = _page(doc, args.get("first"))
    last = min(_page(doc, args.get("last", first)), first + min(PAGES_PER_READ, _session_room(content)) - 1)
    out, size, done = [], 0, []
    for number in range(first, last + 1):
        text = page_text(doc["id"], number)
        if size + len(text) > CHARS_PER_READ and done:
            out.append(f"(Stopped before page {number}; ask for it separately.)")
            break
        size += len(text)
        done.append(number)
        out.append(f"--- {doc['id']} page {number} ---\n" + (text or "(no text layer: use view_page to look at it)"))
    with_text = [n for n in done if page_text(doc["id"], n)]
    _mark_read(job_id, doc["id"], with_text)
    _opened(job_id, doc["id"], with_text)
    ai_jobs.note_event(job_id, f"Read {doc['title']}, page{'s' if len(done) > 1 else ''} "
                               f"{done[0]}{f'–{done[-1]}' if len(done) > 1 else ''}.")
    return _text("\n\n".join(out))


def view_page(job_id, user_id, content, args):
    doc = _document(user_id, content, args.get("doc_id"))
    number = _page(doc, args.get("page"))
    region = args.get("region")
    if region is not None:  # a closer look at part of it: not the page having been read
        if not (isinstance(region, list) and len(region) == 4 and all(isinstance(v, (int, float)) for v in region)):
            raise ToolError("region is [x, y, width, height], each a fraction of the page from 0 to 1.")
        x, y = (min(max(v, 0.0), 0.95) for v in region[:2])
        clip = (x, y, min(max(region[2], 0.05), 1 - x), min(max(region[3], 0.05), 1 - y))
        return [_image(pages.png(doc["id"], number, int(min(1000 / clip[2], 4000)), clip, []))]
    _session_room(content)
    png = pages.png(doc["id"], number, FULL_WIDTH, None, [])
    _mark_read(job_id, doc["id"], [number])
    _opened(job_id, doc["id"], [number])
    ai_jobs.note_event(job_id, f"Looked at {doc['title']}, page {number}.")
    return [_image(png)]


def _image(picture) -> dict:
    """A tool's picture, from PNG bytes or a PIL image."""
    if isinstance(picture, bytes):
        picture = Image.open(io.BytesIO(picture))
    jpeg = io.BytesIO()
    picture.convert("RGB").save(jpeg, "JPEG", quality=80)
    return {"type": "image", "data": base64.b64encode(jpeg.getvalue()).decode("ascii"), "mimeType": "image/jpeg"}


def page_overview(job_id, user_id, content, args):
    """Small pictures of several pages at once, for finding one's way; too small to count as reading them."""
    doc = _document(user_id, content, args.get("doc_id"))
    first = _page(doc, args.get("first"))
    numbers = range(first, min(doc["pages"], first + OVERVIEW_PAGES - 1) + 1)
    thumbs = [Image.open(io.BytesIO(pages.png(doc["id"], n, OVERVIEW_WIDTH, None, []))).convert("RGB") for n in numbers]
    width, height = OVERVIEW_WIDTH + 12, max(t.height for t in thumbs) + 28
    sheet = Image.new("RGB", (width * min(3, len(thumbs)), height * ((len(thumbs) + 2) // 3)), "#888888")
    draw = ImageDraw.Draw(sheet)
    for i, (number, thumb) in enumerate(zip(numbers, thumbs)):
        x, y = (i % 3) * width + 6, (i // 3) * height + 22
        draw.text((x, y - 18), f"page {number}", fill="white", font_size=15)
        sheet.paste(thumb, (x, y))
    ai_jobs.note_event(job_id, f"Glanced at {doc['title']}, pages {numbers[0]}–{numbers[-1]}.")
    return [_image(sheet)]


def search_pages(job_id, user_id, content, args):
    terms = [" ".join(str(t).split()).casefold() for t in (args.get("terms") or []) if str(t).strip()][:10]
    if not terms:
        raise ToolError("Give the words to look for, as a list; a line with any of them is returned.")
    found, unsearchable, total = [], [], 0
    openable = storage.accessible_ids(user_id, "source")
    for chosen in content["documents"]:
        if args.get("doc_id") not in (None, "", chosen["id"]):
            continue
        doc = _document(user_id, content, chosen["id"], openable)
        for number, text in enumerate(page_texts(doc["id"], range(1, doc["pages"] + 1)), 1):
            lines = text.split("\n")
            if lines == [""]:
                unsearchable.append(f"{doc['id']} p.{number}")
            for i, line in enumerate(lines):
                if any(t in " ".join(line.split()).casefold() for t in terms):
                    total += 1
                    if len(found) < MAX_MATCHES:
                        found.append(f"{doc['id']} p.{number}: {' '.join(lines[max(0, i - 1):i + 2])[:240]}")
    _count(job_id, "searches")
    ai_jobs.note_event(job_id, f"Searched the pages for: {', '.join(terms)[:200]}")
    out = "\n".join(found) or "No line has any of these words."
    if total > len(found):
        out += f"\n({total - len(found)} more matches: search for something narrower, or one document.)"
    if unsearchable:
        out += (f"\nNot searched, having no text ({len(unsearchable)} pages; look at them): "
                + ", ".join(unsearchable[:30]))
    return _text(out)


def fetch_page(job_id, user_id, content, args):
    url = str(args.get("url", "")).strip()
    if content.get("fetches", 0) >= MAX_FETCHES * (4 if content.get("full") else 1):
        raise ToolError("No more pages may be fetched for this question.")
    ai_jobs.change(job_id, lambda c: c.update(fetches=c.get("fetches", 0) + 1))
    start = args.get("start")
    try:
        text = ai_tools_extra.fetch(url, start if isinstance(start, int) and start > 0 else 0)
    except ai_tools_extra.Unavailable as exc:
        raise ToolError(str(exc)) from exc
    ai_jobs.note_event(job_id, f"Read the web page {url[:200]}")
    return _text(text)


def run_python(job_id, user_id, content, args):
    code = str(args.get("code", ""))
    if not code.strip() or len(code) > 40_000:
        raise ToolError("Give the script (up to 40,000 characters).")
    texts, titles = {}, {}
    ai_jobs.note_event(job_id, "Running a script on the page text…")  # before, as getting the text can take minutes
    openable = storage.accessible_ids(user_id, "source")
    for chosen in content["documents"]:
        doc = _document(user_id, content, chosen["id"], openable)
        texts[doc["id"]] = page_texts(doc["id"], range(1, doc["pages"] + 1))
        titles[doc["id"]] = doc["title"]
    try:
        said = ai_tools_extra.run_python(code, texts, titles)
    except ai_tools_extra.Unavailable as exc:
        raise ToolError(str(exc)) from exc
    _count(job_id, "scripts")
    ai_jobs.note_event(job_id, "Ran a script on the page text.")
    return _text(said)


def notebook(job_id, user_id, content, args):
    """The agents' working notebook: kept with the job, so encrypted like the rest of it."""
    if not content.get("full"):
        raise ToolError("Use save_note.")
    text, entry_id = str(args.get("text", "")).strip()[:1000], str(args.get("entry_id") or "")
    done = args.get("done") is True
    book = content.get("notebook", [])
    if entry_id and not any(n["id"] == entry_id for n in book):
        raise ToolError(f"There is no entry {entry_id}.")
    if not entry_id and (not text or len(book) >= ai_full.MAX_NOTEBOOK):
        raise ToolError("Give the entry's text." if not text else "The notebook is full: rewrite entries.")
    made = []

    def edit(c):
        entries = c.setdefault("notebook", [])
        entry = next((n for n in entries if n["id"] == entry_id), None)
        if entry is None:
            entry = {"id": f"N{len(entries) + 1:02d}", "agent": ai_full.agent(c["full"]), "text": text,
                     "done": False}
            entries.append(entry)
        entry.update(text=text or entry["text"], done=done)
        made.append(entry["id"])
    ai_jobs.change(job_id, edit)
    return _text(f"Noted as {made[0]}.")


def black_out(job_id, user_id, content, args):
    """Blacks out personal information: words wherever they occur in a document's text, and regions of a page."""
    if not content.get("may_redact"):
        raise ToolError("The user did not ask for anything to be blacked out.")
    doc = _document(user_id, content, args.get("doc_id"))
    terms = [t.strip() for t in args.get("terms") or [] if isinstance(t, str) and len(_squeeze(t)[0]) >= 3][:100]
    regions = [r for r in args.get("regions") or []
               if isinstance(r, list) and len(r) == 4 and all(isinstance(v, (int, float)) for v in r)][:60]
    if not terms and not regions:
        raise ToolError("Give terms (at least three characters each), or a page and regions.")
    found: dict = {}  # page -> boxes
    said, textless = [], []
    if regions:
        number = _page(doc, args.get("page"))
        for x, y, w, h in regions:
            x, y = min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)
            w, h = min(max(w, 0.0), 1 - x), min(max(h, 0.0), 1 - y)
            if w > 0 and h > 0:
                found.setdefault(number, []).append({"x": x, "y": y, "w": w, "h": h})
    if terms:
        counts = [0] * len(terms)
        for number in range(1, doc["pages"] + 1):
            runs = pages.chars(doc["id"], number)  # exactly where each character is, so nothing sticks out
            if not runs:
                textless.append(number)
                continue
            for i, term in enumerate(terms):
                for boxes, whole in _places(runs, term):
                    if whole:
                        counts[i] += 1
                        found.setdefault(number, []).extend(
                            {"x": max(b["x"] - 0.003, 0), "y": max(b["y"] - 0.002, 0),
                             "w": b["w"] + 0.006, "h": b["h"] + 0.004} for b in boxes)
        said.append("Places found for each term, in order: " + ", ".join(map(str, counts)) + ".")
    made = blacker(doc["id"], found, user_id)
    if made is None:
        raise ToolError("The user may not annotate this document (or it is being split), so nothing was blacked out.")
    said.append(f"Blacked out {made} place{'' if made == 1 else 's'} on page{'' if len(found) == 1 else 's'} "
                f"{', '.join(map(str, sorted(found))) or '(none)'}.")
    if textless:
        said.append(f"Pages with no text layer, which the terms could not be looked for on: {textless}. Look at each "
                    "and give regions.")
    ai_jobs.note_event(job_id, f"{doc['title']}: blacked out {made} place{'' if made == 1 else 's'}.")
    return _text(" ".join(said))


def remember(job_id, user_id, content, args):
    agent = ai_full.agent(content["full"]) if content.get("full") else "Claude"
    try:
        entry = ai_memory.remember(content, user_id, agent, str(args.get("text", "")), str(args.get("entry_id") or ""))
    except ai_memory.Refused as exc:
        raise ToolError(str(exc)) from exc
    ai_jobs.note_event(job_id, f"Remembered: {str(args.get('text', ''))[:200]}")
    return _text(f"Kept as {entry}.")


def forget(job_id, user_id, content, args):
    try:
        ai_memory.forget(content["scope"]["id"], user_id, str(args.get("entry_id", "")))
    except ai_memory.Refused as exc:
        raise ToolError(str(exc)) from exc
    return _text("Forgotten.")


def read_report(job_id, user_id, content, args):
    chosen = next((r for r in content["reports"] if r["id"] == args.get("report_id")), None)
    if chosen is None or not storage.get_role(user_id, "report", chosen["id"]):
        raise ToolError("That report is not among the selected ones.")
    report = storage.get_report(chosen["id"])
    sections = report_sections(report["doc"])
    index = args.get("section")
    if not isinstance(index, int) or not 0 <= index < len(sections) \
            or (chosen["sections"] is not None and index not in chosen["sections"]):
        raise ToolError("No such selected section; see list_materials.")
    parts = _parts(sections[index]["text"], REPORT_PART_CHARS)
    part = args.get("part", 1)
    if not isinstance(part, int) or not 1 <= part <= len(parts):
        raise ToolError(f"That section has parts 1 to {len(parts)}.")
    if content.get("full"):
        ai_jobs.change(job_id, lambda c: ai_full.part_read(c, chosen["id"], index, part, len(parts)))
    _count(job_id, "reports", chosen["id"])
    ai_jobs.note_event(job_id, f"Read the report {report['name']}: {sections[index]['title']}"
                               + (f", part {part} of {len(parts)}." if len(parts) > 1 else "."))
    text = parts[part - 1]
    if len(parts) > 1:
        text = (f"[Part {part} of {len(parts)} of this section. Call read_report with part for each of the others: "
                f"the section counts as read once all have been.]\n\n{text}")
    return _text(text)


def _parts(text: str, size: int) -> list[str]:
    """`text` cut into pieces of at most `size` characters, at line ends where there are any."""
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", size // 2, size) + 1 or size
        parts.append(text[:cut])
        text = text[cut:]
    return parts + [text]


def save_note(job_id, user_id, content, args):
    doc = _document(user_id, content, args.get("doc_id"))
    note, span = str(args.get("note", "")).strip(), str(args.get("pages", "")).strip()
    if not note:
        raise ToolError("Give the note's text.")
    ai_jobs.change(job_id, lambda c: c["notes"].append({"doc_id": doc["id"], "pages": span[:40], "note": note[:4000]}))
    return _text("Saved.")


def ask_user(job_id, user_id, content, args):
    question = str(args.get("question", "")).strip()[:4000]
    if not question:
        raise ToolError("Give the question.")
    if len(content["clarifications"]) >= ai_jobs.MAX_QUESTIONS:
        raise ToolError("No more questions may be asked. Answer with what you have, saying what is uncertain.")
    ai_jobs.change(job_id, lambda c: c.update(asking={"question": question}))
    return _text("The user has been asked. End your turn now; you will be started again with the reply.")


def search_literature(job_id, user_id, content, args):
    query = " ".join(str(args.get("query", "")).split())
    if not query:
        raise ToolError("Give the search words.")
    if content.get("searches", 0) >= MAX_SEARCHES * (4 if content.get("full") else 1):
        raise ToolError("No more searches for this question.")
    ai_jobs.change(job_id, lambda c: c.update(searches=c.get("searches", 0) + 1))
    ai_jobs.note_event(job_id, f"Searched PubMed for: {query[:200]}")
    try:
        found = ai_literature.search(query)
    except ai_literature.Unavailable as exc:
        raise ToolError(str(exc)) from exc
    return _text(json.dumps(found, ensure_ascii=False) if found else "Nothing found; try fewer or other words.")


_paper_lock = threading.Lock()


def save_paper(job_id, user_id, content, args):
    with _paper_lock:
        return _save_paper(job_id, user_id, storage.ai_job_content(storage.ai_job_row(job_id)), args)


def _room_for_paper(content: dict) -> None:
    if not content.get("target"):
        raise ToolError("The user may not add documents to this cause. Give the link instead.")
    if len(content.get("papers", [])) >= MAX_PAPERS * (3 if content.get("full") or content.get("think") else 1):
        raise ToolError("No more references may be saved for this question. Give links instead.")


def _added(job_id: str, doc: dict) -> None:
    def edit(c):
        c["documents"].append(doc)
        c.setdefault("papers", []).append(doc["id"])
    ai_jobs.change(job_id, edit)
    ai_jobs.note_event(job_id, f"Added to the documents, in AI References: {doc['title']}")


def _why(args: dict) -> str:
    why = " ".join(str(args.get("why", "")).split())[:150]
    return f" Relevance: {why}" if why else ""


def save_reference(job_id, user_id, content, args):
    """A web page or PDF that isn't a PubMed Central paper, saved as a document."""
    url, title, why = (str(args.get(k, "")).strip() for k in ("url", "title", "why"))
    if not (url and title and why):
        raise ToolError("Give the url, a title and why it is relevant.")
    with _paper_lock:
        content = storage.ai_job_content(storage.ai_job_row(job_id))
        _room_for_paper(content)
        doc = next((d for d in content["documents"] if d.get("url") == url), None)
        if doc is None:
            try:
                pdf, copied = ai_tools_extra.as_pdf(url, title)
            except ai_tools_extra.Unavailable as exc:
                raise ToolError(str(exc)) from exc
            day = datetime.now(timezone.utc).strftime("%d %B %Y")
            description = f"Source: {url} . Fetched {day}{', the words only' if copied else ''}. Added by AI.{_why(args)}"
            doc = add_paper(user_id, content, pdf, f"Reference: {_bare(title, 'Reference')}"[:200], description, None,
                            mark=f"Source: {url} ")
            doc["url"] = url
            _added(job_id, doc)
    return _text(json.dumps({"doc_id": doc["id"], "pages": doc["pages"], "link": url}))


def _save_paper(job_id, user_id, content, args):
    pmid = str(args.get("pmid", "")).strip()
    if not pmid.isdigit():
        raise ToolError("Give the article's PubMed number.")
    _room_for_paper(content)
    try:
        found = ai_literature.articles([pmid])
        if not found:
            raise ToolError("No such article.")
        paper = found[0]
        link = f"https://pmc.ncbi.nlm.nih.gov/articles/{paper['pmcid']}/"
        doc = next((d for d in content["documents"] if d.get("pmcid") == paper["pmcid"]), None)
        if doc is None:
            pdf, licence = ai_literature.open_pdf(paper["pmcid"])
            description = (f"{paper['authors']} {paper['title']} {paper['journal']}, {paper['year']}. Source: PubMed Central "
                           f"open access, {link} (PubMed: {paper['url']}). Licence: {licence}. Added by AI.{_why(args)}")
            doc = add_paper(user_id, content, pdf, f"Paper: {paper['title']}"[:200], description, paper["pmcid"])

            _added(job_id, doc)
    except ai_literature.Unavailable as exc:
        raise ToolError(str(exc)) from exc
    return _text(json.dumps({"doc_id": doc["id"], "pages": doc["pages"], "link": link}))


def _allegations(run, job_id, user_id, content, args):
    if not content.get("may_allege"):
        raise ToolError("The user did not ask about allegations.")
    try:
        return _text(run(job_id, user_id, content, args))
    except ai_allegations.Refused as exc:
        raise ToolError(str(exc)) from exc


def list_allegations(job_id, user_id, content, args):
    return _allegations(lambda j, u, c, a: ai_allegations.listing(u, c), job_id, user_id, content, args)


def add_allegation(job_id, user_id, content, args):
    return _allegations(ai_allegations.add, job_id, user_id, content, args)


def add_to_allegation(job_id, user_id, content, args):
    return _allegations(ai_allegations.add_to, job_id, user_id, content, args)


def propose_allegation_update(job_id, user_id, content, args):
    return _allegations(ai_allegations.propose, job_id, user_id, content, args)


def _squeeze(text: str) -> tuple[str, list[int]]:
    """`text` in one case, without spaces and with plain quotes and dashes, and where each character of that was."""
    out, at = [], []
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).casefold():
            if not c.isspace():
                out.append({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"}.get(c, c))
                at.append(i)
    return "".join(out), at


def _box(run: dict, start: int, end: int) -> dict:
    """The box of characters start..end of a run: from where each one is, if the run says, else by estimate."""
    boxes = [b for b in run.get("c", [])[start:end] if b]
    if not boxes:
        return pages.part(run, start, end)
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    return {"x": x0, "y": y0, "w": max(b[2] for b in boxes) - x0, "h": max(b[3] for b in boxes) - y0}


def _places(runs: list, quote: str):
    """Each place `quote` occurs among a page's text runs: (boxes as fractions of the page, whether it stands as whole
    words there)."""
    text, starts = "", []
    for run in runs:
        starts.append(len(text))
        text += run["t"] + " "
    hay, at = _squeeze(text)
    needle = _squeeze(quote)[0]
    found = hay.find(needle) if needle else -1
    while found >= 0:
        begin, end = at[found], at[found + len(needle) - 1] + 1
        whole = not (begin and text[begin - 1].isalnum() and text[begin].isalnum()) \
            and not (end < len(text) and text[end].isalnum() and text[end - 1].isalnum())
        yield [_box(run, max(begin - s, 0), min(end - s, len(run["t"])))
               for run, s in zip(runs, starts) if begin < s + len(run["t"]) and end > s], whole
        found = hay.find(needle, found + len(needle))


def locate(runs: list, quote: str) -> list | None:
    """The boxes (fractions of the page) of `quote` among a page's text runs; None if it isn't there."""
    return next((boxes for boxes, _whole in _places(runs, quote)), None)


def _checked(user_id, content, args) -> list:
    """The citations of an answer or a report, each quote found on its page (scans excepted)."""
    citations, wrong = [], []
    for c in (args.get("citations") or [])[:80]:
        doc = _document(user_id, content, c.get("doc_id"))
        number, quote = _page(doc, c.get("page")), str(c.get("quote", "")).strip()[:600]
        runs = pages.runs(doc["id"], number) or []
        boxes = locate(runs, quote) if runs else None
        if runs and (boxes is None or len(_squeeze(quote)[0]) < 8):
            wrong.append(f"[{c.get('n')}] {doc['id']} page {number}")
        citations.append({"n": c.get("n"), "doc_id": doc["id"], "title": doc["title"], "page": number,
                          "quote": quote, "boxes": boxes, "checked": boxes is not None})
    if wrong:
        raise ToolError("Nothing was saved. These quotes are not on the page given, or are too short (copy at least a "
                        "few words exactly): " + "; ".join(wrong))
    return citations


def record_pages(job_id, user_id, content, args):
    if not content.get("full"):
        raise ToolError("Use save_note.")
    doc = _document(user_id, content, args.get("doc_id"))
    first = _page(doc, args.get("first"))
    last = _page(doc, args.get("last", first))
    note, relevant = str(args.get("note", "")).strip()[:4000], args.get("relevant")
    if last < first or not note or not isinstance(relevant, bool):
        raise ToolError("Give first and last page, whether they are relevant, and a note (the facts, or why not).")
    numbers = list(range(first, last + 1))
    unopened = [n for n in numbers if f"{doc['id']}:{n}" not in content["full"]["opened"]]
    if unopened:
        raise ToolError(f"Not recorded: open these pages first (in this session): {unopened[:20]}. A page without a "
                        "text layer has to be looked at with view_page.")

    def edit(c):
        c["pages_done"].setdefault(doc["id"], {}).update({str(n): relevant for n in numbers})
        c["notes"].append({"doc_id": doc["id"], "pages": str(first) if first == last else f"{first}-{last}",
                           "note": note if relevant else f"Not relevant: {note}"})
    ai_jobs.change(job_id, edit)
    return _text("Recorded.")


def record_finding(job_id, user_id, content, args):
    claim = str(args.get("claim", "")).strip()[:1000]
    detail = str(args.get("detail", "")).strip()[:3000]
    reply = str(args.get("reply", "")).strip()[:2000]
    status, finding_id = args.get("status"), str(args.get("finding_id") or "")
    if status not in ai_full.STATUSES:
        raise ToolError("The status is one of: " + ", ".join(ai_full.STATUSES))
    old = next((f for f in content["findings"] if f["id"] == finding_id), None)
    if finding_id and old is None:
        raise ToolError(f"There is no finding {finding_id}.")
    if old is None and (not claim or len(content["findings"]) >= ai_full.MAX_FINDINGS):
        raise ToolError("Give the claim." if not claim else "The ledger is full: update what is there.")
    citations = _checked(user_id, content, args)[:12]
    if status == "proved" and not (citations or (old and old["citations"])):
        raise ToolError("A proved finding needs a citation to the page that proves it.")
    made = []

    def edit(c):
        finding = next((f for f in c["findings"] if f["id"] == finding_id), None)
        if finding is None:
            finding = {"id": f"F{len(c['findings']) + 1:02d}", "claim": claim, "detail": detail, "citations": [],
                       "checks": [], "reply": ""}
            c["findings"].append(finding)
        finding.update(status=status, claim=claim or finding["claim"], detail=detail or finding["detail"],
                       citations=citations or finding["citations"], reply=reply, check=None)  # to be checked (again)
        c["changes"] += 1
        made.append(finding["id"])
    ai_jobs.change(job_id, edit)
    ai_jobs.note_event(job_id, f"Finding {made[0]} ({status.replace('_', ' ')}): {claim or old['claim']}"[:300])
    return _text(f"Recorded as {made[0]}.")


def ask_question(job_id, user_id, content, args):
    question = str(args.get("question", "")).strip()[:2000]
    number = content["full"]["round"]
    if not question:
        raise ToolError("Give the question.")
    if sum(q["round"] == number for q in content["questions"]) >= ai_full.MAX_QUESTIONS_PER_ROUND:
        raise ToolError("That is enough questions for this round. Call finish_phase.")

    def edit(c):
        c["questions"].append({"id": f"Q{len(c['questions']) + 1:02d}", "round": number, "question": question,
                               "answer": None})
        c["changes"] += 1
    ai_jobs.change(job_id, edit)
    ai_jobs.note_event(job_id, f"Question: {question}"[:300])
    return _text("Asked.")


def answer_question(job_id, user_id, content, args):
    answer = str(args.get("answer", "")).strip()[:4000]
    found = next((q for q in content["questions"] if q["id"] == args.get("question_id")), None)
    if found is None or not answer:
        raise ToolError("Give the question_id of a question asked, and the answer.")

    def edit(c):
        next(q for q in c["questions"] if q["id"] == found["id"])["answer"] = answer
        c["changes"] += 1
    ai_jobs.change(job_id, edit)
    ai_jobs.note_event(job_id, f"Answered {found['id']}: {answer}"[:300])
    return _text("Recorded.")


def check_finding(job_id, user_id, content, args):
    verdict, reason = args.get("verdict"), str(args.get("reason", "")).strip()[:3000]
    found = next((f for f in content["findings"] if f["id"] == args.get("finding_id")), None)
    if found is None or verdict not in ("upheld", "challenged") or not reason:
        raise ToolError("Give a finding_id in the ledger, the verdict (upheld or challenged) and the reason.")

    def edit(c):
        finding = next(f for f in c["findings"] if f["id"] == found["id"])
        finding["check"] = verdict
        finding["checks"].append({"round": c["full"]["round"], "verdict": verdict, "reason": reason})
        c["changes"] += 1
    ai_jobs.change(job_id, edit)
    ai_jobs.note_event(job_id, f"{found['id']} {verdict}: {reason}"[:300])
    return _text("Recorded.")


def finish_phase(job_id, user_id, content, args):
    left = ai_full.outstanding(content)
    if left:
        raise ToolError("Not finished. Still to do:\n" + left)
    phase, number, resume = ai_full.next_step(content)
    if phase == "done":
        _conclude(job_id, user_id, content, str(args.get("summary", "")).strip()[:6000])

    def edit(c):
        c["full"].update(phase=c["full"]["phase"] if phase == "done" else phase, round=number, ended=True, resume=resume)
        c["changes"] += 1
    ai_jobs.change(job_id, edit)
    return _text("Done. End your turn now.")


def _conclude(job_id: str, user_id: int, content: dict, summary: str) -> None:
    """The analysis is over: its index report, and the answer a follow-up is told of."""
    counts = ", ".join(f"{sum(f['status'] == s for f in content['findings'])} {s.replace('_', ' ')}"
                       for s in ai_full.STATUSES)
    summary = summary or f"{len(content['findings'])} findings: {counts}."
    made = []
    if content.get("target") and content["reports_made"]:
        started = storage.ai_job_row(job_id)["created_at"]
        taken = (datetime.now(timezone.utc) - started).total_seconds()
        report = writer(user_id, content, "Index of the analysis",
                        ai_full.index_markdown({**content, "elapsed": taken}, summary), [])
        made = [{**report, "class": "index", "findings": []}]
    ai_jobs.change(job_id, lambda c: c.update(answer={"text": summary, "citations": []},
                                              reports_made=made + c["reports_made"]))


SHORT_ANSWER = 600  # what is shown beside the links of updated reports


def submit_answer(job_id, user_id, content, args):
    if content.get("report"):  # its summary is the answer: don't write over it
        return _text("A report is already saved, and its summary is the answer. End your turn.")
    answer = str(args.get("answer", "")).strip()
    if not answer:
        raise ToolError("Give the answer.")
    if content.get("updated") and len(answer) > SHORT_ANSWER:
        raise ToolError(f"The reports hold the detail. Say what changed in a sentence or two, under {SHORT_ANSWER} "
                        "characters, with no citations.")
    citations = _checked(user_id, content, args)
    ai_jobs.change(job_id, lambda c: c.update(answer={"text": answer[:100_000], "citations": citations},
                                              **_offer(content, args)))
    return _text("Saved. End your turn.")


def write_report(job_id, user_id, content, args):
    title, summary, body = (str(args.get(k, "")).strip() for k in ("title", "summary", "body"))
    if content.get("full"):
        return _write_classed(job_id, user_id, content, args, title, body)
    if content.get("report"):  # asked again, having not heard that the first call saved it
        return _text(f"The report is already saved, with report_id {content['report']['id']}; nothing more was saved. "
                     "End your turn.")
    if not (title and summary and body):
        raise ToolError("Give the title, the summary and the body.")
    full = content.get("full")
    if not (full or content.get("may_write")):
        raise ToolError("The user did not ask for a report. Answer with submit_answer.")
    if content["answer"]:
        raise ToolError("This question is already answered.")
    if not content.get("target"):
        raise ToolError("The user may not create reports in this cause. Answer with submit_answer, and say so.")
    citations = _checked(user_id, content, args)
    for c in citations:
        if not isinstance(c["n"], int):
            raise ToolError("Every citation needs its number n.")
    ai_jobs.note_event(job_id, "Writing the report and highlighting the quoted passages…")
    report = writer(user_id, content, _bare(title)[:180], body[:150_000], citations)
    ai_jobs.change(job_id, lambda c: c.update(answer={"text": summary[:20_000], "citations": citations},
                                              report=report, **_offer(content, args)))
    then = " Make any change to the allegations that the user asked for, or that keeps them in step with the report, then end" if content.get("may_allege") else " End"
    return _text(f"The report is saved, with report_id {report['id']}.{then} your turn.")


def _as_written(user_id: int, report_id: str) -> list:
    """When AI wrote this report, as far as the user's questions and analyses record; empty if it never did."""
    saved = []
    for row in storage.ai_job_rows(user_id, 200):
        content = storage.ai_job_content(row)
        for entry in [content.get("report"), *content.get("reports_made", []), *content.get("updated", {}).values()]:
            if entry and entry.get("id") == report_id:
                saved.append(entry.get("saved_at"))
    return saved


def update_report(job_id, user_id, content, args):
    """An ordinary question's rewrite of a report AI wrote."""
    report_id, title, body = (str(args.get(k, "")).strip() for k in ("report_id", "title", "body"))
    if content.get("full") or not content.get("may_write"):
        raise ToolError("The user did not ask for a report. Answer with submit_answer.")
    if report_id in content.get("updated", {}):  # asked again, having not heard that the first call saved it
        return _text(f"That report is already updated, as report_id {content['updated'][report_id]['id']}; nothing "
                     "more was saved.")
    if content["answer"]:
        raise ToolError("This question is already answered.")
    if not body:
        raise ToolError("Give the report_id and the whole body.")
    chosen = next((r for r in content["reports"] if r["id"] == report_id), None)
    held = storage.get_report(report_id) if chosen else None
    if held is None or report_id not in storage.accessible_ids(user_id, "report"):
        raise ToolError("That report is not among the selected ones.")
    if chosen["sections"] is not None and len(chosen["sections"]) < len(report_sections(held["doc"])):
        raise ToolError("Only some sections of that report are selected, so it can't be rewritten. Say so to the user.")
    written = _as_written(user_id, report_id)
    if not written:
        raise ToolError("Only a report that AI wrote for this user can be rewritten. Say so to the user.")
    if not content.get("target"):
        raise ToolError("The user may not create reports in this cause. Say so.")
    citations = _checked(user_id, content, args)
    for c in citations:
        if not isinstance(c["n"], int):
            raise ToolError("Every citation needs its number n.")
    # someone's own changes are not written over: the new version is then saved beside theirs
    in_place = (held["updated_at"] == held["created_at"] or held["updated_at"] in written) \
        and storage.get_role(user_id, "report", report_id) in ("owner", "editor")
    ai_jobs.note_event(job_id, f"Updating the report {held['name']}"[:300])
    report = writer(user_id, content, _bare(title or held["name"])[:180], body[:150_000], citations,
                    report_id if in_place else None)
    ai_jobs.change(job_id, lambda c: c.setdefault("updated", {}).update({report_id: report}))
    if in_place:
        return _text(f"Updated in place: report_id {report_id}.")
    return _text(f"That report has been changed by hand since AI wrote it (or may not be edited by this user), so it "
                 f"was left as it is and the new version saved beside it, with report_id {report['id']}. Tell the user.")


def _bare(title: str, *prefixes: str) -> str:
    """The title without the prefixes a report's name is given anyway: Claude often puts them in itself, having seen
    them in the names of earlier reports."""
    either = "|".join(map(re.escape, ("AI", *prefixes)))
    return re.sub(rf"^(?:\s*(?:{either})\s*:)+\s*", "", title, flags=re.IGNORECASE) or title


def _write_classed(job_id, user_id, content, args, title, body):
    """One of the reports of a full analysis."""
    cls, ids = args.get("class"), args.get("findings")
    known = {f["id"] for f in content["findings"]}
    cls = cls.strip().lower() if isinstance(cls, str) else ""
    if not (title and body) or not re.fullmatch(r"[a-z][a-z -]{0,39}", cls) or cls == "index" \
            or not isinstance(ids, list) or not set(ids) <= known:
        raise ToolError("Give the title, the body, the class (a word or short phrase: the task's, else main, supporting "
                        "or minor) and the ids of the findings it covers.")
    replaces = str(args.get("replaces") or "")
    same = next((r for r in content["reports_made"] if not r.get("superseded") and r["class"] == cls
                 and r["findings"] == sorted(set(ids))), None)
    if not replaces and same:  # asked again, having not heard that the first call saved it
        return _text(f"A {cls} report of these findings is already saved, with report_id {same['id']}; nothing more was "
                     "saved. To rewrite it, give that id as replaces.")
    old = next((r for r in content["reports_made"] if r["id"] == replaces and not r.get("superseded")
                and r["class"] != "index"), None)
    if replaces and old is None:
        raise ToolError("There is no such report to replace.")
    if old and not set(old["findings"]) <= set(ids):
        raise ToolError(f"The new report must cover all that the old one did: {', '.join(old['findings'])}.")
    if any(r is not old and set(r["findings"]) & set(ids) for r in ai_full.stale(content)):
        raise ToolError("A report of one of these findings is out of date: rewrite that one, with replaces.")
    if not old and len(content["reports_made"]) >= ai_full.MAX_REPORTS:
        raise ToolError("No more reports. Call finish_phase.")
    citations = _checked(user_id, content, args)
    for c in citations:
        if not isinstance(c["n"], int):
            raise ToolError("Every citation needs its number n.")
    title = _bare(title, cls)
    ai_jobs.note_event(job_id, f"Writing the {cls} report: {title}"[:300])
    # rewritten where it is, unless someone has edited it: then their text is kept, under a notice
    held = storage.get_report(old["id"]) if old else None
    in_place = held is not None and not ai_jobs.edited(old, held) \
        and storage.get_role(user_id, "report", old["id"]) in ("owner", "editor")
    report = writer(user_id, content, f"{cls.capitalize()}: {title}"[:180], body[:150_000], citations,
                    old["id"] if in_place else None)
    states = {f["id"]: ai_full.as_reported(f) for f in content["findings"] if f["id"] in ids}
    entry = {**report, "class": cls, "findings": sorted(set(ids)), "states": states}

    def keep(c):
        made = c["reports_made"]
        c["full"]["rewrites"] = c["full"].get("rewrites", 0) + bool(old)
        at = next((i for i, r in enumerate(made) if old and r["id"] == old["id"]), None)
        if at is not None and (in_place or held is None):  # rewritten, or deleted by its user
            made[at] = entry
            return
        if at is not None:
            made[at]["superseded"] = True
        made.append(entry)
    ai_jobs.change(job_id, keep)
    ai_jobs.sync_reports(job_id)
    left = ai_full.unreported(storage.ai_job_content(storage.ai_job_row(job_id)))
    return _text(f"Saved, with report_id {report['id']}. " + (
        f"Findings in no report yet: {', '.join(left)}." if left else "Every finding is in a report."))


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required}}


_STR, _INT = {"type": "string"}, {"type": "integer"}


def _objects(properties, required):
    return {"type": "array", "items": {"type": "object", "properties": properties, "required": required}}


_EVIDENCE = _objects({"text": _STR, "report_id": _STR, "ref": _STR}, ["text"])
_ALLEGATION_ITEMS = {
    "inculpatory": _EVIDENCE, "exculpatory": _EVIDENCE,
    "to_prove": _objects({"title": _STR, "summary": _STR, "evidence": {"type": "array", "items": _STR}}, ["title"])}
_CITATIONS = {"type": "array", "items": {
    "type": "object", "properties": {"n": _INT, "doc_id": _STR, "page": _INT, "quote": _STR},
    "required": ["n", "doc_id", "page", "quote"]}}

TOOLS = [
    _tool("list_materials", "The documents and reports the user selected.", {}, []),
    _tool("read_pages", f"The text of up to {PAGES_PER_READ} pages of a document.",
          {"doc_id": _STR, "first": _INT, "last": _INT}, ["doc_id", "first"]),
    _tool("view_page", "A picture of one page: for scans, handwriting, charts and tables. Give region [x, y, width, "
                       "height] (fractions of the page) to see that part enlarged.",
          {"doc_id": _STR, "page": _INT, "region": {"type": "array", "items": {"type": "number"}}}, ["doc_id", "page"]),
    _tool("page_overview", f"Small pictures of up to {OVERVIEW_PAGES} pages from `first`, to find your way. Does not "
                           "count as reading them.", {"doc_id": _STR, "first": _INT}, ["doc_id", "first"]),
    _tool("search_pages", "Lines of the selected documents' text containing any of the words or phrases, with page "
                          "numbers. Use it to find things before opening pages.",
          {"terms": {"type": "array", "items": _STR}, "doc_id": _STR}, ["terms"]),
    _tool("run_python", "Run a Python 3 script (standard library only; no network or files) to calculate, compare or "
                        "tabulate. `pages` is {doc_id: [text of page 1, ...]} and `titles` {doc_id: title}; print what "
                        "you want back.", {"code": _STR}, ["code"]),
    _tool("fetch_page", "The words of a web page or PDF on a government, PubMed Central, WHO, NICE, doi.org or Indian "
                        "legal site. The address leaves this server: put nothing identifying anyone in it.",
          {"url": _STR, "start": _INT}, ["url"]),
    _tool("read_report", "The text of one section of a selected report. A long section comes in parts: give part "
                         "(from 1) for the later ones.",
          {"report_id": _STR, "section": _INT, "part": _INT}, ["report_id", "section"]),
    _tool("search_literature", "Search PubMed for papers, reviews and guidelines; gives abstracts and links. The words "
                               "leave this server: never include anything that identifies a patient, doctor or hospital.",
          {"query": _STR}, ["query"]),
    _tool("save_paper", "Add an open-access article's PDF to the user's documents, by its PubMed number, so that you can "
                        "read it and cite its pages.", {"pmid": _STR, "why": {"type": "string", "description":
                        "in a line, why it is relevant to the case"}}, ["pmid"]),
    _tool("save_reference", "Add a judgment, guideline, protocol or web page that you have opened and rely on to the "
                            "user's documents (the AI References bucket), by its address, so that it is kept and can be "
                            "cited by page. Only from the sites fetch_page allows.",
          {"url": _STR, "title": _STR, "why": {"type": "string", "description": "in a line, why it is relevant to the case"}},
          ["url", "title", "why"]),
    _tool("list_allegations", "The cause's allegations with their evidence and points to prove, and the reports that can "
                              "be linked.", {}, []),
    _tool("add_allegation", "Add a new allegation. Evidence with a report_id links that report; to_prove items name "
                            "evidence by its ref or evidence_id.",
          {"title": _STR, "description": _STR, **_ALLEGATION_ITEMS}, ["title"]),
    _tool("add_to_allegation", "Add evidence (with a report_id, this links a report) or points to prove to an allegation "
                               "that is there. Nothing already in it is changed.",
          {"allegation_id": _STR, **_ALLEGATION_ITEMS}, ["allegation_id"]),
    _tool("propose_allegation_update", "Change what is already in an allegation: new wording, the report linked to "
                                       "evidence (report_id \"none\" to unlink), or remove an evidence item or point "
                                       "to prove. Where list_allegations says changes_made_at_once, it is done; else it "
                                       "waits for the user to agree, and nothing can be removed.",
          {"allegation_id": _STR, "title": _STR, "description": _STR,
           "evidence": _objects({"evidence_id": _STR, "text": _STR, "report_id": _STR, "remove": {"type": "boolean"}},
                                ["evidence_id"]),
           "to_prove": _objects({"to_prove_id": _STR, "title": _STR, "summary": _STR, "remove": {"type": "boolean"}},
                                ["to_prove_id"])},
          ["allegation_id"]),
    _tool("save_note", "Keep what you learnt from some pages; notes survive a restart of your session.",
          {"doc_id": _STR, "pages": _STR, "note": _STR}, ["doc_id", "pages", "note"]),
    _tool("record_pages", "Record pages you opened in this session: the facts that matter, or why they don't bear on "
                          "the case.",
          {"doc_id": _STR, "first": _INT, "last": _INT, "relevant": {"type": "boolean"}, "note": _STR},
          ["doc_id", "first", "relevant", "note"]),
    _tool("ask_question", "Put a question to the Worker.", {"question": _STR}, ["question"]),
    _tool("answer_question", "Answer one of the Questioner's questions.", {"question_id": _STR, "answer": _STR},
          ["question_id", "answer"]),
    _tool("check_finding", "Give your verdict on a finding.",
          {"finding_id": _STR, "verdict": {"type": "string", "enum": ["upheld", "challenged"]}, "reason": _STR},
          ["finding_id", "verdict", "reason"]),
    _tool("finish_phase", "End your part, once its work is done.", {"summary": _STR}, []),
    _tool("record_finding", "Add a finding to the ledger, or update one by its finding_id. reply: your answer to the "
                            "Checker's challenge.",
          {"finding_id": _STR, "claim": _STR, "status": {"type": "string", "enum": list(ai_full.STATUSES)},
           "detail": _STR, "reply": _STR, "citations": _objects({"doc_id": _STR, "page": _INT, "quote": _STR},
                                                 ["doc_id", "page", "quote"])},
          ["status"]),
    _tool("black_out", "Black out personal information in a document. terms: words to black out wherever they occur as "
                       "whole words on any page with text (a name and each way it is written, a number, an address "
                       "line). page and regions [[x, y, width, height], ...], as fractions of the page: for scans, "
                       "handwriting, signatures, stamps, photographs and barcodes.",
          {"doc_id": _STR, "terms": {"type": "array", "items": {"type": "string"}}, "page": _INT,
           "regions": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}}}, ["doc_id"]),
    _tool("notebook", "Write in the team's working notebook for this analysis, or change an entry by entry_id (done: "
                      "true once dealt with).", {"text": _STR, "entry_id": _STR, "done": {"type": "boolean"}}, []),
    _tool("remember", "Keep something about this cause for later questions and analyses: a lead still to follow, a fact "
                      "hard to find again, a correction or preference of the user's. Give entry_id to rewrite an entry.",
          {"text": _STR, "entry_id": _STR}, ["text"]),
    _tool("forget", "Remove an entry of your memory that is wrong or done with.", {"entry_id": _STR}, ["entry_id"]),
    _tool("ask_user", "Ask the user for a clarification you cannot do without, then end your turn.",
          {"question": _STR}, ["question"]),
    _tool("submit_answer", "Give the final answer (Markdown) with its citations.",
          {"answer": _STR, "citations": _CITATIONS}, ["answer", "citations"]),
    _tool("write_report", "Write the report the user asked for, in place of submit_answer. body: the whole report in "
                          "Markdown (headings, paragraphs, lists, tables) citing [n]; summary: a short Markdown summary "
                          "shown to the user as the answer.",
          {"title": _STR, "summary": _STR, "body": _STR, "citations": _CITATIONS},
          ["title", "summary", "body", "citations"]),
]


_STRONGER = {"type": "boolean", "description": "true if the user is evidently after a stronger argument for their side"}
for _t in TOOLS:
    if _t["name"] in ("submit_answer", "write_report"):
        _t["inputSchema"]["properties"]["stronger_argument"] = _STRONGER


TOOLS.append(_tool(
    "update_report", "Rewrite a selected report that AI wrote, when the user asks to update, revise or add to it. body: "
    "the whole report as it should now read, in Markdown citing [n]; what you leave out is lost. Once per report; then "
    "finish with submit_answer, saying what changed. title: only to rename it.",
    {"report_id": _STR, "title": _STR, "body": _STR, "citations": _CITATIONS}, ["report_id", "body", "citations"]))


def record_turn(job_id, user_id, content, args):
    said = {}
    ai_jobs.change(job_id, lambda c: said.update(problem=ai_think.record(c["think"], args)))
    if said["problem"]:
        raise ToolError(said["problem"])
    ai_jobs.note_event(job_id, f"{ai_think.title(content['think'])} has had its say.")
    return _text("Recorded. End your turn.")


TOOLS.append(_tool(
    "record_turn", "Record your turn, then end it.",
    {"text": _STR, "dropped": _STR, "find": {"type": "array", "items": _STR}, "new_objections": {"type": "boolean"}},
    ["text"]))


def _offer(content: dict, args: dict) -> dict:
    """Whether to offer "think harder" with this answer."""
    return {"offer_think": True} if args.get("stronger_argument") is True and not content.get("think") else {}


def affidavit_certificate(job_id, user_id, content, args):
    return _text(ai_full.AFFIDAVIT_CERTIFICATE)


TOOLS.append(_tool(
    "affidavit_certificate", "Call before writing an evidence affidavit that relies on any digital document "
    "(photograph, screenshot, email, recording, printout from a website): gives the certificate it must end with.", {}, []))


# For a full analysis the report tool differs: one of several, classed, listing the findings it covers.
_CLASSED = _tool("write_report", "Write one report of the analysis. body: the whole report in Markdown citing [n].",
                 {"title": _STR, "class": {"type": "string", "description": "As the task names them, else one of: "
                  + ", ".join(ai_full.CLASSES)}, "body": _STR,
                  "findings": {"type": "array", "items": _STR}, "citations": _CITATIONS,
                  "replaces": {"type": "string", "description": "The id of the out-of-date report this rewrites."}},
                 ["title", "class", "body", "findings", "citations"])
_FULL_ONLY = {"notebook", "record_pages", "record_finding", "ask_question", "answer_question", "check_finding", "finish_phase"}


def tools_for(job_id: str) -> list:
    return [t for t in _tools_for(job_id) if t["name"] != "run_python" or ai_tools_extra.can_run_python()]


def _tools_for(job_id: str) -> list:
    row = storage.ai_job_row(job_id)
    content = storage.ai_job_content(row) if row is not None else {}
    if content.get("full"):
        full = content["full"]
        # a kept agent is told its tools once, so all of its parts'; what each part may use is checked in call()
        names = ai_full.AGENT_TOOLS[ai_full.agent(full)] if ai_jobs.KEEP_AGENTS else ai_full.tools(full)
        names = names if content.get("may_allege") else names - ai_full._ALLEGATIONS
        return [_CLASSED if t["name"] == "write_report" else t for t in TOOLS if t["name"] in names]
    if content.get("think"):
        names = ai_think.tools(content["think"])
        return [t for t in TOOLS if t["name"] in names]
    hidden = _FULL_ONLY if content.get("may_write") else _FULL_ONLY | {"write_report", "update_report", "affidavit_certificate"}
    hidden = hidden | {"record_turn"}
    # what a blacking-out run learns is what must not be kept
    hidden = hidden | ({"remember", "save_paper", "save_reference"} if content.get("may_redact") else {"black_out"})
    if not content.get("may_allege"):
        hidden = hidden | ai_full._ALLEGATIONS
    return [t for t in TOOLS if t["name"] not in hidden]

_HANDLERS = {f.__name__: f for f in (list_materials, read_pages, view_page, read_report, save_note, ask_user,
                                     submit_answer, write_report, update_report, affidavit_certificate, record_turn,
                                     search_literature, save_paper, save_reference,
                                     list_allegations, add_allegation, add_to_allegation,
                                     propose_allegation_update, record_pages, record_finding,
                                     ask_question, answer_question, check_finding, finish_phase,
                                     page_overview, search_pages, run_python, fetch_page, remember, forget, notebook, black_out)}


# Tools that save an answer or a report take turns within a job: a call made again while the first is still saving waits
# for it, then finds it done.
_SAVING = {"write_report", "update_report", "submit_answer"}
_saving: dict = {}


def call(job_id: str, name: str, args: dict) -> tuple[list, bool]:
    """Runs a tool for a job: (content blocks, whether it is an error)."""
    blocks, failed = _dispatch(job_id, name, args)
    row = storage.ai_job_row(job_id)
    if row is not None and not storage.ai_job_content(row).get("may_redact"):
        ai_record.call(job_id, name, args or {}, blocks, failed)
    return blocks, failed


def _dispatch(job_id: str, name: str, args: dict) -> tuple[list, bool]:
    if name in _SAVING:
        with _saving.setdefault(job_id, threading.Lock()):
            return _call(job_id, name, args)
    return _call(job_id, name, args)


def _call(job_id: str, name: str, args: dict) -> tuple[list, bool]:
    row = storage.ai_job_row(job_id)
    if row is None or row["state"] != "running" or name not in _HANDLERS:
        return _text("Not available."), True
    try:
        content = storage.ai_job_content(row)
        if content.get("may_redact") and name == "remember":
            return _text("Not available while blacking out: keep nothing of what you see."), True
        if content.get("may_redact") and name in ("save_paper", "save_reference"):
            return _text("Not available while blacking out."), True
        if content.get("full") and name not in ai_full.allowed(content) \
                or not content.get("full") and name in _FULL_ONLY \
                or content.get("think") and name not in ai_think.tools(content["think"]) \
                or not content.get("think") and name == "record_turn":
            return _text("Not available in this part. If you have finished, end your turn."), True
        result = _HANDLERS[name](job_id, row["user_id"], content, args or {})
        if content.get("full") and name in ("record_finding", "check_finding"):
            try:
                ai_jobs.sync_reports(job_id)
            except Exception:  # the finding is recorded all the same
                ai_jobs.log.exception("Could not mark an AI report out of date")
        if content.get("full") and name in ("record_pages", "record_finding", "check_finding", "write_report"):
            ai_jobs.record_run(job_id)
        return result, False
    except ToolError as exc:
        return _text(str(exc)), True

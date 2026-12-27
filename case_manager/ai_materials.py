"""What the AI workspace gives Claude, and the tools it reads it with (served over MCP by ai_web.py). Everything is
limited to the documents and reports selected for the job, and to what the person who asked may still see. What is
blacked out on a page is left out of its text and covered in its picture."""

from __future__ import annotations

import base64
import io
import json
import unicodedata

from PIL import Image

import ai_jobs
import storage

PAGES_PER_READ = 10
CHARS_PER_READ = 60_000


class ToolError(Exception):
    pass


class Pages:
    """The document pages, through the app's own readers (given by ai_web.init): count(doc_id), runs(doc_id, page)
    (the text, without what is blacked out), png(doc_id, page, width, clip, marks) and part(run, start, end)."""

    def __init__(self, count, runs, png, part):
        self.count, self.runs, self.png, self.part = count, runs, png, part


pages: Pages | None = None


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

def _document(user_id: int, content: dict, doc_id) -> dict:
    found = next((d for d in content["documents"] if d["id"] == doc_id), None)
    if found is None:
        raise ToolError(f"Document {doc_id!r} is not among the selected ones.")
    if storage.get_role(user_id, "source", doc_id) is None:
        raise ToolError("The user no longer has access to that document.")
    return found


def _page(doc: dict, page) -> int:
    if not isinstance(page, int) or not 1 <= page <= doc["pages"]:
        raise ToolError(f"{doc['id']} has pages 1 to {doc['pages']}.")
    return page


def page_text(doc_id: str, page: int) -> str:
    return "\n".join(run["t"] for run in pages.runs(doc_id, page) or [])


def _mark_read(job_id: str, doc_id: str, numbers) -> None:
    def edit(c):
        c["read"][doc_id] = sorted(set(c["read"].get(doc_id, [])) | set(numbers))
    ai_jobs.change(job_id, edit)


def _text(value: str) -> list:
    return [{"type": "text", "text": value}]


def list_materials(job_id, user_id, content, args):
    documents = [{"doc_id": d["id"], "title": d["title"], "pages": d["pages"],
                  "pages_read_before": content["read"].get(d["id"], [])} for d in content["documents"]]
    reports = []
    for chosen in content["reports"]:
        report = storage.get_report(chosen["id"])
        if report and storage.get_role(user_id, "report", chosen["id"]):
            sections = report_sections(report["doc"])
            reports.append({"report_id": chosen["id"], "name": report["name"], "sections": [
                {"section": i, "title": s["title"], "chars": len(s["text"])} for i, s in enumerate(sections)
                if chosen["sections"] is None or i in chosen["sections"]]})
    return _text(json.dumps({"documents": documents, "reports": reports}, ensure_ascii=False))


def read_pages(job_id, user_id, content, args):
    doc = _document(user_id, content, args.get("doc_id"))
    first = _page(doc, args.get("first"))
    last = min(_page(doc, args.get("last", first)), first + PAGES_PER_READ - 1)
    out, size, done = [], 0, []
    for number in range(first, last + 1):
        text = page_text(doc["id"], number)
        if size + len(text) > CHARS_PER_READ and done:
            out.append(f"(Stopped before page {number}; ask for it separately.)")
            break
        size += len(text)
        done.append(number)
        out.append(f"--- {doc['id']} page {number} ---\n" + (text or "(no text layer: use view_page to look at it)"))
    _mark_read(job_id, doc["id"], [n for n in done if page_text(doc["id"], n)])
    ai_jobs.note_event(job_id, f"Read {doc['title']}, page{'s' if len(done) > 1 else ''} "
                               f"{done[0]}{f'–{done[-1]}' if len(done) > 1 else ''}.")
    return _text("\n\n".join(out))


def view_page(job_id, user_id, content, args):
    doc = _document(user_id, content, args.get("doc_id"))
    number = _page(doc, args.get("page"))
    png = pages.png(doc["id"], number, 1300, None, [])
    jpeg = io.BytesIO()
    Image.open(io.BytesIO(png)).convert("RGB").save(jpeg, "JPEG", quality=80)
    _mark_read(job_id, doc["id"], [number])
    ai_jobs.note_event(job_id, f"Looked at {doc['title']}, page {number}.")
    return [{"type": "image", "data": base64.b64encode(jpeg.getvalue()).decode("ascii"), "mimeType": "image/jpeg"}]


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
    ai_jobs.note_event(job_id, f"Read the report {report['name']}: {sections[index]['title']}.")
    return _text(sections[index]["text"][:CHARS_PER_READ])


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


def _squeeze(text: str) -> tuple[str, list[int]]:
    """`text` in one case, without spaces and with plain quotes and dashes, and where each character of that was."""
    out, at = [], []
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKC", char).casefold():
            if not c.isspace():
                out.append({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"}.get(c, c))
                at.append(i)
    return "".join(out), at


def locate(runs: list, quote: str) -> list | None:
    """The boxes (fractions of the page) of `quote` among a page's text runs; None if it isn't there."""
    text, starts = "", []
    for run in runs:
        starts.append(len(text))
        text += run["t"] + " "
    hay, at = _squeeze(text)
    needle = _squeeze(quote)[0]
    found = hay.find(needle) if needle else -1
    if found < 0:
        return None
    begin, end = at[found], at[found + len(needle) - 1] + 1
    return [pages.part(run, max(begin - s, 0), min(end - s, len(run["t"])))
            for run, s in zip(runs, starts) if begin < s + len(run["t"]) and end > s]


def submit_answer(job_id, user_id, content, args):
    answer = str(args.get("answer", "")).strip()
    if not answer:
        raise ToolError("Give the answer.")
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
    ai_jobs.change(job_id, lambda c: c.update(answer={"text": answer[:100_000], "citations": citations}))
    return _text("Saved. End your turn.")


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required}}


_STR, _INT = {"type": "string"}, {"type": "integer"}

TOOLS = [
    _tool("list_materials", "The documents and reports the user selected.", {}, []),
    _tool("read_pages", f"The text of up to {PAGES_PER_READ} pages of a document.",
          {"doc_id": _STR, "first": _INT, "last": _INT}, ["doc_id", "first"]),
    _tool("view_page", "A picture of one page: for scans, handwriting, charts and tables.",
          {"doc_id": _STR, "page": _INT}, ["doc_id", "page"]),
    _tool("read_report", "The text of one section of a selected report.",
          {"report_id": _STR, "section": _INT}, ["report_id", "section"]),
    _tool("save_note", "Keep what you learnt from some pages; notes survive a restart of your session.",
          {"doc_id": _STR, "pages": _STR, "note": _STR}, ["doc_id", "pages", "note"]),
    _tool("ask_user", "Ask the user for a clarification you cannot do without, then end your turn.",
          {"question": _STR}, ["question"]),
    _tool("submit_answer", "Give the final answer (Markdown) with its citations.",
          {"answer": _STR, "citations": {"type": "array", "items": {
              "type": "object", "properties": {"n": _INT, "doc_id": _STR, "page": _INT, "quote": _STR},
              "required": ["n", "doc_id", "page", "quote"]}}}, ["answer", "citations"]),
]

_HANDLERS = {f.__name__: f for f in (list_materials, read_pages, view_page, read_report, save_note, ask_user,
                                     submit_answer)}


def call(job_id: str, name: str, args: dict) -> tuple[list, bool]:
    """Runs a tool for a job: (content blocks, whether it is an error)."""
    row = storage.ai_job_row(job_id)
    if row is None or row["state"] != "running" or name not in _HANDLERS:
        return _text("Not available."), True
    try:
        return _HANDLERS[name](job_id, row["user_id"], storage.ai_job_content(row), args or {}), False
    except ToolError as exc:
        return _text(str(exc)), True

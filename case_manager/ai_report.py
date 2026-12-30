"""The report Claude writes: its Markdown turned into the report editor's document, with the quoted part of each
source (highlighted on the document by app.py) placed after the passage that first cites it."""

from __future__ import annotations

import re

# A link is made only to the literature sites: anything else a document might slip in stays as words.
_SITES = (r"https://(?:(?:[a-z0-9-]+\.)*(?:gov\.in|nic\.in|ncbi\.nlm\.nih\.gov|who\.int|nice\.org\.uk)|doi\.org|"
          r"(?:www\.)?(?:indiankanoon\.org|livelaw\.in|barandbench\.com|casemine\.com|latestlaws\.com|scconline\.com|medicaldialogues\.in|taxguru\.in))/[^\s)\]>]*[^\s)\]>.,;:]")
_INLINE = re.compile(r"\*\*(.+?)\*\*|(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])|`([^`]+)`"
                     rf"|\[([^\]]+)\]\(({_SITES})\)|({_SITES})")
_MARKER = re.compile(r"\[(\d+)\]")
_ITEM = re.compile(r"^\s*(?:([-*+])|(\d+)[.)])\s+(.*)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def _inline(text: str, marks: tuple = ()) -> list:
    out, at = [], 0

    def plain(part):
        if part:
            out.append({"type": "text", "text": part, **({"marks": [{"type": m} for m in marks]} if marks else {})})

    for found in _INLINE.finditer(text):
        plain(text[at:found.start()])
        bold, italic, code, label, href, bare = found.groups()
        if href or bare:
            out.append({"type": "text", "text": label or bare,
                        "marks": [*({"type": m} for m in marks), {"type": "link", "attrs": {"href": href or bare}}]})
        elif code is not None:
            out.append({"type": "text", "text": code, "marks": [{"type": m} for m in (*marks, "code")]})
        else:
            out.extend(_inline(bold or italic, (*marks, "bold" if bold else "italic")))
        at = found.end()
    plain(text[at:])
    return out


def paragraph(text: str, *marks) -> dict:
    return {"type": "paragraph", "content": _inline(text, marks)}


def heading(text: str, level: int) -> dict:
    return {"type": "heading", "attrs": {"level": level}, "content": _inline(text)}


_CENTRED = re.compile(r"^->\s*(.*?)\s*<-$")  # a line to be centred, such as one of a cause title


def _cells(line: str) -> list:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def blocks(markdown: str) -> list[tuple[dict, str]]:
    """[(editor block, the source text of it)] for the Markdown: headings, paragraphs, lists and tables."""
    lines, out, i = markdown.replace("\r", "").split("\n"), [], 0
    while i < len(lines):
        line = lines[i].strip()
        start = i
        if not line:
            i += 1
            continue
        head, item, centred = _HEADING.match(line), _ITEM.match(lines[i]), _CENTRED.match(line)
        if centred:
            node = {**paragraph(centred.group(1)), "attrs": {"textAlign": "center"}}
            i += 1
        elif head:
            node = heading(head.group(2), min(len(head.group(1)), 4))
            i += 1
        elif line.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]):
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            width = len(rows[0])
            node = {"type": "table", "content": [{"type": "tableRow", "content": [
                {"type": "tableHeader" if n == 0 else "tableCell", "content": [paragraph(cell)]}
                for cell in (row + [""] * width)[:width]]} for n, row in enumerate(rows)]}
        elif item:
            ordered, entries = item.group(2) is not None, []
            while i < len(lines):
                found = _ITEM.match(lines[i])
                if found and (found.group(2) is not None) == ordered:
                    entries.append(found.group(3))
                elif entries and lines[i].startswith((" ", "\t")) and lines[i].strip():
                    entries[-1] += " " + lines[i].strip()
                else:
                    break
                i += 1
            node = {"type": "orderedList" if ordered else "bulletList",
                    "content": [{"type": "listItem", "content": [paragraph(e)]} for e in entries]}
        else:
            text = []
            while i < len(lines) and lines[i].strip() and not _HEADING.match(lines[i].strip()) \
                    and not _ITEM.match(lines[i]) and not lines[i].strip().startswith("|") \
                    and not _CENTRED.match(lines[i].strip()):
                text.append(lines[i].strip())
                i += 1
            if not text:  # a lone line starting with "|" that isn't a table
                text, i = [line], i + 1
            node = paragraph(" ".join(text))
        out.append((node, "\n".join(lines[start:i])))
    return out


def build(notice: str, markdown: str, citations: list, snippet) -> dict:
    """The report document. `snippet(citation)` gives {"url", "width", "height"} for the highlighted part of a
    checked quote, or None when the report can only quote it."""
    content, placed = [paragraph(notice, "italic")], set()
    by_number = {c["n"]: c for c in citations}

    def place(cite):
        placed.add(cite["n"])
        label = f"[{cite['n']}] {cite['title']}, page {cite['page']}"
        picture = snippet(cite) if cite["checked"] else None
        if picture:
            content.append({"type": "image", "attrs": {"src": picture["url"], "alt": label, "width": picture["width"],
                                                       "height": picture["height"], "refStyle": "both"}})
            content.append(paragraph(label, "italic"))
        else:
            why = "" if cite["checked"] else " (a scanned page: the quote has not been machine-checked)"
            content.append(paragraph(f"{label}{why}: “{cite['quote']}”", "italic"))

    for node, source in blocks(markdown):
        content.append(node)
        if node["type"] != "heading":
            for number in dict.fromkeys(int(n) for n in _MARKER.findall(source)):
                if number in by_number and number not in placed:
                    place(by_number[number])
    rest = [c for c in citations if c["n"] not in placed]
    if rest:
        content.append(heading("Other passages relied on", 2))
        for cite in rest:
            place(cite)
    return {"type": "doc", "content": content}

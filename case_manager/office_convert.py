"""Word (.docx) and Excel (.xlsx, .xlsm, .xls) files to PDF, using Python libraries only.

The result keeps the content -- text, formatting, numbering, tables, pictures, headers and footers -- but not Word's
or Excel's exact layout: lines and pages can break elsewhere, and charts, shapes and drawings are left out.

The web app runs this as a separate program (see convert()): the file goes in on stdin and the PDF comes out on
stdout, so nothing unencrypted is written to disk, and a file too big for the server's memory ends only that process.
"""
from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import sys
import threading
import zipfile
from datetime import date, datetime, time
from html import escape

EXTENSIONS = (".docx", ".xlsx", ".xlsm", ".xls")

MAX_INPUT_BYTES = 25 * 1024 * 1024
MAX_UNZIPPED_BYTES = 150 * 1024 * 1024
MAX_CELLS = 30000
MAX_PAGES = 1000
MEMORY_LIMIT_BYTES = 450 * 1024 * 1024
TIMEOUT_SECONDS = 90  # nginx waits 120 s for an answer
PIECE = 64 * 1024


class ConversionError(Exception):
    """A file that can't be converted; the message is for the person who uploaded it."""


def convert(chunks, ext: str):
    """The PDF for an uploaded Word or Excel file, made in a child process. `chunks`: the file's bytes, piece by piece;
    each is passed straight to the child, and the PDF comes back as an iterator of pieces, so this process never holds
    either whole. Raises ConversionError: from the call if the file can't be converted, or from the iterator if the
    child fails part way through its answer."""
    # The child gets no environment of ours: it has no use for the database's address or other secrets.
    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), ext], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"LC_ALL": "C.UTF-8"})
    errors = bytearray()
    drain = threading.Thread(target=_keep_tail, args=(child.stderr, errors), daemon=True)
    drain.start()
    timed_out = threading.Event()

    def stop():
        timed_out.set()
        child.kill()

    timer = threading.Timer(TIMEOUT_SECONDS, stop)
    timer.daemon = True

    def clean_up():
        timer.cancel()
        if child.poll() is None:
            child.kill()
        child.wait()
        drain.join()
        for pipe in (child.stdin, child.stdout, child.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    def failure():
        child.wait()
        drain.join()
        text = errors.decode("utf-8", "replace").strip()
        if timed_out.is_set():
            return ConversionError("This file takes too long to convert. Save it as a PDF and upload that.")
        if child.returncode == 2 and text:
            return ConversionError(text.splitlines()[-1])
        print(f"office_convert failed ({child.returncode}): {text[-2000:]}", file=sys.stderr)
        return ConversionError("This file couldn't be converted. Save it as a PDF and upload that.")

    try:
        size = 0
        try:
            for chunk in chunks:
                size += len(chunk)
                if size > MAX_INPUT_BYTES:
                    raise ConversionError(f"Word and Excel files can be at most {MAX_INPUT_BYTES // (1024 * 1024)} MB. "
                                          "Save this one as a PDF and upload that.")
                child.stdin.write(chunk)
            child.stdin.close()
        except BrokenPipeError:
            raise failure() from None
        timer.start()  # once the child has the whole file: a slow upload doesn't count against it
        first = child.stdout.read(PIECE)
        if not first.startswith(b"%PDF-"):
            raise failure()
    except BaseException:
        clean_up()
        raise

    def pieces():
        try:
            piece = first
            while piece:
                yield piece
                piece = child.stdout.read(PIECE)
            if child.wait() != 0:
                raise failure()
        finally:
            clean_up()

    return pieces()


def _keep_tail(pipe, into: bytearray) -> None:
    """Reads a pipe to its end, keeping the last few KB: a child must never block on a full one."""
    for piece in iter(lambda: pipe.read(4096), b""):
        into += piece
        del into[:-8192]


# ---------------------------------------------------------------------------
# Common to both
# ---------------------------------------------------------------------------

CSS = """
  body { font-family: sans-serif; font-size: 11pt; line-height: 1.3; }
  p, h1, h2, h3, h4, h5, h6 { margin: 0 0 6pt 0; }
  h1 { font-size: 16pt; } h2 { font-size: 14pt; } h3 { font-size: 12pt; } h4, h5, h6 { font-size: 11pt; }
  table { border-spacing: 0; border-top: 0.75pt solid #777; border-left: 0.75pt solid #777; margin: 0 0 6pt 0; }
  td { border: 0; border-right: 0.75pt solid #777; border-bottom: 0.75pt solid #777; padding: 2pt 4pt;
       vertical-align: top; text-align: left; }
  td p { margin: 0; }
  div.w { font-size: 1pt; line-height: 0; margin: 0; height: 0; }
"""
_NBSP_EM = 0.278  # width of a no-break space, in ems
_CELL_FRAME_PT = 9


def _spacer(width_pt: float) -> str:
    """fitz.Story ignores width settings and sizes columns from their content, so a column's width is imposed by an
    invisible line of no-break spaces that wide in its first cell."""
    return f'<div class="w">{"&#160;" * max(1, int((width_pt - _CELL_FRAME_PT) / _NBSP_EM))}</div>'


def _table_html(rows: list, widths: list[float]) -> str:
    """`rows`: lists of (column, colspan, rowspan, style, inner html). A first, unframed row sets the column widths.
    fitz.Story draws cells merged down rows wrongly, so such a cell is instead followed by blank cells below it, with
    no line between them."""
    sizing = "".join(f'<td style="border:0;padding:0 4pt">{_spacer(w)}</td>' for w in widths)
    out = [f"<tr>{sizing}</tr>"]
    below = {}  # row number -> blank cells owed to it by cells merged down into it
    for n, cells in enumerate(rows):
        line = below.pop(n, [])
        for col, span, down, style, inner in cells:
            line.append((col, span, f"{style};border-bottom:0" if down > 1 else style, inner))
            for k in range(1, down):
                open_edge = ";border-bottom:0" if k < down - 1 else ""
                below.setdefault(n + k, []).append((col, span, style + open_edge, ""))
        tds = []
        for _, span, style, inner in sorted(line, key=lambda c: c[0]):
            attrs = f' colspan="{span}"' if span > 1 else ""
            tds.append(f'<td{attrs} style="{style}">{inner or "&#160;"}</td>')
        out.append(f"<tr>{''.join(tds)}</tr>")
    return f"<table>{''.join(out)}</table>"


def _story_pdf(fitz, html: str, width: float, height: float, margins: tuple, pages_left: int) -> bytes:
    mediabox = fitz.Rect(0, 0, width, height)
    left, top, right, bottom = margins
    where = fitz.Rect(left, top, width - right, height - bottom)
    story = fitz.Story(html=f"<html><body>{html}</body></html>", user_css=CSS)
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    more, pages = 1, 0
    while more:
        if pages >= pages_left:
            raise ConversionError(f"This file runs to more than {MAX_PAGES} pages. Upload a smaller part of it.")
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

def _roman(n: int) -> str:
    out = ""
    for value, digits in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"),
                          (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= value:
            out, n = out + digits, n - value
    return out


def _letters(n: int) -> str:
    return chr(ord("a") + (n - 1) % 26) * ((n - 1) // 26 + 1) if n > 0 else ""


def _number(n: int, fmt: str) -> str:
    if fmt == "lowerLetter":
        return _letters(n)
    if fmt == "upperLetter":
        return _letters(n).upper()
    if fmt == "lowerRoman":
        return _roman(n)
    if fmt == "upperRoman":
        return _roman(n).upper()
    if fmt == "decimalZero":
        return f"{n:02d}"
    return str(n)


class _Docx:
    def __init__(self, data: bytes):
        import docx
        from docx.oxml.ns import qn

        self.qn = qn
        self.doc = docx.Document(io.BytesIO(data))
        self.styles = {s.get(qn("w:styleId")): s for s in self.doc.styles.element.findall(qn("w:style"))}
        defaults = self.doc.styles.element.find(f"{qn('w:docDefaults')}")
        self.default_r = defaults.find(f".//{qn('w:rPr')}") if defaults is not None else None
        self.default_p = defaults.find(f".//{qn('w:pPr')}") if defaults is not None else None
        self.default_style = next((s for s in self.styles.values() if s.get(qn("w:type")) == "paragraph"
                                   and s.get(qn("w:default")) in ("1", "true")), None)
        self._load_numbering()
        section = self.doc.sections[0]
        pt = lambda v, default: v / 12700 if v is not None else default
        self.width, self.height = pt(section.page_width, 595), pt(section.page_height, 842)
        self.margins = (pt(section.left_margin, 72), pt(section.top_margin, 72),
                        pt(section.right_margin, 72), pt(section.bottom_margin, 72))
        self.content_width = self.width - self.margins[0] - self.margins[2] - 24

    # -- properties, through the style chain ---------------------------------

    def _val(self, el, name="w:val"):
        return None if el is None else el.get(self.qn(name))

    def _on(self, el):
        return None if el is None else self._val(el) not in ("0", "false", "none")

    def _chain(self, style_id):
        seen = set()
        style = self.styles.get(style_id) if style_id else self.default_style
        while style is not None and style not in seen:
            seen.add(style)
            yield style
            based = style.find(self.qn("w:basedOn"))
            style = self.styles.get(self._val(based)) if based is not None else None

    def _prop(self, sources, tag):
        """The first element `tag` among the property blocks `sources`, nearest first."""
        for source in sources:
            if source is not None:
                found = source.find(self.qn(tag))
                if found is not None:
                    return found
        return None

    # -- numbering -------------------------------------------------------------

    def _load_numbering(self):
        qn = self.qn
        self.numbers, self.counters, self.started = {}, {}, set()
        try:
            root = self.doc.part.numbering_part.element
        except (KeyError, NotImplementedError, AttributeError):
            return
        abstract = {a.get(qn("w:abstractNumId")): a for a in root.findall(qn("w:abstractNum"))}
        for num in root.findall(qn("w:num")):
            key = self._val(num.find(qn("w:abstractNumId")))
            if key not in abstract:
                continue
            levels = {}
            for lvl in abstract[key].findall(qn("w:lvl")):
                levels[int(lvl.get(qn("w:ilvl")))] = {
                    "start": int(self._val(lvl.find(qn("w:start"))) or 1),
                    "fmt": self._val(lvl.find(qn("w:numFmt"))) or "decimal",
                    "text": self._val(lvl.find(qn("w:lvlText"))) or "",
                    "pPr": lvl.find(qn("w:pPr")),
                }
            overrides = {}
            for o in num.findall(qn("w:lvlOverride")):
                start = o.find(qn("w:startOverride"))
                if start is not None:
                    overrides[int(o.get(qn("w:ilvl")))] = int(self._val(start))
            self.numbers[num.get(qn("w:numId"))] = (key, levels, overrides)

    def _label(self, num_id, level):
        key, levels, overrides = self.numbers[num_id]
        counts = self.counters.setdefault(key, {})
        if level in overrides and (num_id, level) not in self.started:
            self.started.add((num_id, level))
            counts[level] = overrides[level]
        else:
            counts[level] = counts[level] + 1 if level in counts else levels[level]["start"]
        for deeper in [k for k in counts if k > level]:
            del counts[deeper]
        spec = levels[level]
        if spec["fmt"] == "bullet":
            return "•"
        if spec["fmt"] == "none":
            return ""

        def fill(match):
            i = int(match.group(1)) - 1
            if i not in levels:
                return ""
            return _number(counts.get(i, levels[i]["start"]), levels[i]["fmt"])

        return re.sub(r"%(\d)", fill, spec["text"])

    # -- content -----------------------------------------------------------------

    def children(self, el):
        """Block or inline children, seeing through wrappers; deleted (tracked) text is left out."""
        qn = self.qn
        for child in el.iterchildren():
            tag = child.tag
            if tag in (qn("w:sdt"),):
                content = child.find(qn("w:sdtContent"))
                if content is not None:
                    yield from self.children(content)
            elif tag in (qn("w:ins"), qn("w:smartTag"), qn("w:customXml"), qn("w:fldSimple"), qn("w:moveTo")):
                yield from self.children(child)
            elif tag not in (qn("w:del"), qn("w:moveFrom")):
                yield child

    def run(self, r, part, base):
        """A run as (html, text boxes). `base`: the paragraph's own run properties, from its style chain."""
        qn = self.qn
        rpr = r.find(qn("w:rPr"))
        char_style = self._prop([rpr], "w:rStyle")
        sources = [rpr]
        if char_style is not None:
            sources += [s.find(qn("w:rPr")) for s in self._chain(self._val(char_style))]
        sources += base
        if self._on(self._prop(sources, "w:vanish")):
            return "", []
        boxes, out = [], []

        def walk(el):
            for c in el.iterchildren():
                tag = c.tag
                if tag == qn("w:t"):
                    text = escape(c.text or "")
                    out.append(re.sub(r"  +", lambda m: "&#160;" * (len(m.group()) - 1) + " ", text))
                elif tag == qn("w:tab"):
                    out.append("&#160;" * 6)
                elif tag in (qn("w:br"), qn("w:cr")):
                    out.append("\f" if self._val(c, "w:type") == "page" else "<br/>")
                elif tag == qn("w:noBreakHyphen"):
                    out.append("‑")
                elif tag == qn("w:sym"):
                    out.append("•")
                elif tag == qn("w:footnoteReference"):
                    out.append(f"<sup>{escape(self._val(c, 'w:id') or '')}</sup>")
                elif tag in (qn("w:drawing"), qn("w:pict"), qn("w:object")):
                    inside = list(c.iter(qn("w:txbxContent")))
                    if inside:
                        boxes.extend(inside)
                    else:
                        out.append(self.picture(c, part))
                elif tag.endswith("}AlternateContent"):
                    # two versions of the same thing: take the first
                    if len(c):
                        walk(c[0])

        walk(r)
        html = "".join(out)
        if not html:
            return "", boxes
        css = []
        size = self._prop(sources, "w:sz")
        if size is not None:
            css.append(f"font-size:{int(self._val(size)) / 2:g}pt")
        color = self._val(self._prop(sources, "w:color"))
        if color and re.fullmatch(r"[0-9A-Fa-f]{6}", color):
            css.append(f"color:#{color}")
        fonts = self._prop(sources, "w:rFonts")
        font = (self._val(fonts, "w:ascii") or "").lower()
        if any(n in font for n in ("times", "cambria", "georgia", "garamond", "book")):
            css.append("font-family:serif")
        elif "courier" in font or "consolas" in font:
            css.append("font-family:monospace")
        if self._val(self._prop(sources, "w:highlight")) not in (None, "none"):
            css.append("background-color:#fff29a")
        if self._on(self._prop(sources, "w:caps")):
            html = re.sub(r">[^<]*<|^[^<&]+|[^>;]+$", lambda m: m.group().upper(), html)
        if css:
            html = f'<span style="{";".join(css)}">{html}</span>'
        if self._on(self._prop(sources, "w:b")):
            html = f"<b>{html}</b>"
        if self._on(self._prop(sources, "w:i")):
            html = f"<i>{html}</i>"
        underline = self._prop(sources, "w:u")
        if underline is not None and self._val(underline) not in (None, "none"):
            html = f"<u>{html}</u>"
        if self._on(self._prop(sources, "w:strike")):
            html = f"<s>{html}</s>"
        align = self._val(self._prop(sources, "w:vertAlign"))
        if align in ("superscript", "subscript"):
            tag = "sup" if align == "superscript" else "sub"
            html = f"<{tag}>{html}</{tag}>"
        return html, boxes

    def picture(self, el, part):
        qn = self.qn
        ids = [b.get(qn("r:embed")) for b in el.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}blip")]
        ids += [b.get(qn("r:id")) for b in el.iter("{urn:schemas-microsoft-com:vml}imagedata")]
        extent = next((e for e in el.iter(qn("wp:extent"))), None)
        out = []
        for rid in filter(None, ids):
            try:
                from PIL import Image

                blob = part.related_parts[rid].blob
                with Image.open(io.BytesIO(blob)) as im:
                    w, h, kind = im.width, im.height, im.format
                    if kind not in ("PNG", "JPEG", "GIF"):
                        converted = io.BytesIO()
                        im.convert("RGBA").save(converted, "PNG")
                        blob, kind = converted.getvalue(), "PNG"
                shown = int(extent.get("cx")) / 12700 if extent is not None else w * 0.75
                max_h = self.height - self.margins[1] - self.margins[3] - 40
                shown = min(shown, self.content_width, max_h * w / h)
                out.append(f'<img src="data:image/{kind.lower()};base64,{base64.b64encode(blob).decode()}" '
                           f'width="{shown:.0f}" height="{shown * h / w:.0f}"/>')
            except Exception:
                out.append("[picture that couldn't be converted]")
        return "".join(out)

    def paragraph(self, p, part, table_style=None):
        qn = self.qn
        ppr = p.find(qn("w:pPr"))
        style_id = self._val(self._prop([ppr], "w:pStyle"))
        chain = list(self._chain(style_id))
        p_sources = [ppr] + [s.find(qn("w:pPr")) for s in chain] + [self.default_p]
        r_sources = [s.find(qn("w:rPr")) for s in chain] + [self.default_r]

        label, level_ppr = "", None
        num = self._prop(p_sources, "w:numPr")
        if num is not None:
            num_id = self._val(num.find(qn("w:numId")))
            level = int(self._val(num.find(qn("w:ilvl"))) or 0)
            if num_id in self.numbers and level in self.numbers[num_id][1]:
                label = self._label(num_id, level)
                level_ppr = self.numbers[num_id][1][level]["pPr"]

        inline, boxes = [], []

        def walk(el):
            for c in self.children(el):
                if c.tag == qn("w:r"):
                    html, found = self.run(c, part, r_sources)
                    inline.append(html)
                    boxes.extend(found)
                elif c.tag == qn("w:hyperlink"):
                    walk(c)

        walk(p)
        html = "".join(inline)

        css = []
        align = self._val(self._prop(p_sources, "w:jc"))
        align = {"center": "center", "right": "right", "end": "right", "both": "justify"}.get(align)
        if align:
            css.append(f"text-align:{align}")
        ind = self._prop([ppr, level_ppr] + p_sources[1:], "w:ind")
        if ind is not None:
            left = self._val(ind, "w:left") or self._val(ind, "w:start")
            if left and int(left) > 0:
                css.append(f"margin-left:{int(left) / 20:g}pt")
            first = self._val(ind, "w:firstLine")
            if first and not label:
                css.append(f"text-indent:{int(first) / 20:g}pt")
        size = self._prop(r_sources, "w:sz")
        if size is not None:
            css.append(f"font-size:{int(self._val(size)) / 2:g}pt")
        spacing = self._prop(p_sources, "w:spacing")
        after = self._val(spacing, "w:after")
        if after is not None:
            css.append(f"margin-bottom:{min(int(after), 720) / 20:g}pt")
        if self._on(self._prop(p_sources, "w:pageBreakBefore")):
            css.append("page-break-before:always")

        tag = "p"
        name = ""
        if chain and chain[0].find(qn("w:name")) is not None:
            name = self._val(chain[0].find(qn("w:name"))).lower()
        heading = re.match(r"heading (\d)", name)
        if heading:
            tag = f"h{min(int(heading.group(1)), 6)}"
        elif name == "title":
            tag = "h1"
        if label:
            html = f"{escape(label)}&#160;&#160;{html}"

        style = ";".join(css)
        out = []
        # a page break inside a paragraph splits it in two
        for i, piece in enumerate(html.split("\f")):
            piece_style = style + (";page-break-before:always" if i else "")
            if i and not re.sub(r"<[^>]*>|\s", "", piece) and "<img" not in piece:
                piece = "&#160;"
            out.append(f'<{tag} style="{piece_style}">{piece or "&#160;"}</{tag}>')
        for box in boxes:
            out.append(self.blocks(box, part))
        sect = ppr.find(qn("w:sectPr")) if ppr is not None else None
        if sect is not None and self._val(sect.find(qn("w:type"))) != "continuous":
            out.append('<div style="page-break-before:always"></div>')
        return "".join(out)

    def table(self, tbl, part):
        qn = self.qn
        grid = tbl.find(qn("w:tblGrid"))
        widths = [int(self._val(g, "w:w") or 0) / 20 for g in grid.findall(qn("w:gridCol"))] if grid is not None else []
        rows, open_merge = [], {}
        for tr in (c for c in self.children(tbl) if c.tag == qn("w:tr")):
            before = tr.find(f"{qn('w:trPr')}/{qn('w:gridBefore')}")
            col = int(self._val(before) or 0)
            cells = [(0, col, 1, "border:0", "")] if col else []
            for tc in (c for c in self.children(tr) if c.tag == qn("w:tc")):
                tcpr = tc.find(qn("w:tcPr"))
                span = int(self._val(self._prop([tcpr], "w:gridSpan")) or 1)
                merge = self._prop([tcpr], "w:vMerge")
                if merge is not None and self._val(merge) != "restart" and col in open_merge:
                    open_merge[col][2] += 1
                else:
                    fill = self._val(self._prop([tcpr], "w:shd"), "w:fill")
                    style = f"background-color:#{fill}" if fill and re.fullmatch(r"[0-9A-Fa-f]{6}", fill) else ""
                    cell = [col, span, 1, style, self.blocks(tc, part)]
                    cells.append(cell)
                    open_merge[col] = cell
                col += span
            rows.append(cells)
        columns = max([len(widths)] + [c[0] + c[1] for r in rows for c in r] + [1])
        if len(widths) != columns or not all(widths):
            widths = [self.content_width / columns] * columns
        scale = min(1, self.content_width / sum(widths))
        return _table_html(rows, [w * scale for w in widths])

    def blocks(self, el, part):
        out = []
        for c in self.children(el):
            if c.tag == self.qn("w:p"):
                out.append(self.paragraph(c, part))
            elif c.tag == self.qn("w:tbl"):
                out.append(self.table(c, part))
        return "".join(out)

    def footnotes(self):
        qn = self.qn
        from docx.oxml import parse_xml

        out = []
        for rel in self.doc.part.rels.values():
            if rel.reltype.endswith("/footnotes"):
                for note in parse_xml(rel.target_part.blob).findall(qn("w:footnote")):
                    if note.get(qn("w:type")) is None:
                        out.append(f"<p><sup>{escape(note.get(qn('w:id')))}</sup></p>{self.blocks(note, rel.target_part)}")
        return "<h4>Notes</h4>" + "".join(out) if out else ""

    def header_footer(self, fitz, pdf):
        """Draws the first section's header and footer on every page, with page numbers filled in."""
        qn = self.qn
        section = self.doc.sections[0]
        different_first = section.different_first_page_header_footer
        left, top, right, bottom = self.margins
        total = pdf.page_count
        for number, page in enumerate(pdf, 1):
            first = different_first and number == 1
            for hf, rect, fallback in (
                (section.first_page_header if first else section.header,
                 fitz.Rect(left, 6, self.width - right, max(top - 2, 30)), "header"),
                (section.first_page_footer if first else section.footer,
                 fitz.Rect(left, self.height - max(bottom - 2, 30), self.width - right, self.height - 6), "footer"),
            ):
                if hf.is_linked_to_previous:  # in the first section: there is none
                    continue
                element = self._with_page_numbers(hf._element, number, total)
                html = self.blocks(element, hf.part)
                if re.sub(r"<div class=\"w\">.*?</div>|<(?!img)[^>]*>|&#160;|\s", "", html):
                    page.insert_htmlbox(rect, f"<body>{html}</body>", css=CSS)

    def _with_page_numbers(self, element, number, total):
        """A copy of a header or footer with its PAGE and NUMPAGES fields replaced."""
        from copy import deepcopy

        qn = self.qn
        element = deepcopy(element)
        value = lambda code: {"PAGE": str(number), "NUMPAGES": str(total)}.get((code.split() or [""])[0].upper())
        for simple in element.iter(qn("w:fldSimple")):
            text = value(simple.get(qn("w:instr")) or "")
            if text:
                for i, t in enumerate(simple.iter(qn("w:t"))):
                    t.text = text if i == 0 else ""
        code, state, wanted = "", None, None
        for el in element.iter(qn("w:fldChar"), qn("w:instrText"), qn("w:t")):
            if el.tag == qn("w:fldChar"):
                kind = el.get(qn("w:fldCharType"))
                if kind == "begin":
                    code, state, wanted = "", "code", None
                elif kind == "separate":
                    state, wanted = "result", value(code)
                else:
                    state = None
            elif el.tag == qn("w:instrText") and state == "code":
                code += el.text or ""
            elif el.tag == qn("w:t") and state == "result" and wanted is not None:
                el.text, wanted = wanted, ""
        return element


def docx_to_pdf(fitz, data: bytes) -> bytes:
    d = _Docx(data)
    html = d.blocks(d.doc.element.body, d.doc.part) + d.footnotes()
    raw = _story_pdf(fitz, html, d.width, d.height, d.margins, MAX_PAGES)
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        d.header_footer(fitz, pdf)
        return pdf.tobytes(garbage=4, deflate=True)


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

def _show(value, fmt: str) -> str:
    """A cell's value as Excel would roughly show it under its number format."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second) == (0, 0, 0):
            return value.strftime("%d-%m-%Y")
        return value.strftime("%d-%m-%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, (int, float)):
        fmt = (fmt or "General").split(";")[0]
        decimals = re.search(r"\.(0+)", fmt)
        places = len(decimals.group(1)) if decimals else 0
        if "%" in fmt:
            return f"{value * 100:.{places}f}%"
        if "0" in fmt or "#" in fmt:
            symbol = next((s for s in ("₹", "$", "€", "£") if s in fmt), "")
            grouped = "," if "#,#" in fmt else ""
            return f"{symbol}{value:{grouped}.{places}f}"
        if isinstance(value, float):
            return str(int(value)) if value.is_integer() else f"{value:.10g}"
        return str(value)
    return str(value)


def _cell(text, bold=False, italic=False, align=None, fill=None):
    html = escape(text).replace("\n", "<br/>")
    if bold:
        html = f"<b>{html}</b>"
    if italic:
        html = f"<i>{html}</i>"
    css = []
    if align in ("center", "right"):
        css.append(f"text-align:{align}")
    if fill:
        css.append(f"background-color:#{fill}")
    return ";".join(css), html


def _xlsx_sheets(data: bytes):
    """(name, cells {(row, col): (style, html)}, column widths {col: pt}, hidden rows, hidden cols, merges)."""
    import openpyxl
    from openpyxl.utils import column_index_from_string

    values = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    formulas = None
    total = 0
    for ws in values.worksheets:
        if ws.sheet_state != "visible":
            continue
        cells = {}
        for row in ws.iter_rows():
            for c in row:
                value = c.value
                if value is None and c.data_type == "n":
                    # a formula whose result was never saved (a file not last saved by Excel): show the formula
                    if formulas is None:
                        formulas = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
                    raw = formulas[ws.title][c.coordinate].value
                    value = raw if isinstance(raw, str) and raw.startswith("=") else None
                if value is None:
                    continue
                total += 1
                if total > MAX_CELLS:
                    raise ConversionError(f"This workbook has more than {MAX_CELLS:,} filled cells. "
                                          "Upload a smaller part of it.")
                align = c.alignment.horizontal
                if align in (None, "general") and isinstance(value, (int, float, datetime, date)):
                    align = "right"
                rgb = c.fill.fgColor.rgb if c.fill.fill_type == "solid" else None
                fill = rgb[-6:] if isinstance(rgb, str) and rgb[-6:] != "000000" else None
                cells[c.row, c.column] = _cell(_show(value, c.number_format), c.font.b, c.font.i, align, fill)
        widths = {}
        for letter, dim in ws.column_dimensions.items():
            start = dim.min or column_index_from_string(letter)
            for col in range(start, min(dim.max or start, ws.max_column) + 1):
                widths[col] = (dim.width or 8.43) * 5.6
        hidden_cols = set()
        for dim in ws.column_dimensions.values():
            if dim.hidden and dim.min:
                hidden_cols.update(range(dim.min, min(dim.max, ws.max_column) + 1))
        hidden_rows = {n for n, dim in ws.row_dimensions.items() if dim.hidden}
        merges = [(m.min_row, m.min_col, m.max_row, m.max_col) for m in ws.merged_cells.ranges]
        yield ws.title, cells, widths, hidden_rows, hidden_cols, merges


def _xls_sheets(data: bytes):
    """As _xlsx_sheets, for the older .xls format."""
    import xlrd

    book = xlrd.open_workbook(file_contents=data, formatting_info=True, logfile=sys.stderr)
    total = 0
    for sheet in book.sheets():
        if sheet.visibility:
            continue
        cells = {}
        for r in range(sheet.nrows):
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                    continue
                total += 1
                if total > MAX_CELLS:
                    raise ConversionError(f"This workbook has more than {MAX_CELLS:,} filled cells. "
                                          "Upload a smaller part of it.")
                xf = book.xf_list[cell.xf_index]
                fmt = book.format_map[xf.format_key].format_str
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    value = xlrd.xldate_as_datetime(value, book.datemode)
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    value = bool(value)
                elif cell.ctype == xlrd.XL_CELL_ERROR:
                    value = xlrd.error_text_from_code.get(value, "#ERROR")
                font = book.font_list[xf.font_index]
                align = {2: "center", 3: "right"}.get(xf.alignment.hor_align)
                if not align and cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
                    align = "right"
                cells[r + 1, c + 1] = _cell(_show(value, fmt), font.bold, font.italic, align)
        widths = {c + 1: info.width / 256 * 5.6 for c, info in sheet.colinfo_map.items()}
        hidden_cols = {c + 1 for c, info in sheet.colinfo_map.items() if info.hidden}
        hidden_rows = {r + 1 for r, info in sheet.rowinfo_map.items() if info.hidden}
        merges = [(r0 + 1, c0 + 1, r1, c1) for r0, r1, c0, c1 in sheet.merged_cells]
        yield sheet.name, cells, widths, hidden_rows, hidden_cols, merges


def excel_to_pdf(fitz, data: bytes, ext: str) -> bytes:
    """Each visible sheet starts a new landscape page. A sheet wider than the page is shrunk to fit, down to 60%;
    one wider still is cut into groups of columns, each repeating the first column."""
    width, height, margin = 842, 595, 28
    room = width - 2 * margin - 24
    min_scale = 0.6
    out = fitz.open()
    for name, cells, widths, hidden_rows, hidden_cols, merges in (_xls_sheets if ext == ".xls" else _xlsx_sheets)(data):
        filled = [k for k, v in cells.items() if v[1] and k[0] not in hidden_rows and k[1] not in hidden_cols]
        if not filled:
            continue
        rows = sorted({r for r, _ in filled} | {r for r in range(1, max(r for r, _ in filled) + 1) if r not in hidden_rows})
        cols = [c for c in range(1, max(c for _, c in filled) + 1) if c not in hidden_cols]
        col_width = {c: min(max(widths.get(c, 8.43 * 5.6), 24), room) for c in cols}

        groups = [cols]
        if sum(col_width.values()) > room / min_scale:
            groups, current = [], []
            for c in cols:
                if current and sum(col_width[x] for x in current) + col_width[c] > room / min_scale:
                    groups.append(current)
                    current = [cols[0]] if col_width[cols[0]] + col_width[c] <= room / min_scale else []
                current.append(c)
            groups.append(current)

        for group in groups:
            at = {c: i for i, c in enumerate(group)}
            covered, spans = set(), {}
            for r0, c0, r1, c1 in merges:
                inside_cols = [c for c in group if c0 <= c <= c1]
                inside_rows = [r for r in rows if r0 <= r <= r1]
                if not inside_cols or not inside_rows:
                    continue
                origin = (inside_rows[0], inside_cols[0])
                spans[origin] = (len(inside_cols), len(inside_rows), (r0, c0))
                covered.update((r, c) for r in inside_rows for c in inside_cols if (r, c) != origin)
            table = []
            for r in rows:
                line = []
                for c in group:
                    if (r, c) in covered:
                        continue
                    span, down, source = spans.get((r, c), (1, 1, (r, c)))
                    style, html = cells.get(source, ("", ""))
                    line.append((at[c], span, down, style, html))
                table.append(line)
            total = sum(col_width[c] for c in group)
            scale = min(1.0, max(room / total, min_scale))
            html = f"<h3>{escape(name)}</h3>" + _table_html(table, [col_width[c] for c in group])
            # laid out on a larger page, then shrunk on to the real one (the text stays text)
            raw = _story_pdf(fitz, html, width / scale, height / scale, (margin / scale,) * 4, MAX_PAGES - out.page_count)
            with fitz.open(stream=raw, filetype="pdf") as laid:
                for i in range(laid.page_count):
                    page = out.new_page(width=width, height=height)
                    page.show_pdf_page(page.rect, laid, i)
    if not out.page_count:
        raise ConversionError("This workbook has nothing to show.")
    return out.tobytes(garbage=4, deflate=True)


# ---------------------------------------------------------------------------
# The child process
# ---------------------------------------------------------------------------

def to_pdf(data: bytes, ext: str) -> bytes:
    """The conversion itself (convert() runs this in a process of its own)."""
    import pymupdf as fitz

    old_format = ext == ".xls"
    if not old_format:
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise ConversionError("This file can't be read. If it has a password, remove it and upload again.")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
                raise ConversionError("This file is too large to convert. Save it as a PDF and upload that.")
    try:
        if ext == ".docx":
            return docx_to_pdf(fitz, data)
        return excel_to_pdf(fitz, data, ext)
    except (ConversionError, MemoryError):
        raise
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise ConversionError("This file couldn't be read. If it has a password, remove it; "
                              "otherwise save it as a PDF and upload that.") from exc


def main() -> int:
    ext = sys.argv[1]
    try:  # Linux: cap the memory, and have the kernel end this process first if the server runs short
        import resource

        resource.setrlimit(resource.RLIMIT_DATA, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except (ImportError, OSError, ValueError):
        pass
    # Libraries print warnings to stdout, which must hold the PDF alone.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    try:
        out.write(to_pdf(sys.stdin.buffer.read(), ext))
        out.flush()
    except ConversionError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 2
    except MemoryError:
        print("\nThis file is too large to convert. Save it as a PDF and upload that.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

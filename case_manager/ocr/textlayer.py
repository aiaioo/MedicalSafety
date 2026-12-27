"""Writes OCR'd words into a PDF as invisible text over the page pictures. Independent of the OCR engine.

The document is worked on with pikepdf, which reads it from its file only as needed; only the invisible text
(and no page picture) is built in memory.
"""

from __future__ import annotations

import io

import fitz  # PyMuPDF
import pikepdf

from .base import Word

# The first of these with every character of a word is used. Neither covers Indian scripts.
_FONT_NAMES = ("helv", "cjk")


def page_size(page: pikepdf.Page) -> tuple[float, float]:
    """(width, height) in points of the page as displayed: its crop box, turned by its rotation."""
    x0, y0, x1, y1 = (float(v) for v in page.cropbox)
    w, h = abs(x1 - x0), abs(y1 - y0)
    return (h, w) if page_rotation(page) % 180 else (w, h)


def page_rotation(page: pikepdf.Page) -> int:
    node = page.obj
    while node is not None:  # /Rotate may be inherited from the page tree
        if "/Rotate" in node:
            return int(node["/Rotate"]) % 360
        node = node.get("/Parent")
    return 0


class TextLayer:
    """Collect each page's words with add(), then stamp them all onto the document with apply()."""

    def __init__(self):
        self._fonts = [fitz.Font(name) for name in _FONT_NAMES]
        self._overlay = fitz.open()
        self._pages: list[int] = []  # the document page each overlay page is for

    def add(self, number: int, size: tuple[float, float], words: list[Word]) -> None:
        """`size` is page_size() of the document's 0-based page `number`."""
        if not words:
            return
        w, h = size
        sheet = self._overlay.new_page(width=w, height=h)
        self._pages.append(number)
        upward = _sideways_runs_upward(words, w, h)
        for word in words:
            _write(sheet, word, w, h, self._fonts, upward)

    @property
    def pages(self) -> list[int]:
        return list(self._pages)

    def apply(self, pdf: pikepdf.Pdf) -> pikepdf.Pdf:
        """Adds the text to `pdf`. Returns the overlay document, to be kept open until `pdf` is saved."""
        data = self._overlay.tobytes(garbage=4, deflate=True)  # fonts shared between pages
        self._overlay.close()
        overlay = pikepdf.open(io.BytesIO(data))
        for source, number in zip(overlay.pages, self._pages):
            page = pdf.pages[number]
            form = pdf.copy_foreign(source.as_form_xobject())
            name = page.add_resource(form, pikepdf.Name.XObject, prefix="Ocr")
            x0, y0, x1, y1 = (float(v) for v in page.cropbox)
            # Where the overlay (drawn as the page is displayed) goes in the page's own, unrotated, coordinates.
            matrix = {0: (1, 0, 0, 1, x0, y0), 90: (0, 1, -1, 0, x1, y0),
                      180: (-1, 0, 0, -1, x1, y1), 270: (0, -1, 1, 0, x0, y1)}[page_rotation(page)]
            draw = "Q\nq %s cm %s Do Q\n" % (" ".join(f"{v:.4f}" for v in matrix), str(name))
            page.contents_add(b"q\n", prepend=True)  # so the page's own drawing can't leave a transform behind
            page.contents_add(draw.encode())
        return overlay


def _is_sideways(word: Word, w: float, h: float) -> bool:
    """Whether the word is written up or down the page. Engines give upright boxes without a direction, so this
    goes by the shape: much taller than wide, for more than a couple of letters."""
    return len(word.text) >= 3 and (word.y1 - word.y0) * h > 1.8 * (word.x1 - word.x0) * w


def _sideways_runs_upward(words: list[Word], w: float, h: float) -> bool:
    """Which way the page's sideways writing runs, from the order of words that follow each other in a column."""
    score = 0
    for a, b in zip(words, words[1:]):
        if _is_sideways(a, w, h) and _is_sideways(b, w, h) and a.x0 < b.x1 and b.x0 < a.x1:
            score += 1 if b.y0 < a.y0 else -1
    return score > 0


def _write(sheet, word: Word, w: float, h: float, fonts, upward: bool) -> None:
    x0, y0, x1, y1 = word.x0 * w, word.y0 * h, word.x1 * w, word.y1 * h
    sideways = _is_sideways(word, w, h)
    length, height = (y1 - y0, x1 - x0) if sideways else (x1 - x0, y1 - y0)
    size = max(height * 0.8, 1)
    font = next((f for f in fonts if all(f.has_glyph(ord(c)) for c in word.text)), fonts[-1])
    natural = font.text_length(word.text, size)
    if natural <= 0:
        return
    matrix = fitz.Matrix(length / natural, 1)  # to the length of the word on the page
    if not sideways:
        start = fitz.Point(x0, y1 - height * 0.2)
    else:
        start = fitz.Point(x1 - height * 0.2, y1) if upward else fitz.Point(x0 + height * 0.2, y0)
        matrix = matrix * fitz.Matrix(90 if upward else -90)
    writer = fitz.TextWriter(sheet.rect)
    writer.append(start, word.text, font=font, fontsize=size)
    writer.write_text(sheet, render_mode=3, morph=(start, matrix))

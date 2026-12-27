"""The interface every OCR engine implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Iterator, NamedTuple


class OcrError(Exception):
    """OCR could not be done; the message is fit to show to the user."""


class Word(NamedTuple):
    """A word and its box, as fractions (0-1) of the page as displayed, from its top left corner."""
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


class Block(NamedTuple):
    """A paragraph, table, heading etc. as the engine saw it: its text, and its box as for Word."""
    text: str
    kind: str
    x0: float
    y0: float
    x1: float
    y1: float


class PageText(NamedTuple):
    words: list[Word]
    blocks: list[Block]  # in reading order; empty if the engine doesn't give any


class OcrEngine(ABC):
    name: str    # the value of OCR_ENGINE that selects it
    label: str   # who the document is sent to, as shown to the user
    notice: str  # what the user is told, and must accept, before a document is sent

    @abstractmethod
    def available(self) -> bool:
        """Whether it is configured (e.g. has its API key)."""

    @abstractmethod
    def recognise(self, pdf, pages: list[int],
                  keep: Callable[[str, bytes], None]) -> Iterator[tuple[int, PageText | None]]:
        """Reads the 0-based `pages` of the PDF in `pdf`, a seekable binary file, yielding (page, its PageText)
        for each, or (page, None) if that page could not be read. May take many minutes. Must not hold the whole
        file in memory or write it to disk. Everything else the service returns is handed to `keep(file name,
        contents)`, to be stored. Raises OcrError. Anything uploaded is removed when the generator
        is finished with or closed."""

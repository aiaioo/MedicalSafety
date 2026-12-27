"""OCR for scanned PDFs: an engine reads the words and where they are, and textlayer.py writes them into the PDF
as invisible text, which makes it searchable. Everything is done in memory.

To use another OCR service, subclass OcrEngine in a new module, add it to ENGINES, and set OCR_ENGINE to its name.
"""

from __future__ import annotations

import os

from .base import Block, OcrEngine, OcrError, PageText, Word
from .datalab import DatalabEngine
from .textlayer import TextLayer, page_rotation, page_size

ENGINES = {DatalabEngine.name: DatalabEngine}


def get_engine(name: str | None = None) -> OcrEngine:
    name = name or os.environ.get("OCR_ENGINE") or DatalabEngine.name
    if name not in ENGINES:
        raise OcrError(f"Unknown OCR engine {name!r}")
    return ENGINES[name]()


__all__ = ["Block", "OcrEngine", "OcrError", "PageText", "Word", "ENGINES", "get_engine", "TextLayer", "page_rotation", "page_size"]

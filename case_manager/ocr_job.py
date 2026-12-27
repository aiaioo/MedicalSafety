"""Makes an uploaded scan searchable in the background. The OCR engine (see ocr/) is sent the PDF, with anything
blacked out removed; the words it reads are written into the PDF as invisible text, the result is checked, and it
takes the place of the original, which is kept.

The document is never held whole in memory: it is read from its encrypted file as needed, and the blacked-out
copy and the new file are written encrypted, a chunk at a time, to a temporary folder beside it.

One job at a time. Jobs are not kept across a restart: the document is then simply unchanged.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import threading
import time

import pikepdf

import memtrim
import ocr
import storage
from pdf_stream import stream_pikepdf

log = logging.getLogger(__name__)

_BASE, _UPLOAD, _NEW = "base", "upload", "new"  # the working files (see storage.ocr_temp_write)

_lock = threading.Lock()
# doc_id -> {"state": "running" | "done" | "failed", "message": str, "read": pages read so far, "total": pages to
# read, "started": when}
_jobs: dict[str, dict] = {}


class Busy(Exception):
    pass


def status(doc_id: str) -> dict | None:
    """The job's state, message and progress, with the seconds it has been going."""
    with _lock:
        if doc_id not in _jobs:
            return None
        job = dict(_jobs[doc_id])
    job["seconds"] = int(time.monotonic() - job.pop("started"))
    return job


def is_running(doc_id: str) -> bool:
    return (status(doc_id) or {}).get("state") == "running"


def _say(doc_id: str, message: str, state: str = "running", **progress) -> None:
    with _lock:
        _jobs[doc_id].update(state=state, message=message, **progress)


def start(doc_id: str, engine, pages: list[int], blackout, memory_lock, pdfium_lock, on_replaced,
          redo: bool = False) -> None:
    """`pages` are the 0-based pages to read. `blackout(doc_id, pdf)` removes what is blacked out from the open
    pikepdf document and says whether there was anything. `memory_lock` is held while files are rebuilt;
    `pdfium_lock` while PDFium is used (it is not thread-safe); `on_replaced(doc_id)` drops what was cached from
    the old file. With `redo`, the text is added to the pre-OCR original again rather than to the document."""
    with _lock:
        if any(job["state"] == "running" for job in _jobs.values()):
            raise Busy("Another document is being OCR'd. Try again when it is done.")
        _jobs[doc_id] = {"state": "running", "message": "Preparing the document…", "read": 0, "total": len(pages),
                         "started": time.monotonic()}
    threading.Thread(target=_run, args=(doc_id, engine, pages, blackout, memory_lock, pdfium_lock, on_replaced, redo),
                     name=f"ocr-{doc_id}", daemon=True).start()


def _run(doc_id, engine, pages, blackout, memory_lock, pdfium_lock, on_replaced, redo):
    kept, replaced = [], False  # the names of the engine's files stored so far

    def keep(name, data):
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[-120:]
        storage.ocr_output_write(doc_id, name, data)
        kept.append(name)

    try:
        rev = storage.get_document_rev(doc_id)
        with memory_lock:
            if redo:
                _write_base(doc_id)
            source = functools.partial(storage.ocr_temp_open, doc_id, _BASE) if redo else \
                functools.partial(storage.open_document_pdf, doc_id)
            blacked = _write_blacked_copy(doc_id, source, blackout)
        layer, sizes, unread, blocks = _read(doc_id, source, engine, pages, blacked, keep)
        if not layer.pages:
            raise ocr.OcrError("OCR found no text to add")
        _say(doc_id, "Adding the text to the document…")
        with memory_lock:
            _write_searchable(doc_id, source, layer)
            _check(doc_id, sizes, layer.pages, pdfium_lock)
            storage.replace_document_pdf(doc_id, _NEW, rev, json.dumps({'pages': blocks, 'files': kept}).encode())
            replaced = True
        on_replaced(doc_id)
        message = "The document is now searchable."
        if unread:
            message += f" These pages could not be read: {', '.join(str(i + 1) for i in unread)}."
        _say(doc_id, message, "done")
    except (ocr.OcrError, storage.StorageError, storage.DocumentLocked) as exc:
        log.warning("OCR of %s failed: %s", doc_id, exc)
        _say(doc_id, str(exc), "failed")
    except Exception:
        log.exception("OCR of %s failed", doc_id)
        _say(doc_id, "OCR failed. The document is unchanged.", "failed")
    finally:
        try:
            if not replaced:
                storage.ocr_output_delete(doc_id, kept)
            storage.ocr_temp_delete(doc_id, _BASE, _UPLOAD, _NEW)
        except storage.StorageError:  # the document is gone
            log.warning("Could not remove the OCR working files of %s", doc_id, exc_info=True)
        memtrim.release_memory()


def _write_base(doc_id) -> None:
    """The pre-OCR original with its pages turned as the document's are now (they may have been rotated since)."""
    with storage.open_document_pdf(doc_id) as now_f, pikepdf.open(now_f) as now, \
            storage.open_pre_ocr_original(doc_id) as f, pikepdf.open(f) as pdf:
        if len(pdf.pages) != len(now.pages):
            raise ocr.OcrError("The pre-OCR original doesn't have the same pages; the document is unchanged")
        for page, current in zip(pdf.pages, now.pages):
            page.obj["/Rotate"] = ocr.page_rotation(current)
        storage.ocr_temp_write(doc_id, _BASE, stream_pikepdf(pdf))


def _write_blacked_copy(doc_id, source, blackout) -> bool:
    """Writes the copy to upload, if anything is blacked out; otherwise the document itself will do."""
    with source() as f, pikepdf.open(f) as pdf:
        if not blackout(doc_id, pdf):
            return False
        storage.ocr_temp_write(doc_id, _UPLOAD, stream_pikepdf(pdf))
    return True


def _read(doc_id, source, engine, pages, blacked, keep):
    """Has the engine read `pages`. Returns (the text layer, {page: its size}, the pages it could not read, the
    blocks to keep: {page number as a string: {"rotation": the page's, "blocks": [...]}})."""
    layer, sizes, unread = ocr.TextLayer(), {}, []
    with source() as f, pikepdf.open(f) as pdf:
        sizes = {i: ocr.page_size(pdf.pages[i]) for i in pages}
        rotations = {i: ocr.page_rotation(pdf.pages[i]) for i in pages}
    blocks = {}
    upload = storage.ocr_temp_open(doc_id, _UPLOAD) if blacked else source()
    with upload:
        _say(doc_id, f"Waiting for {engine.label} to read {len(pages)} page{'s' if len(pages) > 1 else ''}…")
        for done, (page, text) in enumerate(engine.recognise(upload, pages, keep), start=1):
            if text is None:
                unread.append(page)
            else:
                layer.add(page, sizes[page], text.words)
                if text.blocks:
                    blocks[str(page)] = {"rotation": rotations[page], "blocks": [b._asdict() for b in text.blocks]}
            _say(doc_id, f"Read {done} of {len(pages)} pages…", read=done)
    return layer, sizes, unread, blocks


def _write_searchable(doc_id, source, layer) -> None:
    with source() as f, pikepdf.open(f) as pdf:
        overlay = layer.apply(pdf)
        try:
            storage.ocr_temp_write(doc_id, _NEW, stream_pikepdf(pdf))
        finally:
            overlay.close()


def _check(doc_id, sizes, with_text, pdfium_lock) -> None:
    """The new file must open, have the same pages at the same sizes, and have text where words were written."""
    import pypdfium2 as pdfium
    with storage.open_document_pdf(doc_id) as old_f, pikepdf.open(old_f) as old:
        count = len(old.pages)
    with storage.ocr_temp_open(doc_id, _NEW) as f:
        with pikepdf.open(f) as new:
            if len(new.pages) != count:
                raise ocr.OcrError("The new file has a different number of pages; the document is unchanged")
            for i, (w, h) in sizes.items():
                nw, nh = ocr.page_size(new.pages[i])
                if abs(nw - w) > 0.5 or abs(nh - h) > 0.5:
                    raise ocr.OcrError("A page of the new file has changed size; the document is unchanged")
        f.seek(0)
        with pdfium_lock:
            doc = pdfium.PdfDocument(f)
            try:
                for i in with_text:
                    page = doc[i]
                    textpage = page.get_textpage()
                    found = textpage.count_chars()
                    textpage.close()
                    page.close()
                    if not found:
                        raise ocr.OcrError("The text did not arrive in the new file; the document is unchanged")
            finally:
                doc.close()

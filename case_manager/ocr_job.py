"""Makes an uploaded scan searchable in the background. The OCR engine (see ocr/) is sent the PDF, with anything
blacked out removed; the words it reads are written into the PDF as invisible text, the result is checked, and it
takes the place of the original, which is kept.

The document is never held whole in memory: it is read from its encrypted file as needed, and the blacked-out
copy and the new file are written encrypted, a chunk at a time, to a temporary folder beside it.

One job at a time. Jobs are not kept across a restart: the document is then simply unchanged.
"""

from __future__ import annotations

import logging
import threading
import time

import pikepdf

import memtrim
import ocr
import storage
from pdf_stream import stream_pikepdf

log = logging.getLogger(__name__)

_UPLOAD, _NEW = "upload", "new"  # the working files (see storage.ocr_temp_write)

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


def start(doc_id: str, engine, pages: list[int], blackout, memory_lock, pdfium_lock, on_replaced) -> None:
    """`pages` are the 0-based pages to read. `blackout(doc_id, pdf)` removes what is blacked out from the open
    pikepdf document and says whether there was anything. `memory_lock` is held while files are rebuilt;
    `pdfium_lock` while PDFium is used (it is not thread-safe); `on_replaced(doc_id)` drops what was cached from
    the old file."""
    with _lock:
        if any(job["state"] == "running" for job in _jobs.values()):
            raise Busy("Another document is being OCR'd. Try again when it is done.")
        _jobs[doc_id] = {"state": "running", "message": "Preparing the document…", "read": 0, "total": len(pages),
                         "started": time.monotonic()}
    threading.Thread(target=_run, args=(doc_id, engine, pages, blackout, memory_lock, pdfium_lock, on_replaced),
                     name=f"ocr-{doc_id}", daemon=True).start()


def _run(doc_id, engine, pages, blackout, memory_lock, pdfium_lock, on_replaced):
    try:
        rev = storage.get_document_rev(doc_id)
        with memory_lock:
            blacked = _write_blacked_copy(doc_id, blackout)
        layer, sizes, unread = _read(doc_id, engine, pages, blacked)
        if not layer.pages:
            raise ocr.OcrError("OCR found no text to add")
        _say(doc_id, "Adding the text to the document…")
        with memory_lock:
            _write_searchable(doc_id, layer)
            _check(doc_id, sizes, layer.pages, pdfium_lock)
            storage.replace_document_pdf(doc_id, _NEW, rev)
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
            storage.ocr_temp_delete(doc_id, _UPLOAD, _NEW)
        except storage.StorageError:  # the document is gone
            log.warning("Could not remove the OCR working files of %s", doc_id, exc_info=True)
        memtrim.release_memory()


def _write_blacked_copy(doc_id, blackout) -> bool:
    """Writes the copy to upload, if anything is blacked out; otherwise the document itself will do."""
    with storage.open_document_pdf(doc_id) as f, pikepdf.open(f) as pdf:
        if not blackout(doc_id, pdf):
            return False
        storage.ocr_temp_write(doc_id, _UPLOAD, stream_pikepdf(pdf))
    return True


def _read(doc_id, engine, pages, blacked):
    """Has the engine read `pages`. Returns (the text layer, {page: its size}, the pages it could not read)."""
    layer, sizes, unread = ocr.TextLayer(), {}, []
    with storage.open_document_pdf(doc_id) as f, pikepdf.open(f) as pdf:
        sizes = {i: ocr.page_size(pdf.pages[i]) for i in pages}
    source = storage.ocr_temp_open(doc_id, _UPLOAD) if blacked else storage.open_document_pdf(doc_id)
    with source:
        _say(doc_id, f"Waiting for {engine.label} to read {len(pages)} page{'s' if len(pages) > 1 else ''}…")
        for done, (page, words) in enumerate(engine.recognise(source, pages), start=1):
            if words is None:
                unread.append(page)
            else:
                layer.add(page, sizes[page], words)
            _say(doc_id, f"Read {done} of {len(pages)} pages…", read=done)
    return layer, sizes, unread


def _write_searchable(doc_id, layer) -> None:
    with storage.open_document_pdf(doc_id) as f, pikepdf.open(f) as pdf:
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

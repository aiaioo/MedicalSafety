"""Hands freed memory back to the operating system after work on a big PDF.

Opening or saving a PDF with very many pages leaves the allocator holding hundreds of MB it has already been given
back by the program, and the process stays that large. glibc's malloc_trim returns most of it. It does not lower
the peak, and does nothing where the C library has no malloc_trim (macOS)."""

import ctypes
import gc
import logging

log = logging.getLogger(__name__)

try:
    _malloc_trim = ctypes.CDLL(None).malloc_trim
except (OSError, AttributeError):
    _malloc_trim = None


def release_memory() -> None:
    """Call once the document has been closed. Never raises: it must not fail the work it follows."""
    try:
        gc.collect()
        if _malloc_trim is not None:
            _malloc_trim(0)
    except Exception:
        log.warning("Could not release memory", exc_info=True)

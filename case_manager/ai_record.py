"""The full record of what the AI did for a question: its progress, what it said, a summary of its thinking, the calls
it made with what came back, and its web searches. Kept encrypted beside the job, in pieces, for people to look through
later; deleted with the job. Page text is not copied into it: the calls say which pages were read."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone

import storage

log = logging.getLogger(__name__)

PIECE_CHARS = 200_000  # a piece is rewritten with each entry, so it is kept small
MAX_PIECES = 200
ENTRY_CHARS = 100_000
# tools whose replies are the case's own pages and reports, which are not copied
_NOT_COPIED = {"read_pages", "view_page", "page_overview", "read_report", "list_materials"}

_lock = threading.Lock()
_held: dict = {}  # job id: [piece number, its entries, its size], for the few jobs last written to


def add(job_id: str, kind: str, text: str) -> None:
    """Adds an entry. Never raises: the record is not a reason to lose a run."""
    if not str(text or "").strip():
        return
    try:
        row = storage.ai_job_row(job_id)
        if row is None:
            return
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind,
                 "text": str(text)[:ENTRY_CHARS]}
        with _lock:
            held = _held.pop(job_id, None) or _last_piece(row)
            number, entries, size = held
            if size >= PIECE_CHARS:
                number, entries, size = number + 1, [], 0
            if number < MAX_PIECES:
                entries = entries + [entry]
                storage.ai_record_write(row, number, entries)
                size += len(entry["text"])
            _held[job_id] = [number, entries, size]
            while len(_held) > 3:
                _held.pop(next(iter(_held)))
    except Exception:
        log.warning("Could not add to an AI job's record", exc_info=True)


def _last_piece(row: dict) -> list:
    number, entries = 0, storage.ai_record_read(row, 0)
    while entries is not None and (after := storage.ai_record_read(row, number + 1)) is not None:
        number, entries = number + 1, after
    entries = entries or []
    return [number, entries, sum(len(e["text"]) for e in entries)]


def call(job_id: str, name: str, args: dict, blocks: list, failed: bool) -> None:
    """A call Claude made to one of the case tools, and what came back."""
    given = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    add(job_id, "call", f"{name}\n{given}")
    if failed or name not in _NOT_COPIED:
        said = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        add(job_id, "error" if failed else "reply", f"{name}\n{said}")


def entries(row: dict):
    number = 0
    while (piece := storage.ai_record_read(row, number)) is not None:
        yield from piece
        number += 1


KINDS = {"progress": "Progress", "said": "Claude said", "thinking": "Summary of Claude’s thinking", "call": "Tool used",
         "reply": "Tool replied", "error": "Tool failed", "search": "Web search", "results": "Web search results"}


def as_text(row: dict, question: str) -> str:
    """The whole record, for reading outside the app."""
    parts = [f"# Record of an AI question\n\n{question}\n"]
    parts += [f"## {e['at']} · {KINDS.get(e['kind'], e['kind'])}\n\n{e['text']}\n" for e in entries(row)]
    return "\n".join(parts)

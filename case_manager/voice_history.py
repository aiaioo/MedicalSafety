"""What was said to the voice assistant and back, kept for the AI page and so that a later call knows what was talked
about. One encrypted file for each user and cause; only that user is shown it.

A conversation records which documents and reports were read in it, and what was blacked out then: its words are not
given back to the assistant (Google) once any of that has changed or can no longer be opened.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from datetime import datetime, timezone

import storage

MAX_CONVERSATIONS = 40  # for each user and cause; the oldest goes
MAX_TURNS = 400
MAX_TEXT = 4000
RECAP_CHARS = 6000
WHO = {"you": "User", "assistant": "Assistant", "opened": "Opened on screen", "run": "Started on the AI page"}

_lock = threading.Lock()


def _key(cause_id: str, user_id: int) -> str:
    return f"storage/{storage.cause_owner_dir(cause_id, user_id)}/ai/voice/{cause_id}.{user_id}.json"


def load(cause_id: str, user_id: int) -> list:
    try:
        return json.loads(storage.get_storage_backend().read_bytes(_key(cause_id, user_id)))
    except FileNotFoundError:
        return []


def _save(cause_id: str, user_id: int, conversations: list) -> None:
    storage.get_storage_backend().write_bytes(_key(cause_id, user_id), json.dumps(conversations).encode("utf-8"))


def _turn(given) -> dict | None:
    if not isinstance(given, dict) or given.get("who") not in WHO:
        return None
    text = str(given.get("text", "")).strip()[:MAX_TEXT]
    if not text:
        return None
    turn = {"who": given["who"], "text": text, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    link = str(given.get("link", ""))
    if re.match(r"/(?!/)[\w\-./?=&%]*$", link):  # a page of this app
        turn["link"] = link[:300]
    if re.fullmatch(r"[0-9a-f]{32}", str(given.get("job_id", ""))):
        turn["job_id"] = given["job_id"]
    return turn


def new_id() -> str:
    return secrets.token_hex(12)


def add(cause_id: str, user_id: int, conversation: str, begin: bool, turns: list, documents: dict, reports: list) -> bool:
    """Adds to a conversation, starting it if `begin`. False if there is no such conversation (it was deleted).
    `documents` is {id: what is blacked out on it now}."""
    turns = [t for t in map(_turn, turns[:40]) if t]
    with _lock:
        held = load(cause_id, user_id)
        found = next((c for c in held if c["id"] == conversation), None)
        if found is None:
            if not begin:
                return False
            if not turns:
                return True
            found = {"id": conversation, "started": turns[0]["at"], "turns": [], "documents": {}, "reports": []}
            held.append(found)
        found["turns"] = (found["turns"] + turns)[-MAX_TURNS:]
        for doc_id, hidden in documents.items():
            found["documents"].setdefault(doc_id, hidden)  # as it was when first read
        found["reports"] = sorted(set(found["reports"]) | set(reports))
        _save(cause_id, user_id, held[-MAX_CONVERSATIONS:])
    return True


def delete(cause_id: str, user_id: int, conversation: str) -> None:
    with _lock:
        _save(cause_id, user_id, [c for c in load(cause_id, user_id) if c["id"] != conversation])


def recap(cause_id: str, user_id: int, blackouts) -> str:
    """The latest of what was said about the cause, to tell a new call. `blackouts`(doc_id) is what is blacked out now."""
    lines, size, now = [], 0, {}

    def unchanged(doc_id, hidden):
        if doc_id not in now:
            now[doc_id] = json.loads(json.dumps(blackouts(doc_id))) if storage.get_role(user_id, "source", doc_id) else None
        return now[doc_id] is not None and now[doc_id] == hidden

    for conversation in reversed(load(cause_id, user_id)):
        if not all(unchanged(d, h) for d, h in conversation["documents"].items()) \
                or not all(storage.get_role(user_id, "report", r) for r in conversation["reports"]):
            continue
        for turn in reversed(conversation["turns"]):
            line = f"{turn['at'][:10]} {WHO[turn['who']]}: {turn['text'][:600]}"
            if size + len(line) > RECAP_CHARS:
                return "\n".join(reversed(lines))
            lines.append(line)
            size += len(line)
    return "\n".join(reversed(lines))

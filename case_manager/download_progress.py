"""How far each download has got, for the progress bar (static/download-progress.js).

The page adds ?progress=<token it made up> to a download's URL and asks /api/download-progress/<token> while the
browser fetches it. The code making a file says what it is doing with current().step(); what is sent is counted here.
Kept in memory: there is one server process.
"""

from __future__ import annotations

import re
import threading
import time

from flask import g, has_request_context, jsonify, request

_TOKEN = re.compile(r"[0-9a-f]{16,40}")
_KEPT_SECONDS, _MOST = 3600, 200
_lock = threading.Lock()
_all: dict = {}  # (user id, token) -> Tracker


class Tracker:
    def __init__(self):
        self.stage, self.done, self.total = "Preparing the file", None, None
        self.state, self.error = "running", ""
        self.sent, self.size = 0, None
        self.touched = time.monotonic()

    def step(self, stage: str, done: int | None = None, total: int | None = None) -> None:
        self.stage, self.done, self.total, self.touched = stage, done, total, time.monotonic()

    def fail(self, message: str) -> None:
        self.state, self.error, self.touched = "failed", message, time.monotonic()

    def public(self) -> dict:
        return {k: getattr(self, k) for k in ("state", "stage", "done", "total", "sent", "size", "error")}


class _Untracked(Tracker):
    def step(self, stage, done=None, total=None):
        pass


def current() -> Tracker:
    """The tracker of the download being made, or one that ignores what it is told. Keep it for code that runs while
    the file is being sent, when there is no request to ask."""
    return (g.get("download") if has_request_context() else None) or _Untracked()


class _Counted:
    """A response body that notes how much of it has gone, and closes the one it wraps."""

    def __init__(self, body, tracker: Tracker):
        self.body, self.tracker = body, tracker

    def __iter__(self):
        for chunk in self.body:
            self.tracker.sent += len(chunk)
            self.tracker.touched = time.monotonic()
            yield chunk
        self.tracker.state = "done"

    def close(self):
        try:
            if hasattr(self.body, "close"):
                self.body.close()
        finally:
            if self.tracker.state == "running":
                self.tracker.fail("The download stopped before the whole file was sent.")


def _start():
    token, user = request.args.get("progress", ""), getattr(g, "user", None)
    if request.method != "GET" or user is None or not _TOKEN.fullmatch(token):
        return
    g.download = Tracker()
    with _lock:
        old = time.monotonic() - _KEPT_SECONDS
        for key in [k for k, t in _all.items() if t.touched < old]:
            del _all[key]
        while len(_all) >= _MOST:
            del _all[next(iter(_all))]
        _all[(user.id, token)] = g.download


def _finish(response):
    tracker = g.get("download")
    if tracker is None:
        return response
    if response.status_code != 200:
        said = response.get_json(silent=True) if response.is_json else None
        tracker.fail((said or {}).get("error") or f"The server could not make the file ({response.status_code}).")
        return response
    tracker.size = response.content_length
    response.response = _Counted(response.response, tracker)
    return response


def _progress(token):
    with _lock:
        tracker = _all.get((g.user.id, token))
    return jsonify(tracker.public() if tracker else {"state": "unknown"})


def init_app(app) -> None:
    """Call after the hook that sets g.user is registered."""
    app.before_request(_start)
    app.after_request(_finish)
    app.add_url_rule("/api/download-progress/<token>", "api_download_progress", _progress)

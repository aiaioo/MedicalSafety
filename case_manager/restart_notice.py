"""Emails the administrators when a library the web application is running with has been upgraded on disk.

The server installs updates by itself every day. The application keeps running with the old copies of the libraries it
has already loaded until it is restarted, and a restart clears the encryption key from memory: the whole site stays
locked until an administrator enters the key (see KEY_MANAGEMENT.md). So the server is told not to restart the
application by itself after an upgrade (deploy/README.md, "Library upgrades"), and this module says when a restart is due,
so that an administrator can choose the time.

A library that has been replaced on disk while a process still maps it shows as "(deleted)" in /proc/<pid>/maps; that is
the same sign the server's own `needrestart` goes by. A round looks at this process, and emails every verified administrator
once for each set of such files (again if another upgrade adds to the set). A restart empties the set.

This must run inside the web app: the administrators' addresses are encrypted, and the key is only in that process's
memory. start() runs a round once a day (INTERVAL_SECONDS) on a daemon thread, skipping it while the key has not been entered,
and does nothing without POSTMARK_TOKEN (development), without /proc, or if RESTART_NOTICES=0.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import hearing_alerts
import key_manager
import mailer
import storage

log = logging.getLogger(__name__)

INTERVAL_SECONDS = int(os.environ.get("RESTART_NOTICE_INTERVAL_SECONDS", 24 * 60 * 60))
# only the system's own files count: the application's code and virtual environment under /opt are replaced by every deploy,
# which restarts it anyway
SYSTEM_PREFIXES = ("/usr/", "/lib/", "/lib64/", "/bin/", "/sbin/")
IST = timezone(timedelta(hours=5, minutes=30))
SHOWN = 30  # file names listed in the email; the rest are counted
DELETED = " (deleted)"


def stale_files(maps_text: str, prefixes: tuple[str, ...] = SYSTEM_PREFIXES) -> set[str]:
    """The files under `prefixes` that a process has mapped and that have since been replaced or removed, from the text of its
    /proc/<pid>/maps. (Anonymous and shared-memory mappings, /dev/zero and the like are not under these prefixes.)"""
    found = set()
    for line in maps_text.splitlines():
        if not line.endswith(DELETED):
            continue
        fields = line.split(None, 5)  # address, permissions, offset, device, inode, path (which may hold spaces)
        if len(fields) == 6 and fields[5].startswith(prefixes):
            found.add(fields[5][:-len(DELETED)])
    return found


def this_process_stale_files() -> set[str]:
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="replace") as f:
            return stale_files(f.read())
    except OSError:
        return set()


def _message(names: list[str], now: datetime) -> tuple[str, str]:
    """(subject, text) of the email for these file names."""
    _, site, _ = mailer.site_for_host(hearing_alerts.SITE_HOST)
    listed = "\n".join(f"  - {n}" for n in names[:SHOWN])
    if len(names) > SHOWN:
        listed += f"\n  ... and {len(names) - SHOWN} more"
    noticed = f"{now.astimezone(IST):%d %B %Y, %H:%M} IST ({now.astimezone(timezone.utc):%H:%M} UTC)"
    subject = f"{site}: server updates are waiting for a restart of the application"
    text = (
        f"The server has installed updates to files that the {site} application is still running with the old copies of "
        f"(noticed {noticed}):\n\n{listed}\n\n"
        "Nothing is wrong and the site is working. The application has NOT been restarted, because a restart clears the "
        "encryption key from memory and the whole site then stays locked until an administrator enters the key.\n\n"
        "Pick a quiet time, then restart it -- deploy/deploy.sh does it, or on the server: sudo systemctl restart case-manager "
        f"-- and enter the key afterwards at {mailer.base_url(hearing_alerts.SITE_HOST)}/encryption-key.\n\n"
        "You get one email for each set of updates.\n"
    )
    return subject, text


def run_once(state: dict, scan=this_process_stale_files, recipients=storage.admin_emails, send=mailer.send_email_now,
             now=None) -> int:
    """One round. `state` ({"told": the set of files already emailed about}) is kept between rounds. Returns the number of
    emails sent. A set is only counted as told if someone got it, so that a round with Postmark down, or with no verified
    administrator yet, tries again."""
    files = scan()
    if not files or files <= state.setdefault("told", set()):
        return 0
    names = sorted({os.path.basename(f) for f in files})
    to = recipients()
    if not to:
        if state.get("warned") != files:
            log.warning("restart notice: %d updated files need a restart, but there is no verified administrator to tell", len(files))
            state["warned"] = set(files)
        return 0
    subject, text = _message(names, now or datetime.now(timezone.utc))
    sent = sum(bool(send(hearing_alerts.SITE_HOST, address, subject, text)) for address in to)
    if sent:
        state["told"] = set(files)
        log.info("restart notice: %d updated files, emailed %d of %d administrators", len(files), sent, len(to))
    return sent


def start() -> None:
    """Starts the background rounds (see the module's docstring)."""
    if os.environ.get("RESTART_NOTICES", "1") == "0" or not os.environ.get("POSTMARK_TOKEN") or not os.path.exists("/proc/self/maps"):
        return
    state: dict = {}

    def loop():
        while True:
            time.sleep(INTERVAL_SECONDS if key_manager.KeyManager().is_key_in_memory() else 60)
            try:
                if key_manager.KeyManager().is_key_in_memory():
                    run_once(state)
            except Exception:
                log.exception("restart notice round")

    threading.Thread(target=loop, name="restart-notice", daemon=True).start()

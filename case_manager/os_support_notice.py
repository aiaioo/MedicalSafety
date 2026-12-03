"""Emails the administrators well before the server's Linux release stops being supported, and when a newer release can be moved to.

The dates come from the system's own release table (/usr/share/distro-info/<distribution>.csv, the `distro-info-data` package,
which the server's daily updates keep current), so nothing is fetched from the internet. A round, once a day, reads the
release in /etc/os-release and emails every verified administrator, once each (recorded in server_notices, so a restart of the
application does not repeat them):

  * 12, 6, 3 and 1 months before the end of the release's standard support, and again when it has ended. A server first
    seen already inside one of these windows gets only the most urgent notice, not one for each missed window;
  * when a newer release of the kind to move to (the next long-term release, for a long-term release; any newer one otherwise)
    has come out.

Like the other notices this must run inside the web app (the addresses are encrypted; see KEY_MANAGEMENT.md): start() runs a round
every INTERVAL_SECONDS on a daemon thread, skipping it while the key has not been entered, and does nothing without POSTMARK_TOKEN
(development), without a release table for the distribution, or if OS_SUPPORT_NOTICES=0.
"""

from __future__ import annotations

import csv
import logging
import os
import threading
import time
from datetime import date, datetime, timezone

import hearing_alerts
import key_manager
import mailer
import storage

log = logging.getLogger(__name__)

INTERVAL_SECONDS = int(os.environ.get("OS_SUPPORT_NOTICE_INTERVAL_SECONDS", 24 * 60 * 60))
OS_RELEASE = "/etc/os-release"
DISTRO_INFO_DIR = "/usr/share/distro-info"
WINDOWS = ((365, "a year"), (180, "six months"), (90, "three months"), (30, "a month"))  # days before the end, as the email says it


def read_os_release(path: str = OS_RELEASE) -> dict[str, str]:
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep:
                    values[key] = value.strip("\"'")
    except OSError:
        pass
    return values


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def load_releases(distribution: str, directory: str = DISTRO_INFO_DIR) -> list[dict]:
    """The release table for a distribution (oldest first): series, version, lts, release day, end of standard support, end of
    extended support (None where unknown or not applicable)."""
    try:
        with open(os.path.join(directory, f"{distribution}.csv"), encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return []
    releases = []
    for r in rows:
        version = (r.get("version") or "").strip()
        ends = _day(r.get("eol-server")) or _day(r.get("eol"))  # Ubuntu: the server's date; Debian: the plain one
        releases.append({
            "series": (r.get("series") or "").strip(),
            "version": version.replace(" LTS", ""),
            "name": (r.get("codename") or "").strip(),
            "lts": version.endswith("LTS"),  # Ubuntu's long-term releases (Debian has no such kind: all its releases are moved to)
            "released": _day(r.get("release")),
            "ends": ends,
            "extended_ends": _day(r.get("eol-esm")),
        })
    return releases


def due_notices(distribution: str, series: str, releases: list[dict], today: date, sent: set[str]) -> list[tuple[str, str, str]]:
    """[(notice key, subject, body)] still to send for the running `series`. Pure: `sent` is the keys already sent."""
    current = next((r for r in releases if r["series"] == series), None)
    if current is None:
        return []
    label = f"{distribution.capitalize()} {current['version']} ({current['name']})"
    out = []

    if current["ends"]:
        days_left = (current["ends"] - today).days
        reached = [(d, how) for d, how in WINDOWS if days_left <= d]
        key = f"eol:{series}:{reached[-1][0]}" if days_left > 0 and reached else None
        if days_left <= 0:
            key = f"eol:{series}:0"
        if key and key not in sent:
            extended = (f" Paid extended security maintenance (Ubuntu Pro) runs to {current['extended_ends']:%d %B %Y}."
                        if current["extended_ends"] and distribution == "ubuntu" else "")
            if days_left <= 0:
                subject = f"{label} is no longer supported"
                body = (f"Standard support for {label} ended on {current['ends']:%d %B %Y}. The server no longer receives security "
                        f"fixes through the normal updates.{extended}\n\nIt should be moved to a supported release now.")
            else:
                how = next(h for d, h in WINDOWS if f"eol:{series}:{d}" == key)
                subject = f"{label}: support ends in about {how}"
                body = (f"Standard support for {label}, the release this server runs, ends on {current['ends']:%d %B %Y} "
                        f"({days_left} days from now). After that the server gets no security fixes through the normal updates."
                        f"{extended}\n\nPlan the move to a newer release before then.")
            out.append((key, subject, body))

    # a release newer than this one that has come out, of the kind to move to
    newer = [r for r in releases if r["released"] and r["released"] <= today and r["released"] > (current["released"] or today)
             and (r["lts"] or not current["lts"])]
    if newer:
        target = newer[0]  # the next one up, not the latest, since releases are moved to one at a time
        key = f"upgrade:{target['series']}"
        if key not in sent:
            label_new = f"{distribution.capitalize()} {target['version']} ({target['name']})"
            out.append((key, f"{label_new} has been released", (
                f"{label_new} came out on {target['released']:%d %B %Y}; this server runs {label}"
                + (f", supported until {current['ends']:%d %B %Y}" if current["ends"] else "") + ".\n\n"
                "There is no need to hurry if the current release is well within its support, and the first point release of a "
                "long-term release is usually when the upgrade is offered. Pick a quiet time: the upgrade restarts the "
                "application, which clears the encryption key from memory, so the whole site is locked until an administrator "
                "enters it again. Take a snapshot of the server first.")))
    return out


def run_once(today: date | None = None, sent_keys=storage.server_notices_sent, mark=storage.mark_server_notice_sent,
             recipients=storage.admin_emails, send=mailer.send_email_now, release_info=read_os_release,
             load=load_releases) -> int:
    """One round; returns the number of emails sent. A notice is recorded as sent only if someone got it, so a round with Postmark
    down, or with no verified administrator yet, tries again the next day."""
    info = release_info()
    distribution, series = info.get("ID", ""), info.get("VERSION_CODENAME", "")
    releases = load(distribution) if distribution and series else []
    if not releases:
        return 0
    today = today or datetime.now(timezone.utc).date()
    sent_keys_now = sent_keys()
    notices = due_notices(distribution, series, releases, today, sent_keys_now)
    if not notices:
        return 0
    to = recipients()
    if not to:
        log.warning("server support notice due (%s) but there is no verified administrator to tell", notices[0][0])
        return 0
    total = 0
    for key, subject, body in notices:
        _, site, _ = mailer.site_for_host(hearing_alerts.SITE_HOST)
        text = f"{body}\n\nThis is an automatic notice from the {site} application. You get each of these once.\n"
        got = sum(bool(send(hearing_alerts.SITE_HOST, address, f"{site}: {subject}", text)) for address in to)
        if got:
            mark(key)
            total += got
            log.info("server support notice %s: emailed %d of %d administrators", key, got, len(to))
    return total


def start() -> None:
    """Starts the background rounds (see the module's docstring)."""
    if os.environ.get("OS_SUPPORT_NOTICES", "1") == "0" or not os.environ.get("POSTMARK_TOKEN"):
        return
    if not load_releases(read_os_release().get("ID", "")):
        return

    def loop():
        while True:
            time.sleep(INTERVAL_SECONDS if key_manager.KeyManager().is_key_in_memory() else 60)
            try:
                if key_manager.KeyManager().is_key_in_memory():
                    run_once()
            except Exception:
                log.exception("server support notice round")

    threading.Thread(target=loop, name="os-support-notice", daemon=True).start()

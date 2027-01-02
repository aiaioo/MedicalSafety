#!/usr/bin/env python3
"""Download new case-progress PDFs from each court's website.

Every court (see courts/) has its own Court subclass that knows how that court
publishes its lists; this script just runs them. Downloads go into pdfs/<court>/ and
what has been fetched is remembered in the crawl state (progress_storage.py).

Usage:  python downloader.py [--court ID ...] [--dry-run] [--back DAYS]
        (no --court: every court that isn't switched off)
"""

import argparse
import sys

from courts import all_courts, log

# Left out of a run unless named with --court. "kmc": the council moved to a new website, and the enquiry page the
# crawler reads is gone (2027-01-02). What was already collected stays, and is still analysed.
SWITCHED_OFF = {"kmc"}


def main():
    courts = all_courts()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--court", action="append", choices=sorted(courts),
                        help="court to download (repeatable); default: all not switched off")
    parser.add_argument("--dry-run", action="store_true", help="list new PDFs without downloading")
    parser.add_argument("--back", type=int, metavar="DAYS",
                        help="also fetch cause lists from this many days back (consumer courts; default 1)")
    args = parser.parse_args()

    failures = 0
    for court_id in args.court or sorted(set(courts) - SWITCHED_OFF):
        court = courts[court_id]
        log(f"== {court.name} ({court.id})")
        try:
            failures += court.download(args.dry_run, back_days=args.back)
        except Exception as e:
            failures += 1
            log(f"ERROR {court.id}: {e}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

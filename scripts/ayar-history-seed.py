#!/usr/bin/env python3
"""Register a consistent whole-ledger backup as a «بازگردانی دفتر» seed.

The history (`data/ayar-history.sqlite`) starts the moment the capture first
runs. A shop that made its mistake BEFORE that — mohsendavachi, 2026-09-15,
the reason this feature exists — can only get back to a point that some backup
holds. Registered seeds are offered as «نزدیک‌ترین نسخهٔ قبل/بعد» when the
exact moment is older than the history, and they are dropped after 32 days.

Only give it a file that is a CONSISTENT snapshot (SQLite backup API or
VACUUM INTO — e.g. the daily backup-now.sh archive), and the moment it was
taken. It refuses a file that fails quick_check or lacks a ledger table, and a
seed older than the newest row-moving data migration is never offered anyway.

Run on the host, so it writes the same history file the container reads:

    python3 scripts/ayar-history-seed.py --ts 2026-09-15T03:30:03Z \\
        --label "daily backup 07:00" /root/mohsen-backups/.../gold-shop.sqlite
"""
import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ayar_history  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--ts", required=True, help="ISO moment the snapshot was taken (UTC if no offset)")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    when = datetime.fromisoformat(args.ts.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    added = ayar_history.add_seed(os.path.abspath(args.path), when.timestamp(), args.label)
    print("seed %s: %s (%s) → %s" % ("added" if added else "already registered",
                                    when.isoformat(), ayar_history.moment_fa(when.timestamp()),
                                    ayar_history.db_path()))
    for row in ayar_history.seeds():
        print("  #%d  %s  %s  %s" % (row["id"], ayar_history.moment_fa(row["ts"]), row["file"], row["label"]))


if __name__ == "__main__":
    main()

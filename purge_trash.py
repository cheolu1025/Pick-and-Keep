"""Delete photos whose time in the trash is over (owner: A).

A deleted photo is not removed at once: it waits in the trash (S3 trash/ and the
trash table) so the user can bring it back. After TRASH_DAYS (default 30) this
script deletes the S3 object, its thumbnail and the record for good.

Usage (project root, venv active):
    python3 purge_trash.py           # delete what is due, print one line if anything happened
    python3 purge_trash.py --list    # show the trash of every user and when each photo is due

On EC2 this runs every minute from cron (deploy/crontab.txt). For a demo set
TRASH_DEMO_MINUTES=3 in .env: a trashed photo is then gone after about 3 minutes.
"""

import sys
from datetime import datetime, timedelta, timezone

import aws_utils
import db

KST = timezone(timedelta(hours=9))


def _kst(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(KST).strftime("%Y-%m-%d %H:%M")


def show() -> None:
    """Print every trashed photo with the time it will be deleted for good."""
    period = db.trash_period()
    photos = db.get_trash()
    print(f"trash period: {db.trash_period_label()}, photos in the trash: {len(photos)}")
    for p in photos:
        due = datetime.fromisoformat(p["deleted_at"]) + period
        print(f"  user {p['user_id']}  {p['filename']}  deleted {_kst(p['deleted_at'])}"
              f"  due {due.astimezone(KST):%Y-%m-%d %H:%M}  {p['s3_key']}")


def main() -> int:
    db.init_db()
    if "--list" in sys.argv:
        show()
        return 0
    result = aws_utils.purge_expired_trash()
    if result["purged"] or result["failed"]:
        stamp = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
        print(f"{stamp} purged {len(result['purged'])} photo(s) from the trash"
              f" (period {db.trash_period_label()}), failed {len(result['failed'])}")
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())

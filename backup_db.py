"""Back up the SQLite DB file to S3 (owner: A).

Why: the DB lives only on the EC2 disk. If the server is lost, the photos are
still in S3 but nobody knows whose they are, their original names, or the
accounts. A copy in S3 makes the DB as safe as the photos.

What it does: copies the DB safely (SQLite backup API, so it is correct even
while the web app is writing), uploads it as backups/photos_YYYY-MM-DD.db
(KST date; a later run on the same day replaces that day's file), and deletes
backups older than BACKUP_KEEP_DAYS (default 7).

Usage (project root, venv active):
    python3 backup_db.py                  # back up now + delete old backups
    python3 backup_db.py --list           # show the backups in S3
    python3 backup_db.py --download KEY   # save one backup as restored_<name>.db

On EC2 this runs every hour from cron (deploy/crontab.txt). A fixed time of day
would often be missed, because the Learner Lab server is only on for a few hours.

Restore (on EC2, project folder):
    venv/bin/python backup_db.py --list
    venv/bin/python backup_db.py --download backups/photos_2026-12-04.db
    sudo systemctl stop pickandkeep pickandkeep-worker
    mv photos.db photos.db.broken; rm -f photos.db-wal photos.db-shm
    mv restored_photos_2026-12-04.db photos.db
    sudo systemctl start pickandkeep pickandkeep-worker
The download never overwrites the live DB; swapping the file is a manual step.
"""

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

import aws_utils
import db

load_dotenv()

PREFIX = "backups/"
DEFAULT_KEEP_DAYS = 7
KST = timezone(timedelta(hours=9))


def keep_days() -> float:
    """.env BACKUP_KEEP_DAYS (default 7)."""
    return db._positive_float("BACKUP_KEEP_DAYS") or DEFAULT_KEEP_DAYS


def backup_key(now: datetime | None = None, prefix: str = PREFIX) -> str:
    """'backups/photos_2026-12-04.db' for the given time (KST date)."""
    now = now or datetime.now(timezone.utc)
    return f"{prefix}photos_{now.astimezone(KST):%Y-%m-%d}.db"


def make_copy(dest_path: str) -> None:
    """Write a consistent copy of the DB file to dest_path.

    Uses SQLite's backup API instead of copying the file, because in WAL mode
    recent changes can still be in the -wal side file.
    """
    src = sqlite3.connect(db._db_path(), timeout=10)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def upload_backup(prefix: str = PREFIX) -> str:
    """Copy the DB and upload it; return the S3 key."""
    key = backup_key(prefix=prefix)
    with tempfile.TemporaryDirectory() as tmp:
        copy_path = os.path.join(tmp, "copy.db")
        make_copy(copy_path)
        aws_utils._s3().upload_file(copy_path, aws_utils._bucket(), key)
    return key


def list_backups(prefix: str = PREFIX) -> list[dict]:
    """[{"key", "size", "modified"}], newest first."""
    s3, bucket = aws_utils._s3(), aws_utils._bucket()
    found = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            found.append({"key": obj["Key"], "size": obj["Size"], "modified": obj["LastModified"]})
    return sorted(found, key=lambda b: b["modified"], reverse=True)


def delete_old_backups(older_than: timedelta, prefix: str = PREFIX) -> list[str]:
    """Delete backups last written more than `older_than` ago; return their keys.

    The newest backup is always kept, even if it is old (e.g. after a long
    break), so there is never a moment with no backup at all.
    """
    backups = list_backups(prefix)
    cutoff = datetime.now(timezone.utc) - older_than
    old = [b["key"] for b in backups[1:] if b["modified"] < cutoff]
    for key in old:
        aws_utils._s3().delete_object(Bucket=aws_utils._bucket(), Key=key)
    return old


def download_backup(key: str, dest_path: str | None = None) -> str:
    """Save one backup next to the project as restored_<name>.db; return the path.

    Refuses to write over an existing file, so the live DB cannot be replaced
    by accident.
    """
    dest_path = dest_path or "restored_" + os.path.basename(key)
    if os.path.exists(dest_path):
        raise FileExistsError(f"{dest_path} already exists; move or delete it first")
    aws_utils._s3().download_file(aws_utils._bucket(), key, dest_path)
    return dest_path


def main() -> int:
    args = sys.argv[1:]
    stamp = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")

    if "--list" in args:
        for b in list_backups():
            print(f"{b['modified'].astimezone(KST):%Y-%m-%d %H:%M} KST  {b['size'] / 1024:8.1f} KB  {b['key']}")
        return 0

    if "--download" in args:
        i = args.index("--download")
        if i + 1 >= len(args):
            print("usage: backup_db.py --download backups/photos_YYYY-MM-DD.db", file=sys.stderr)
            return 2
        print(f"saved to {download_backup(args[i + 1])}")
        return 0

    if not os.path.exists(db._db_path()):
        print(f"{stamp} no DB file at {db._db_path()}, nothing to back up")
        return 0
    key = upload_backup()
    removed = delete_old_backups(timedelta(days=keep_days()))
    print(f"{stamp} backed up to {key}" + (f", deleted {len(removed)} old" if removed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

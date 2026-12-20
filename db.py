"""SQLite storage for Pick & Keep: photo records, users, upload log (owner: A).

B calls these functions only; the table structure is internal to this module.
All timestamps are UTC ISO 8601 strings, so periods can be compared as strings.

Users (added 2026-12-04): every photo has an owner (user_id). Functions take an
optional user_id; when it is left out they behave as before the login feature
(all users / owner = DEFAULT_USER_ID), so older calls keep working.
"""

import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash  # ships with Flask

load_dotenv()

FOLDERS = ("keep", "hold")
DEFAULT_HOLD_DAYS = 60
DEFAULT_KEEP_DAYS = 90            # same as KEEP_DAYS in deploy/setup_lifecycle.py
DEFAULT_TRASH_DAYS = 30           # deleted photos wait this long in the trash
TRASH_PREFIX = "trash/"           # S3 keys of trashed photos: "trash/" + the key they had
DEFAULT_USER_ID = 1               # owner of photos saved before the login feature
DEFAULT_STORAGE_LIMIT_MB = 1024   # free storage per user (keep + hold)
DEFAULT_DAILY_UPLOAD_LIMIT = 200  # photos a user may upload for classification per day (KST)
DEFAULT_MAX_USERS = 50            # sign-up closes at this many accounts
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{3,20}")
KST = timezone(timedelta(hours=9))  # "today" for the daily upload limit

# status: kept for compatibility, always 'done'. SQS progress is tracked by B
# in tmp/<batch_id>/<photo_id>.result.json, not in this DB (agreed 2026-11-22).
# notified_at: when check_hold.py last emailed about this photo (NULL = never).
# category: B's group key (e.g. 'dog', 'food', 'screenshot'), NULL if not given.
#   Display names live in B's classify.GROUP_INFO, so only the key is stored.
# user_id: owner (users.id). Photos saved before the login feature belong to user 1.
# thumb_key: S3 key of the small list image (aws_utils.upload_thumbnail), NULL if none.
# kept_at: when the photo entered keep/ (saved there, or moved there from hold);
#   NULL while it is in hold. The 90-day move to Glacier IR is counted from this
#   time, because moving a photo copies it and S3 counts from the copy.
#
# users: password_hash is a salted scrypt hash (werkzeug); the password itself is
#   never stored. username is unique ignoring upper/lower case.
# upload_log: one row per photo uploaded for classification, saved or not.
#   Used for "what if you had backed up everything" and the daily limit.
#   With a file_hash, the same photo from the same user is logged only once.
# trash: photos the user deleted. The row is moved here from photos (same id and
#   columns, plus deleted_at), so nothing that reads photos sees it any more:
#   lists, the storage limit, the duplicate check, the hold alert. folder is
#   where the photo was (keep / hold) and where a restore puts it back.
_TABLE = """
CREATE TABLE IF NOT EXISTS photos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    filename     TEXT NOT NULL,
    s3_key       TEXT NOT NULL UNIQUE,
    folder       TEXT NOT NULL CHECK (folder IN ('keep', 'hold')),
    labels       TEXT,
    size         INTEGER NOT NULL,
    uploaded_at  TEXT NOT NULL,
    last_viewed  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'done'
        CHECK (status IN ('pending', 'done', 'failed')),
    file_hash    TEXT,
    notified_at  TEXT,
    category     TEXT,
    user_id      INTEGER NOT NULL DEFAULT 1,
    thumb_key    TEXT,
    kept_at      TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS upload_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    file_hash    TEXT,
    size         INTEGER NOT NULL,
    uploaded_at  TEXT NOT NULL,
    UNIQUE (user_id, file_hash)
);
CREATE TABLE IF NOT EXISTS trash (
    id           INTEGER PRIMARY KEY,
    filename     TEXT NOT NULL,
    s3_key       TEXT NOT NULL UNIQUE,
    folder       TEXT NOT NULL,
    labels       TEXT,
    size         INTEGER NOT NULL,
    uploaded_at  TEXT NOT NULL,
    last_viewed  TEXT NOT NULL,
    file_hash    TEXT,
    category     TEXT,
    user_id      INTEGER NOT NULL,
    thumb_key    TEXT,
    kept_at      TEXT,
    deleted_at   TEXT NOT NULL
);
"""
# Duplicate check is per user: two users may each keep the same photo.
# The old index (one hash in the whole table) is dropped when found.
_INDEXES = """
DROP INDEX IF EXISTS idx_photos_file_hash;
CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_user_hash ON photos (user_id, file_hash);
"""

# columns added after the first version; init_db() adds them to older DB files
_ADDED_COLUMNS = {"file_hash": "TEXT", "notified_at": "TEXT", "category": "TEXT",
                  "user_id": "INTEGER NOT NULL DEFAULT 1", "thumb_key": "TEXT",
                  "kept_at": "TEXT"}


# ---------- internal helpers ----------

def _db_path() -> str:
    return os.getenv("DB_PATH", "photos.db")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _connect():
    """Open a connection, commit on success, roll back on error, always close."""
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["labels"] = json.loads(d["labels"]) if d["labels"] else []
    return d


def _check_folder(folder: str) -> None:
    if folder not in FOLDERS:
        raise ValueError(f"folder must be one of {FOLDERS}, got {folder!r}")


def _owner(user_id: int | None) -> tuple[str, list]:
    """SQL condition + parameters that limit a query to one user (nothing if None)."""
    return ("", []) if user_id is None else (" AND user_id = ?", [user_id])


def _positive_float(name: str) -> float | None:
    """Read a positive number from the environment; None if empty or invalid."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if value <= 0:
        print(f"[db] ignoring invalid {name}={raw!r}", file=sys.stderr)
        return None
    return value


# ---------- hold period (normal 60 days / demo mode a few minutes) ----------

def hold_period() -> timedelta:
    """How long a hold photo may stay unviewed before it is reported.

    .env HOLD_DEMO_MINUTES (demo mode) wins over HOLD_DAYS (default 60).
    The Flask app reads .env at startup, so restart it after changing these.
    """
    minutes = _positive_float("HOLD_DEMO_MINUTES")
    if minutes:
        return timedelta(minutes=minutes)
    return timedelta(days=_positive_float("HOLD_DAYS") or DEFAULT_HOLD_DAYS)


def hold_period_label() -> str:
    """Human-readable hold period for screens and emails, e.g. '60일' or '2분'."""
    period = hold_period()
    if period < timedelta(days=1):
        return f"{period.total_seconds() / 60:g}분"
    return f"{period.total_seconds() / 86400:g}일"


# ---------- interface (agreed with B) ----------

def init_db() -> None:
    """Create the tables and indexes if they do not exist.

    Also adds columns introduced later to an existing DB file, so an old
    photos.db keeps working without being deleted. Existing photos get
    user_id 1, i.e. they belong to the first account that signs up, and
    existing keep photos get kept_at = their upload time.
    """
    with _connect() as conn:
        conn.executescript(_TABLE)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(photos)")}
        for column, col_type in _ADDED_COLUMNS.items():
            if column in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE photos ADD COLUMN {column} {col_type}")
            except sqlite3.OperationalError as e:
                # another process (web worker / SQS worker) added it a moment ago
                if "duplicate column name" not in str(e):
                    raise
        conn.execute("UPDATE photos SET kept_at = uploaded_at"
                     " WHERE folder = 'keep' AND kept_at IS NULL")
        conn.executescript(_INDEXES)


def save_photo_record(filename: str, s3_key: str, folder: str,
                      labels: list[dict], size: int,
                      file_hash: str | None = None,
                      category: str | None = None, *,
                      user_id: int | None = None,
                      thumb_key: str | None = None) -> int:
    """Insert a photo record and return its id.

    file_hash is optional (SHA-256 of the original upload bytes). If the same
    user already saved this hash, sqlite3.IntegrityError is raised, so call
    is_duplicate() first.
    category is optional: the final group key the user chose (e.g. 'food').
    user_id is the owner (logged-in user); left out = DEFAULT_USER_ID.
    thumb_key is the key returned by aws_utils.upload_thumbnail(), if any.
    """
    _check_folder(folder)
    now = _now()
    owner = DEFAULT_USER_ID if user_id is None else user_id
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO photos (filename, s3_key, folder, labels, size,"
            " uploaded_at, last_viewed, file_hash, category, user_id, thumb_key,"
            " kept_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (filename, s3_key, folder, json.dumps(labels, ensure_ascii=False),
             size, now, now, file_hash, category, owner, thumb_key,
             now if folder == "keep" else None),
        )
        return cur.lastrowid


def get_photos(folder: str, user_id: int | None = None) -> list[dict]:
    """Return the photos in a folder, newest first. labels is a list of dicts.

    With user_id only that user's photos are returned (use this on every screen).
    """
    _check_folder(folder)
    who, params = _owner(user_id)
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM photos WHERE folder = ?{who} ORDER BY uploaded_at DESC, id DESC",
            [folder, *params],
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_photo(photo_id: int, user_id: int | None = None) -> dict | None:
    """One photo by its id, or None if there is no such photo.

    The id never changes, while s3_key changes when a photo is moved
    (hold -> keep), so screens should pass the id around.
    With user_id this is also the ownership check: another user's photo gives
    None, exactly like a photo that does not exist.
    """
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(f"SELECT * FROM photos WHERE id = ?{who}",
                           [photo_id, *params]).fetchone()
    return _row_to_dict(row) if row else None


def update_category(photo_id: int, category: str | None) -> bool:
    """Change a saved photo's group (e.g. from the vault screen).

    Uses the id, so it works the same after a hold -> keep move.
    Returns False if there is no such photo. Does not count as viewing.
    """
    with _connect() as conn:
        cur = conn.execute("UPDATE photos SET category = ? WHERE id = ?",
                           (category, photo_id))
        return cur.rowcount > 0


def update_last_viewed(s3_key: str) -> None:
    """Set last_viewed to now. Also used for the '60-day extension' button."""
    with _connect() as conn:
        conn.execute("UPDATE photos SET last_viewed = ? WHERE s3_key = ?",
                     (_now(), s3_key))


def get_saved_size(user_id: int | None = None) -> int:
    """Total bytes of saved photos (keep + hold) = space the user can free."""
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(f"SELECT COALESCE(SUM(size), 0) FROM photos WHERE 1 = 1{who}",
                           params).fetchone()
    return int(row[0])


def _hold_cutoff(days: float | None) -> str:
    period = hold_period() if days is None else timedelta(days=days)
    return (datetime.now(timezone.utc) - period).isoformat(timespec="seconds")


def get_old_hold_photos(days: float | None = None,
                        user_id: int | None = None) -> list[dict]:
    """Hold photos whose last_viewed is older than the hold period.

    days=None (default) uses .env (HOLD_DAYS, or HOLD_DEMO_MINUTES in demo
    mode), so the banner follows demo mode automatically. Passing a number
    still works as before, e.g. get_old_hold_photos(60).
    With user_id only that user's photos (banner: get_old_hold_photos(user_id=uid)).
    """
    cutoff = _hold_cutoff(days)
    who, params = _owner(user_id)
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM photos WHERE folder = 'hold' AND last_viewed < ?{who}"
            " ORDER BY last_viewed",
            [cutoff, *params],
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete_photo_record(s3_key: str) -> None:
    """Delete a photo record. Call together with aws_utils.delete_photo()."""
    with _connect() as conn:
        conn.execute("DELETE FROM photos WHERE s3_key = ?", (s3_key,))


def is_duplicate(file_hash: str, user_id: int | None = None) -> dict | None:
    """Return the existing photo with this hash, or None if it is new.

    With user_id only that user's vault is checked, so a photo another user
    already saved is still "new" for this user (and nothing about it leaks).
    """
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(f"SELECT * FROM photos WHERE file_hash = ?{who}",
                           [file_hash, *params]).fetchone()
    return _row_to_dict(row) if row else None


# ---------- users (login) ----------

def _user_dict(row: sqlite3.Row) -> dict:
    """User info that is safe to put in a session or on a screen (no hash)."""
    return {"id": row["id"], "username": row["username"], "created_at": row["created_at"]}


def max_users() -> int:
    """.env MAX_USERS (default 50): protects the AWS budget from mass sign-ups."""
    return int(_positive_float("MAX_USERS") or DEFAULT_MAX_USERS)


def count_users() -> int:
    with _connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def _format_problem(username: str, password: str) -> str | None:
    if not _USERNAME_RE.fullmatch(username):
        return "username"
    if not MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN:
        return "password"
    return None


def signup_problem(username: str, password: str) -> str | None:
    """Why create_user() would refuse this sign-up, or None if it is fine.

    'full'     : MAX_USERS accounts already exist
    'username' : not 3-20 characters of letters, digits, underscore
    'password' : shorter than MIN_PASSWORD_LEN (8) or longer than 128
    'taken'    : the username already exists (upper/lower case ignored)
    Lets the sign-up screen show the right message before calling create_user().
    """
    username = (username or "").strip()
    if count_users() >= max_users():
        return "full"
    problem = _format_problem(username, password or "")
    if problem:
        return problem
    with _connect() as conn:
        taken = conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
    return "taken" if taken else None


def create_user(username: str, password: str) -> int | None:
    """Create an account and return the new user's id, or None if it was refused.

    None = the username is taken (or one of the other signup_problem() reasons).
    Only a salted hash of the password is stored, so nobody who reads the DB
    file (or its S3 backup) can see the password.
    """
    username = (username or "").strip()
    password = password or ""
    if _format_problem(username, password):
        return None
    password_hash = generate_password_hash(password)  # slow on purpose; done before locking
    try:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")  # count + insert as one step (two sign-ups at once)
            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] >= max_users():
                return None
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, password_hash, _now()))
            return int(cur.lastrowid or 0)
    except sqlite3.IntegrityError:  # same username (also when two people sign up at once)
        return None


def check_login(username: str, password: str) -> dict | None:
    """Return {"id", "username", "created_at"} if the password is right, else None.

    None for both "no such user" and "wrong password", so the screen cannot be
    used to find out which usernames exist.
    """
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?",
                           ((username or "").strip(),)).fetchone()
    if row is None or not check_password_hash(row["password_hash"], password or ""):
        return None
    return _user_dict(row)


def get_user(user_id: int) -> dict | None:
    """User info by id, or None (e.g. the id in an old session after a DB reset)."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_dict(row) if row else None


# ---------- storage limit and usage (per user) ----------

def keep_period() -> timedelta:
    """How long a keep photo stays in S3 Standard before it moves to Glacier IR.

    90 days (the lifecycle rule), or .env KEEP_DEMO_MINUTES in demo mode.
    """
    minutes = _positive_float("KEEP_DEMO_MINUTES")
    return timedelta(minutes=minutes) if minutes else timedelta(days=DEFAULT_KEEP_DAYS)


def storage_limit() -> int:
    """Free storage per user in bytes (.env STORAGE_LIMIT_MB, default 1024 = 1 GB)."""
    return int((_positive_float("STORAGE_LIMIT_MB") or DEFAULT_STORAGE_LIMIT_MB) * 1024 * 1024)


def get_usage(user_id: int | None = None) -> dict:
    """Everything the limit / price screens need, in bytes and counts.

    {"keep", "hold",        # bytes in each folder
     "keep_cold",           # part of keep older than keep_period(): in Glacier IR, cheaper
     "keep_count", "hold_count",
     "total", "limit", "left", "over"}
    The limit counts keep + hold together. keep_cold is counted from kept_at
    (when the photo entered keep), which is also when S3 starts its 90 days.
    """
    cutoff = (datetime.now(timezone.utc) - keep_period()).isoformat(timespec="seconds")
    who, params = _owner(user_id)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT folder, COUNT(*) AS n, COALESCE(SUM(size), 0) AS size,"
            " COALESCE(SUM(CASE WHEN kept_at < ? THEN size ELSE 0 END), 0) AS cold"
            f" FROM photos WHERE 1 = 1{who} GROUP BY folder",
            [cutoff, *params],
        ).fetchall()
    by = {r["folder"]: r for r in rows}
    keep = int(by["keep"]["size"]) if "keep" in by else 0
    hold = int(by["hold"]["size"]) if "hold" in by else 0
    total, limit = keep + hold, storage_limit()
    return {
        "keep": keep,
        "hold": hold,
        "keep_cold": int(by["keep"]["cold"]) if "keep" in by else 0,
        "keep_count": int(by["keep"]["n"]) if "keep" in by else 0,
        "hold_count": int(by["hold"]["n"]) if "hold" in by else 0,
        "total": total,
        "limit": limit,
        "left": max(0, limit - total),
        "over": total > limit,
    }


# ---------- upload log (everything a user uploaded, saved or not) ----------

def daily_upload_limit() -> int:
    """.env DAILY_UPLOAD_LIMIT (default 200): Rekognition is billed per photo."""
    return int(_positive_float("DAILY_UPLOAD_LIMIT") or DEFAULT_DAILY_UPLOAD_LIMIT)


def record_upload(user_id: int, size: int, file_hash: str | None = None) -> bool:
    """Remember that this user uploaded a photo for classification.

    Call once per uploaded photo, whether it is saved or not. If file_hash is
    given, the same photo uploaded again by the same user is not counted twice
    (returns False); without it every call adds a row.
    """
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO upload_log (user_id, file_hash, size, uploaded_at)"
            " VALUES (?, ?, ?, ?)", (user_id, file_hash, size, _now()))
        return cur.rowcount > 0


def get_uploaded_size(user_id: int | None = None) -> int:
    """Total bytes of everything the user uploaded so far, saved or not.

    Compare with get_usage()["total"]: this = "if you had backed up everything",
    that = "what you chose to keep". Counting starts when record_upload() was
    first used (2026-12).
    """
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT COALESCE(SUM(size), 0) FROM upload_log WHERE 1 = 1{who}",
            params).fetchone()
    return int(row[0])


def count_uploads(user_id: int | None = None) -> int:
    """How many photos the user uploaded so far, saved or not.

    The number that goes with get_uploaded_size() (that one is bytes). Compare with
    the photos in keep + hold to show "uploaded 20, kept 12". The same photo
    uploaded twice counts once (see record_upload).
    """
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM upload_log WHERE 1 = 1{who}", params).fetchone()
    return int(row[0])


def count_uploads_today(user_id: int | None = None) -> int:
    """How many photos the user uploaded today. The day changes at midnight KST."""
    midnight = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM upload_log WHERE uploaded_at >= ?{who}",
            [cutoff, *params]).fetchone()
    return int(row[0])


# ---------- used inside A's code ----------

def update_photo_location(old_s3_key: str, new_s3_key: str, new_folder: str) -> None:
    """Change folder and s3_key after an S3 move (used by aws_utils.move_photo).

    kept_at becomes now when the photo enters keep (the S3 copy is a new object,
    so its 90 days start again) and NULL when it goes back to hold.
    A photo that enters hold gets last_viewed = now: its hold period starts at
    the move, so a photo kept for a year is not reported as "old" right away.
    """
    _check_folder(new_folder)
    now = _now()
    with _connect() as conn:
        if new_folder == "keep":
            cur = conn.execute(
                "UPDATE photos SET s3_key = ?, folder = 'keep', kept_at = ? WHERE s3_key = ?",
                (new_s3_key, now, old_s3_key))
        else:
            cur = conn.execute(
                "UPDATE photos SET s3_key = ?, folder = 'hold', kept_at = NULL, last_viewed = ?"
                " WHERE s3_key = ?", (new_s3_key, now, old_s3_key))
        if cur.rowcount == 0:
            raise LookupError(f"no photo record for s3_key {old_s3_key!r}")


# ---------- trash (deleted photos wait here before they are removed for good) ----------

_PHOTO_COLUMNS = ("filename, labels, size, uploaded_at, file_hash, category,"
                  " user_id, thumb_key")  # copied as they are between photos and trash


def trash_period() -> timedelta:
    """How long a deleted photo stays in the trash before purge_trash.py removes it.

    .env TRASH_DEMO_MINUTES (demo mode) wins over TRASH_DAYS (default 30).
    """
    minutes = _positive_float("TRASH_DEMO_MINUTES")
    if minutes:
        return timedelta(minutes=minutes)
    return timedelta(days=_positive_float("TRASH_DAYS") or DEFAULT_TRASH_DAYS)


def trash_period_label() -> str:
    """Human-readable trash period for screens, e.g. '30일' or '3분'."""
    period = trash_period()
    if period < timedelta(days=1):
        return f"{period.total_seconds() / 60:g}분"
    return f"{period.total_seconds() / 86400:g}일"


def move_record_to_trash(s3_key: str, trash_key: str) -> None:
    """Move a photo record from photos to trash (used by aws_utils.trash_photo).

    The record keeps its id; s3_key becomes trash_key and deleted_at is now.
    Both steps happen in one transaction, so the photo is never in both tables.
    """
    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO trash (id, s3_key, folder, last_viewed, kept_at, deleted_at, {_PHOTO_COLUMNS})"
            f" SELECT id, ?, folder, last_viewed, kept_at, ?, {_PHOTO_COLUMNS}"
            " FROM photos WHERE s3_key = ?", (trash_key, _now(), s3_key))
        if cur.rowcount == 0:
            raise LookupError(f"no photo record for s3_key {s3_key!r}")
        conn.execute("DELETE FROM photos WHERE s3_key = ?", (s3_key,))


def restore_record_from_trash(trash_key: str, s3_key: str) -> None:
    """Put a trashed photo record back into photos (used by aws_utils.restore_photo).

    It returns to the folder it was in, with the same id. last_viewed (and
    kept_at for keep) become now, as for a photo that was just moved there:
    the hold period and the 90 days to Glacier IR start again.
    Raises sqlite3.IntegrityError if the user saved the same photo again while
    this one was in the trash (one hash per user).
    """
    now = _now()
    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO photos (id, s3_key, folder, last_viewed, kept_at, {_PHOTO_COLUMNS})"
            f" SELECT id, ?, folder, ?, CASE WHEN folder = 'keep' THEN ? END, {_PHOTO_COLUMNS}"
            " FROM trash WHERE s3_key = ?", (s3_key, now, now, trash_key))
        if cur.rowcount == 0:
            raise LookupError(f"no trash record for s3_key {trash_key!r}")
        conn.execute("DELETE FROM trash WHERE s3_key = ?", (trash_key,))


def get_trash(user_id: int | None = None) -> list[dict]:
    """Photos in the trash, most recently deleted first (each has deleted_at)."""
    who, params = _owner(user_id)
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM trash WHERE 1 = 1{who} ORDER BY deleted_at DESC, id DESC",
            params).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_trash_photo(photo_id: int, user_id: int | None = None) -> dict | None:
    """One trashed photo by id; None if there is none or it is another user's."""
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(f"SELECT * FROM trash WHERE id = ?{who}",
                           [photo_id, *params]).fetchone()
    return _row_to_dict(row) if row else None


def count_trash(user_id: int | None = None) -> int:
    who, params = _owner(user_id)
    with _connect() as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM trash WHERE 1 = 1{who}", params).fetchone()
    return int(row[0])


def get_expired_trash() -> list[dict]:
    """Trashed photos of every user whose trash period is over (for purge_trash.py)."""
    cutoff = (datetime.now(timezone.utc) - trash_period()).isoformat(timespec="seconds")
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM trash WHERE deleted_at <= ? ORDER BY deleted_at",
                            (cutoff,)).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete_trash_record(s3_key: str) -> None:
    """Forget a trashed photo for good. Call after its S3 objects are deleted."""
    with _connect() as conn:
        conn.execute("DELETE FROM trash WHERE s3_key = ?", (s3_key,))


# ---------- hold alert (used by check_hold.py) ----------

def get_photos_to_notify() -> list[dict]:
    """Old hold photos that have not been emailed about yet.

    A photo is reported once. If the user extends it (update_last_viewed)
    and it becomes old again, it is reported again (notified_at < last_viewed).
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM photos WHERE folder = 'hold' AND last_viewed < ?"
            " AND (notified_at IS NULL OR notified_at < last_viewed)"
            " ORDER BY last_viewed",
            (_hold_cutoff(None),),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def mark_notified(s3_keys: list[str]) -> None:
    """Record that an alert was sent for these photos."""
    if not s3_keys:
        return
    placeholders = ",".join("?" * len(s3_keys))
    with _connect() as conn:
        conn.execute(f"UPDATE photos SET notified_at = ? WHERE s3_key IN ({placeholders})",
                     [_now(), *s3_keys])

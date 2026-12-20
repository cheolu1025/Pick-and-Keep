"""Smoke test for A's code (db.py, aws_utils.py, backup_db.py).

Usage (project root, venv active):
    python3 test_a_infra.py            # DB + S3 (Learner Lab must be running)
    python3 test_a_infra.py --db-only  # DB only, no AWS needed

Uses a separate test_a_infra.db, so the real photos.db is never touched.
S3 test objects are deleted at the end even if a step fails.
"""

import os
import sys
import tempfile
import urllib.parse
import urllib.request

TEST_DB = "test_a_infra.db"
# set before importing db (dotenv does not override existing values)
os.environ["DB_PATH"] = TEST_DB
os.environ["HOLD_DAYS"] = "60"
os.environ["HOLD_DEMO_MINUTES"] = ""
os.environ["KEEP_DEMO_MINUTES"] = ""
for _name in ("STORAGE_LIMIT_MB", "DAILY_UPLOAD_LIMIT", "MAX_USERS", "BACKUP_KEEP_DAYS"):
    os.environ[_name] = ""  # empty = built-in default, whatever the local .env says

import db  # noqa: E402

LABELS = [{"name": "Food", "confidence": 97.2}, {"name": "Pizza", "confidence": 88.1}]


def ok(msg: str) -> None:
    print(f"[OK] {msg}")


def remove_test_db() -> None:
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(TEST_DB + suffix):
            os.remove(TEST_DB + suffix)


def test_db() -> None:
    db.init_db()
    db.init_db()  # second call must not fail
    ok("init_db (table + WAL)")

    pid = db.save_photo_record("점심_피자.jpg", "hold/2026/11/aaa_test.jpg", "hold",
                               LABELS, 1000, file_hash="hash-1", category="food")
    db.save_photo_record("cat.png", "keep/2026/11/bbb_cat.png", "keep", [], 500)
    db.save_photo_record("dog.png", "keep/2026/11/ccc_dog.png", "keep", [], 300)  # no hash x2
    hold = db.get_photos("hold")
    assert len(hold) == 1 and hold[0]["filename"] == "점심_피자.jpg"
    assert hold[0]["labels"] == LABELS and hold[0]["status"] == "done"
    assert hold[0]["category"] == "food"
    assert len(db.get_photos("keep")) == 2
    assert all(p["category"] is None for p in db.get_photos("keep"))  # not given -> None
    ok("save_photo_record / get_photos (Korean filename, labels JSON, status=done, category)")

    assert db.get_saved_size() == 1800
    ok("get_saved_size")

    assert db.is_duplicate("hash-1")["id"] == pid
    assert db.is_duplicate("hash-unknown") is None
    try:
        db.save_photo_record("again.jpg", "hold/2026/11/ddd.jpg", "hold", [], 1, file_hash="hash-1")
        raise AssertionError("duplicate hash was saved")
    except db.sqlite3.IntegrityError:
        pass
    ok("is_duplicate + duplicate hash rejected")

    assert db.get_old_hold_photos(days=60) == []
    assert len(db.get_old_hold_photos(days=-1)) == 1
    before = hold[0]["last_viewed"]
    with db._connect() as conn:  # simulate an old photo (demo method)
        conn.execute("UPDATE photos SET last_viewed = '2026-01-01T00:00:00+00:00' WHERE id = ?", (pid,))
    assert len(db.get_old_hold_photos(days=60)) == 1
    db.update_last_viewed("hold/2026/11/aaa_test.jpg")
    assert db.get_old_hold_photos(days=60) == []
    assert db.get_photos("hold")[0]["last_viewed"] >= before
    ok("get_old_hold_photos / update_last_viewed (60-day extension)")

    db.update_photo_location("hold/2026/11/aaa_test.jpg", "keep/2026/11/aaa_test.jpg", "keep")
    assert len(db.get_photos("keep")) == 3 and db.get_photos("hold") == []
    moved = db.get_photo(pid)  # same id after a move, new key and folder
    assert moved["s3_key"] == "keep/2026/11/aaa_test.jpg" and moved["folder"] == "keep"
    assert moved["filename"] == "점심_피자.jpg" and db.get_photo(99999) is None
    viewed = moved["last_viewed"]
    assert db.update_category(pid, "landscape") is True  # by id, works after the move
    assert db.get_photo(pid)["category"] == "landscape"
    assert db.get_photo(pid)["last_viewed"] == viewed  # changing group is not viewing
    assert db.update_category(99999, "food") is False
    db.delete_photo_record("keep/2026/11/aaa_test.jpg")
    assert len(db.get_photos("keep")) == 2
    try:
        db.save_photo_record("x.jpg", "trash/x.jpg", "trash", [], 1)
        raise AssertionError("invalid folder accepted")
    except ValueError:
        pass
    ok("update_photo_location / get_photo(id) / update_category after move / delete / folder check")


def _set_last_viewed(s3_key: str, last_viewed: str, notified_at: str | None = None) -> None:
    with db._connect() as conn:
        conn.execute("UPDATE photos SET last_viewed = ?, notified_at = ? WHERE s3_key = ?",
                     (last_viewed, notified_at, s3_key))


def test_hold_alert() -> None:
    import sqlite3
    from datetime import timedelta

    import check_hold

    # hold period: normal / demo mode / invalid value
    assert db.hold_period() == timedelta(days=60) and db.hold_period_label() == "60일"
    os.environ["HOLD_DEMO_MINUTES"] = "2"
    assert db.hold_period() == timedelta(minutes=2) and db.hold_period_label() == "2분"
    os.environ["HOLD_DEMO_MINUTES"] = "abc"
    assert db.hold_period() == timedelta(days=60)
    os.environ["HOLD_DEMO_MINUTES"] = ""
    ok("hold_period / hold_period_label (60일, demo 2분, invalid -> 60일)")

    import archive_keep
    assert archive_keep.demo_period() is None  # off by default -> real lifecycle rule
    os.environ["KEEP_DEMO_MINUTES"] = "3"
    assert archive_keep.demo_period() == timedelta(minutes=3)
    os.environ["KEEP_DEMO_MINUTES"] = ""
    try:
        archive_keep.archive_old_keep(timedelta(0), prefix="hold/")
        raise AssertionError("hold/ prefix accepted")
    except ValueError:
        pass
    ok("archive_keep.demo_period (off / 3 min), hold/ is never archived")

    key = "hold/2026/11/alert_test.jpg"
    db.save_photo_record("보류_테스트.jpg", key, "hold", [], 2_500_000)
    assert db.get_old_hold_photos() == [] and db.get_photos_to_notify() == []
    os.environ["HOLD_DEMO_MINUTES"] = "2"
    _set_last_viewed(key, db._hold_cutoff(0.01))  # ~14 minutes ago
    assert len(db.get_old_hold_photos()) == 1  # banner follows demo mode
    assert len(db.get_old_hold_photos(60)) == 0  # explicit days still works
    os.environ["HOLD_DEMO_MINUTES"] = ""
    ok("get_old_hold_photos() follows demo mode, explicit days unchanged")

    _set_last_viewed(key, "2026-01-01T00:00:00+00:00")
    assert len(db.get_photos_to_notify()) == 1
    db.mark_notified([key])
    assert db.get_photos_to_notify() == []  # reported only once
    _set_last_viewed(key, "2026-01-03T00:00:00+00:00", notified_at="2026-01-02T00:00:00+00:00")
    assert len(db.get_photos_to_notify()) == 1  # extended, then old again -> report again
    db.mark_notified([])  # no-op
    ok("get_photos_to_notify / mark_notified (no repeated email, re-alert after extension)")

    photos = [{"filename": f"사진{i}.jpg", "size": 1_048_576, "last_viewed": "2026-01-01T00:00:00+00:00"}
              for i in range(12)]
    subject, body = check_hold.build_message(photos, "http://1.2.3.4")
    assert subject.isascii() and len(subject) < 100 and "12 photo(s)" in subject
    assert "사진0.jpg" in body and "외 2장" in body and "12.0 MB" in body and "http://1.2.3.4" in body
    assert "2026-01-01 09:00" in body  # shown in KST
    ok("check_hold.build_message (ASCII subject, Korean body, KST, max 10 listed)")

    db.delete_photo_record(key)

    # an old DB file without file_hash / notified_at gets the new columns
    os.environ["DB_PATH"] = "test_a_infra_old.db"
    try:
        conn = sqlite3.connect("test_a_infra_old.db")
        conn.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL,"
                     " s3_key TEXT NOT NULL UNIQUE, folder TEXT NOT NULL, labels TEXT, size INTEGER NOT NULL,"
                     " uploaded_at TEXT NOT NULL, last_viewed TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'done')")
        conn.commit()
        conn.close()
        db.init_db()
        with db._connect() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(photos)")}
        assert {"file_hash", "notified_at", "category"} <= cols
    finally:
        os.environ["DB_PATH"] = TEST_DB
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists("test_a_infra_old.db" + suffix):
                os.remove("test_a_infra_old.db" + suffix)
    ok("init_db adds new columns to an old DB file")


def test_users() -> tuple[int, int]:
    os.environ["MAX_USERS"] = "2"
    assert db.count_users() == 0 and db.signup_problem("Cheolu_1", "password-1234") is None
    u1 = db.create_user("  Cheolu_1 ", "password-1234")
    assert u1 == db.DEFAULT_USER_ID  # first account owns the photos saved before login
    for name, password, reason in (("ab", "password-1234", "username"),        # too short
                                   ("한글이름", "password-1234", "username"),   # letters/digits/_ only
                                   ("valid_name", "short", "password"),
                                   ("CHEOLU_1", "password-1234", "taken")):    # case ignored
        assert db.signup_problem(name, password) == reason
        assert db.create_user(name, password) is None
    assert db.count_users() == 1
    with db._connect() as conn:
        stored = conn.execute("SELECT password_hash FROM users WHERE id = ?", (u1,)).fetchone()[0]
    assert "password-1234" not in stored and stored.startswith(("scrypt:", "pbkdf2:"))
    ok("create_user / signup_problem (rules, taken name -> None, password stored only as a hash)")

    user = db.check_login("cheolu_1", "password-1234")
    assert user == db.get_user(u1) and user["username"] == "Cheolu_1"
    assert set(user) == {"id", "username", "created_at"}  # the hash never leaves db.py
    assert db.check_login("cheolu_1", "wrong-password") is None
    assert db.check_login("nobody", "password-1234") is None and db.get_user(999) is None
    ok("check_login / get_user (wrong password and unknown user both give None)")

    u2 = db.create_user("friend", "password-5678")
    assert u2 != u1 and db.count_users() == 2
    assert db.signup_problem("third_user", "password-9999") == "full"
    assert db.create_user("third_user", "password-9999") is None and db.count_users() == 2
    os.environ["MAX_USERS"] = ""
    assert db.signup_problem("third_user", "password-9999") is None and db.max_users() == 50
    ok("MAX_USERS closes sign-up (reason 'full', default 50)")
    return u1, u2


def test_owners(u1: int, u2: int) -> None:
    # test_db left two keep photos saved without user_id -> they belong to user 1
    a = db.save_photo_record("mine.jpg", "keep/2026/12/own_a.jpg", "keep", [], 700,
                             file_hash="same-hash", user_id=u1,
                             thumb_key="thumbs/2026/12/own_a.jpg")
    b = db.save_photo_record("yours.jpg", "hold/2026/12/own_b.jpg", "hold", [], 900,
                             file_hash="same-hash", user_id=u2)  # same photo, other user: allowed
    try:
        db.save_photo_record("again.jpg", "keep/2026/12/own_c.jpg", "keep", [], 1,
                             file_hash="same-hash", user_id=u1)
        raise AssertionError("the same user saved the same photo twice")
    except db.sqlite3.IntegrityError:
        pass
    assert db.is_duplicate("same-hash", u1)["id"] == a and db.is_duplicate("same-hash", u2)["id"] == b
    assert db.is_duplicate("same-hash", 999) is None
    ok("duplicate check is per user (two users can keep the same photo)")

    assert len(db.get_photos("keep", u1)) == 3 and db.get_photos("hold", u1) == []
    assert db.get_photos("keep", u2) == [] and [p["id"] for p in db.get_photos("hold", u2)] == [b]
    assert len(db.get_photos("keep")) == 3  # no user_id = everyone, as before
    assert db.get_saved_size(u1) == 1500 and db.get_saved_size(u2) == 900 and db.get_saved_size() == 2400
    assert db.get_photo(a, u1)["thumb_key"] == "thumbs/2026/12/own_a.jpg"
    assert db.get_photo(a, u2) is None and db.get_photo(b, u1) is None  # not yours = not found
    assert db.get_photo(b)["user_id"] == u2 and db.get_photo(b)["thumb_key"] is None
    _set_last_viewed("hold/2026/12/own_b.jpg", "2026-01-01T00:00:00+00:00")
    assert len(db.get_old_hold_photos(user_id=u2)) == 1 and db.get_old_hold_photos(user_id=u1) == []
    ok("get_photos / get_saved_size / get_photo / get_old_hold_photos only show the user's own")

    os.environ["STORAGE_LIMIT_MB"] = "0.001"  # 1048 bytes
    usage = db.get_usage(u1)
    assert (usage["keep_count"], usage["hold_count"], usage["keep"], usage["hold"]) == (3, 0, 1500, 0)
    assert (usage["total"], usage["limit"], usage["left"], usage["over"]) == (1500, 1048, 0, True)
    assert usage["keep_cold"] == 0  # nothing is 90 days old yet
    other = db.get_usage(u2)
    assert (other["total"], other["left"], other["over"]) == (900, 148, False)  # hold counts too
    os.environ["KEEP_DEMO_MINUTES"] = "3"
    with db._connect() as conn:  # an old upload alone does not make a photo cold ...
        conn.execute("UPDATE photos SET uploaded_at = ? WHERE id = ?", (db._hold_cutoff(0.01), a))
    assert db.get_usage(u1)["keep_cold"] == 0
    with db._connect() as conn:  # ... what counts is when it entered keep
        conn.execute("UPDATE photos SET kept_at = ? WHERE id = ?", (db._hold_cutoff(0.01), a))
    assert db.get_usage(u1)["keep_cold"] == 700  # in keep longer than keep_period() -> Glacier IR
    os.environ["KEEP_DEMO_MINUTES"] = ""
    os.environ["STORAGE_LIMIT_MB"] = ""
    assert db.get_usage(u1)["limit"] == 1024 ** 3 and db.get_usage(u1)["keep_cold"] == 0
    ok("get_usage (keep + hold against STORAGE_LIMIT_MB, over, keep_cold from kept_at, default 1 GB)")

    assert db.get_photo(a)["kept_at"] and db.get_photo(b)["kept_at"] is None  # hold: not counting yet
    db.update_photo_location("hold/2026/12/own_b.jpg", "keep/2026/12/own_b.jpg", "keep")
    moved = db.get_photo(b)
    assert moved["kept_at"] >= moved["uploaded_at"]  # the 90 days start at the move
    db.update_photo_location("keep/2026/12/own_b.jpg", "hold/2026/12/own_b.jpg", "hold")
    assert db.get_photo(b)["kept_at"] is None
    ok("kept_at (set when a photo is saved or moved to keep, cleared when it goes back to hold)")

    assert db.count_uploads_today(u1) == 0 and db.get_uploaded_size(u1) == 0
    assert db.record_upload(u1, 1000, "h1") and db.record_upload(u1, 2000, "h2")
    assert db.record_upload(u1, 1000, "h1") is False  # same photo again: not counted twice
    assert db.record_upload(u2, 1000, "h1")
    assert db.record_upload(u2, 500) and db.record_upload(u2, 500)  # no hash: every call counts
    assert db.get_uploaded_size(u1) == 3000 and db.get_uploaded_size(u2) == 2000
    assert db.get_uploaded_size() == 5000
    assert db.count_uploads(u1) == 2 and db.count_uploads(u2) == 3 and db.count_uploads() == 5
    assert db.count_uploads_today(u1) == 2 and db.count_uploads_today(u2) == 3
    with db._connect() as conn:  # h1 was uploaded two days ago -> not today, still in the total
        conn.execute("UPDATE upload_log SET uploaded_at = ? WHERE user_id = ? AND file_hash = 'h1'",
                     (db._hold_cutoff(2), u1))
    assert db.count_uploads_today(u1) == 1 and db.get_uploaded_size(u1) == 3000
    assert db.daily_upload_limit() == 200
    ok("record_upload / get_uploaded_size / count_uploads / count_uploads_today (KST day, no double count)")

    db.delete_photo_record("keep/2026/12/own_a.jpg")
    db.delete_photo_record("hold/2026/12/own_b.jpg")


def test_trash(u1: int, u2: int) -> None:
    import sqlite3
    import time

    a = db.save_photo_record("t_a.jpg", "keep/2026/12/t_a.jpg", "keep", [{"name": "Food", "confidence": 99.0}],
                             1000, "trash-h1", "food", user_id=u1, thumb_key="thumbs/2026/12/t_a.jpg")
    b = db.save_photo_record("t_b.jpg", "hold/2026/12/t_b.jpg", "hold", [], 2000, "trash-h2", user_id=u1)
    before = db.get_usage(u1)["total"]
    db.move_record_to_trash("keep/2026/12/t_a.jpg", db.TRASH_PREFIX + "keep/2026/12/t_a.jpg")
    assert db.get_photo(a) is None and db.is_duplicate("trash-h1", u1) is None
    assert db.get_usage(u1)["total"] == before - 1000  # the trash is not counted against the limit
    trashed = db.get_trash(u1)
    assert [t["id"] for t in trashed] == [a] and trashed[0]["folder"] == "keep" and trashed[0]["deleted_at"]
    assert trashed[0]["labels"][0]["name"] == "Food" and trashed[0]["thumb_key"]
    assert db.get_trash_photo(a, u2) is None and db.count_trash(u1) == 1 and db.count_trash(u2) == 0
    try:
        db.move_record_to_trash("keep/2026/12/t_a.jpg", "trash/x")
        raise AssertionError("trashing a missing photo did not fail")
    except LookupError:
        pass
    db.restore_record_from_trash(db.TRASH_PREFIX + "keep/2026/12/t_a.jpg", "keep/2026/12/t_a.jpg")
    back = db.get_photo(a, u1)
    assert back["folder"] == "keep" and back["kept_at"] and back["category"] == "food" and db.count_trash() == 0
    ok("trash: move_record_to_trash / get_trash / restore_record_from_trash (same id, own photos only, not in usage)")

    db.move_record_to_trash("hold/2026/12/t_b.jpg", db.TRASH_PREFIX + "hold/2026/12/t_b.jpg")
    again = db.save_photo_record("t_b2.jpg", "hold/2026/12/t_b2.jpg", "hold", [], 2000, "trash-h2", user_id=u1)
    try:
        db.restore_record_from_trash(db.TRASH_PREFIX + "hold/2026/12/t_b.jpg", "hold/2026/12/t_b.jpg")
        raise AssertionError("restore of a photo that was saved again did not fail")
    except sqlite3.IntegrityError:
        assert db.count_trash(u1) == 1 and db.get_photo(b) is None  # nothing changed
    assert db.trash_period_label() == "30일" and db.get_expired_trash() == []
    os.environ["TRASH_DEMO_MINUTES"] = "0.0001"
    time.sleep(1.1)
    assert db.trash_period_label().endswith("분") and [t["id"] for t in db.get_expired_trash()] == [b]
    os.environ["TRASH_DEMO_MINUTES"] = ""
    db.delete_trash_record(db.TRASH_PREFIX + "hold/2026/12/t_b.jpg")
    assert db.count_trash() == 0
    for k in ("keep/2026/12/t_a.jpg", "hold/2026/12/t_b2.jpg"):
        db.delete_photo_record(k)
    assert again and db.get_photo(again) is None
    ok("trash: restore refused when the photo was saved again, trash_period (30일 / demo), get_expired_trash")


def test_upgrade_and_backup() -> None:
    import sqlite3
    from datetime import datetime, timezone

    import backup_db

    # a DB file from before the login feature: no user_id, one hash for the whole table
    old_db = "test_a_infra_v2.db"
    os.environ["DB_PATH"] = old_db
    try:
        conn = sqlite3.connect(old_db)
        conn.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL,"
                     " s3_key TEXT NOT NULL UNIQUE, folder TEXT NOT NULL, labels TEXT, size INTEGER NOT NULL,"
                     " uploaded_at TEXT NOT NULL, last_viewed TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'done',"
                     " file_hash TEXT, notified_at TEXT, category TEXT)")
        conn.execute("CREATE UNIQUE INDEX idx_photos_file_hash ON photos (file_hash)")
        conn.execute("INSERT INTO photos (filename, s3_key, folder, size, uploaded_at, last_viewed, file_hash)"
                     " VALUES ('old.jpg', 'keep/2026/11/old.jpg', 'keep', 123, '2026-11-24T00:00:00+00:00',"
                     " '2026-11-24T00:00:00+00:00', 'old-hash')")
        conn.commit()
        conn.close()
        db.init_db()
        db.init_db()
        old = db.get_photos("keep", db.DEFAULT_USER_ID)
        assert len(old) == 1 and old[0]["filename"] == "old.jpg" and old[0]["thumb_key"] is None
        assert old[0]["kept_at"] == old[0]["uploaded_at"]  # old keep photos: counted from upload
        with db._connect() as c:
            indexes = {r["name"] for r in c.execute("PRAGMA index_list(photos)")}
        assert "idx_photos_user_hash" in indexes and "idx_photos_file_hash" not in indexes
        db.save_photo_record("old.jpg", "keep/2026/12/other.jpg", "keep", [], 123,
                             file_hash="old-hash", user_id=2)  # another user may now save it
        assert db.count_users() == 0  # users / upload_log tables were created
        assert db.get_uploaded_size() == 0
    finally:
        os.environ["DB_PATH"] = TEST_DB
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(old_db + suffix):
                os.remove(old_db + suffix)
    ok("init_db upgrades a pre-login DB (old photos -> user 1, kept_at, per-user duplicate index)")

    night_utc = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)  # = Dec 5, 01:00 KST
    assert backup_db.backup_key(night_utc) == "backups/photos_2026-12-05.db"
    assert backup_db.keep_days() == 7
    with tempfile.TemporaryDirectory() as tmp:
        copy_path = os.path.join(tmp, "copy.db")
        backup_db.make_copy(copy_path)
        conn = sqlite3.connect(copy_path)
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        photos = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        conn.close()
    assert users == db.count_users() == 2 and photos == len(db.get_photos("keep")) + len(db.get_photos("hold"))
    ok("backup_db.make_copy (a complete copy while the DB is in use), KST file name")


def test_aws() -> None:
    import ssl

    import aws_utils
    from botocore.httpsession import get_cert_path
    from PIL import Image

    s3 = aws_utils._s3()
    bucket = aws_utils._bucket()
    created_keys = []

    def exists(key: str) -> bool:
        try:
            s3.head_object(Bucket=bucket, Key=key)
            return True
        except s3.exceptions.ClientError:
            return False

    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "red_test 사진.jpg")
        Image.new("RGB", (64, 64), (255, 0, 0)).save(img_path, "JPEG")
        with open(img_path, "rb") as f:
            original = f.read()

        try:
            key = aws_utils.upload_photo(img_path, "hold")
            created_keys.append(key)
            assert key.startswith("hold/") and key.endswith("_red_test.jpg") and exists(key)
            ok(f"upload_photo -> {key}")

            # python.org macOS builds ship without CA certs; reuse botocore's bundle
            ctx = ssl.create_default_context(cafile=get_cert_path(True))

            def fetch(url: str) -> tuple[bytes, str]:
                with urllib.request.urlopen(url, timeout=10, context=ctx) as resp:
                    return resp.read(), resp.headers.get("Content-Disposition", "")

            thumb_path = os.path.join(tmp, "red_test_thumb.jpg")
            Image.new("RGB", (16, 16), (255, 0, 0)).save(thumb_path, "JPEG")
            with open(thumb_path, "rb") as f:
                thumb = f.read()
            thumb_key = aws_utils.upload_thumbnail(thumb_path, key)
            created_keys.append(thumb_key)
            assert thumb_key == aws_utils.thumb_key_for(key) and thumb_key.startswith("thumbs/")
            assert thumb_key.endswith("_red_test.jpg") and exists(thumb_key)

            db.save_photo_record("red_test 사진.jpg", key, "hold", [], len(original),
                                 thumb_key=thumb_key)
            with db._connect() as conn:
                conn.execute("UPDATE photos SET last_viewed = '2026-01-01T00:00:00+00:00' WHERE s3_key = ?", (key,))
            aws_utils.get_photo_url(key, expires=300, mark_viewed=False)  # list page
            assert db.get_photos("hold")[0]["last_viewed"] == "2026-01-01T00:00:00+00:00"
            ok("get_photo_url(mark_viewed=False) keeps last_viewed")

            photo = db.get_photos("hold")[0]
            assert fetch(aws_utils.get_thumb_url(photo))[0] == thumb
            assert fetch(aws_utils.get_thumb_url({"s3_key": key, "thumb_key": None}))[0] == original
            assert db.get_photos("hold")[0]["last_viewed"] == "2026-01-01T00:00:00+00:00"
            ok(f"upload_thumbnail -> {thumb_key}, get_thumb_url (old photos fall back, not a view)")

            body, disposition = fetch(aws_utils.get_download_url(key, "빨간 사진.HEIC", mark_viewed=False))
            assert body == original and disposition.startswith("attachment;")
            assert "filename*=UTF-8''" + urllib.parse.quote("빨간 사진.jpg") in disposition
            assert db.get_photos("hold")[0]["last_viewed"] == "2026-01-01T00:00:00+00:00"
            ok("get_download_url (saved as a file, Korean name, real extension .jpg)")

            url = aws_utils.get_photo_url(key, expires=300)  # opening one photo
            with urllib.request.urlopen(url, timeout=10, context=ctx) as resp:
                assert resp.read() == original
            assert db.get_photos("hold")[0]["last_viewed"] > "2026-01-01T00:00:00+00:00"
            ok("get_photo_url (download matches, last_viewed updated)")

            new_key = aws_utils.move_photo(key, "keep")
            created_keys.append(new_key)
            assert new_key.startswith("keep/") and exists(new_key) and not exists(key)
            assert any(p["s3_key"] == new_key for p in db.get_photos("keep"))
            assert aws_utils.thumb_key_for(new_key) == thumb_key and exists(thumb_key)
            ok(f"move_photo hold -> keep ({new_key}), thumbnail stays where it is")

            import archive_keep
            from datetime import timedelta
            assert archive_keep.archive_old_keep(timedelta(minutes=10), prefix=new_key) == []  # too new
            # S3 LastModified is rounded up to the next second, so a just-copied object can look
            # ~1 s newer than this machine's clock (seen on EC2). Allow a few seconds of slack.
            just_now = timedelta(seconds=-5)
            assert archive_keep.archive_old_keep(just_now, prefix=new_key) == [new_key]
            assert s3.head_object(Bucket=bucket, Key=new_key)["StorageClass"] == "GLACIER_IR"
            assert archive_keep.archive_old_keep(just_now, prefix=new_key) == []  # already done
            with urllib.request.urlopen(aws_utils.get_photo_url(new_key, expires=300, mark_viewed=False),
                                        timeout=10, context=ctx) as resp:
                assert resp.read() == original  # Glacier IR opens instantly, no restore
            ok("archive_old_keep -> GLACIER_IR (age check, no repeat, still opens instantly)")

            aws_utils.delete_photo(new_key)
            db.delete_photo_record(new_key)
            assert not exists(new_key) and not exists(thumb_key)
            ok("delete_photo (photo + thumbnail) + delete_photo_record")

            many = {}  # photo id -> hold key; three photos of user 1, one of user 2
            for owner in (1, 1, 1, 2):
                k = aws_utils.upload_photo(img_path, "hold")
                created_keys += [k, "keep/" + k.split("/", 1)[1]]
                many[db.save_photo_record("many.jpg", k, "hold", [], len(original), user_id=owner)] = k
            ids = list(many)
            result = aws_utils.move_photos(ids + [ids[0]], "keep", 1)  # the same id twice
            assert result == {"moved": ids[:3], "skipped": [ids[3]], "failed": []}
            for photo_id in ids[:3]:
                moved = db.get_photo(photo_id, 1)
                assert moved["folder"] == "keep" and moved["kept_at"]
                assert exists(moved["s3_key"]) and not exists(many[photo_id])
            assert db.get_photo(ids[3])["s3_key"] == many[ids[3]] and exists(many[ids[3]])
            assert aws_utils.move_photos(ids[:3], "hold", 1)["moved"] == ids[:3]
            assert all(exists(k) for k in many.values())
            for photo_id in ids:
                k = db.get_photo(photo_id)["s3_key"]
                aws_utils.delete_photo(k)
                db.delete_photo_record(k)
            ok("move_photos (3 photos at once hold -> keep -> hold, another user's photo skipped)")

            import time

            bin_keys = {}  # photo id -> key; two photos of user 1, one of user 2, the first with a thumbnail
            for owner in (1, 1, 2):
                k = aws_utils.upload_photo(img_path, "keep")
                created_keys += [k, db.TRASH_PREFIX + k]
                t = None
                if not bin_keys:
                    t = aws_utils.upload_thumbnail(img_path, k)
                    created_keys.append(t)
                bin_keys[db.save_photo_record("bin.jpg", k, "keep", [], len(original),
                                              user_id=owner, thumb_key=t)] = k
            b1, b2, b3 = bin_keys
            out = aws_utils.trash_photos([b1, b2, b3, b1], 1)
            assert out == {"trashed": [b1, b2], "skipped": [b3], "failed": []}
            assert not exists(bin_keys[b1]) and exists(db.TRASH_PREFIX + bin_keys[b1])
            assert exists(aws_utils.thumb_key_for(bin_keys[b1]))  # the thumbnail stays for the trash screen
            assert db.get_photo(b1) is None and db.count_trash(1) == 2 and exists(bin_keys[b3])
            with urllib.request.urlopen(aws_utils.get_thumb_url(db.get_trash_photo(b2, 1)), context=ctx) as r:
                assert r.read() == original  # no thumbnail -> the trashed original is shown
            assert aws_utils.restore_photos([b1, b3], 1) == {
                "restored": [b1], "duplicate": [], "skipped": [b3], "failed": []}
            assert exists(bin_keys[b1]) and not exists(db.TRASH_PREFIX + bin_keys[b1])
            assert db.get_photo(b1, 1)["s3_key"] == bin_keys[b1]
            assert aws_utils.trash_photos([b1], 1)["trashed"] == [b1]
            assert aws_utils.purge_photos([b1, b3], 1) == {"purged": [b1], "skipped": [b3], "failed": []}
            assert not exists(db.TRASH_PREFIX + bin_keys[b1]) and not exists(aws_utils.thumb_key_for(bin_keys[b1]))
            os.environ["TRASH_DEMO_MINUTES"] = "0.0001"
            time.sleep(1.1)
            assert aws_utils.purge_expired_trash() == {"purged": [b2], "failed": []}
            os.environ["TRASH_DEMO_MINUTES"] = ""
            assert db.count_trash() == 0 and not exists(db.TRASH_PREFIX + bin_keys[b2])
            aws_utils.delete_photo(bin_keys[b3])
            db.delete_photo_record(bin_keys[b3])
            ok("trash on S3: trash_photos -> restore_photos -> purge_photos / purge_expired_trash (thumbnail kept until purge)")

            import sqlite3
            import time

            import backup_db
            test_prefix = "backups_test/"  # never touches the real backups/
            stale_key = test_prefix + "photos_2000-01-01.db"
            created_keys.append(stale_key)
            s3.put_object(Bucket=bucket, Key=stale_key, Body=b"old backup")
            time.sleep(2)  # S3 times have 1 s resolution; the real backup must be newer
            backup_key = backup_db.upload_backup(prefix=test_prefix)
            created_keys.append(backup_key)
            assert [b["key"] for b in backup_db.list_backups(test_prefix)] == [backup_key, stale_key]
            assert backup_db.delete_old_backups(timedelta(days=7), prefix=test_prefix) == []
            assert backup_db.delete_old_backups(timedelta(seconds=-5), prefix=test_prefix) == [stale_key]
            assert exists(backup_key) and not exists(stale_key)  # the newest is always kept
            restored = backup_db.download_backup(backup_key, os.path.join(tmp, "restored.db"))
            conn = sqlite3.connect(restored)
            assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == db.count_users()
            conn.close()
            try:
                backup_db.download_backup(backup_key, restored)
                raise AssertionError("download overwrote an existing file")
            except FileExistsError:
                pass
            ok(f"backup_db: upload -> {backup_key}, old ones deleted, download restores the DB")
        finally:
            for k in created_keys:
                s3.delete_object(Bucket=bucket, Key=k)  # no-op if already deleted


def main() -> None:
    db_only = "--db-only" in sys.argv
    remove_test_db()
    try:
        test_db()
        test_hold_alert()
        u1, u2 = test_users()
        test_owners(u1, u2)
        test_trash(u1, u2)
        test_upgrade_and_backup()
        if db_only:
            print("\nDB tests passed (S3 skipped: --db-only)")
        else:
            test_aws()
            print("\nAll tests passed")
    finally:
        remove_test_db()


if __name__ == "__main__":
    main()

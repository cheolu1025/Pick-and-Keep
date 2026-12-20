"""Tests for A's screens: login (auth.py), bulk move and download (photo_actions.py).

Usage (project root, venv active):
    python3 test_a_web.py

No AWS needed: S3 is replaced by a stand-in, and a separate DB file
(test_a_web.db) is used and deleted afterwards. photos.db is not touched.
"""

import os
import sys

TEST_DB = "test_a_web.db"
os.environ["DB_PATH"] = TEST_DB
os.environ["USE_SQS"] = "false"
for _name in ("STORAGE_LIMIT_MB", "DAILY_UPLOAD_LIMIT", "MAX_USERS"):
    os.environ[_name] = ""  # ignore local .env values during the test
os.environ.setdefault("S3_BUCKET_NAME", "test-bucket-not-used")


def _remove_db() -> None:
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(TEST_DB + suffix):
            os.remove(TEST_DB + suffix)


_remove_db()

import app as app_module  # noqa: E402  (must come after DB_PATH is set)
import auth  # noqa: E402
import aws_utils  # noqa: E402
import db  # noqa: E402
import photo_actions  # noqa: E402

app = app_module.app
if "auth" not in app.blueprints:           # until app.py itself calls these
    auth.init_app(app)
if "photo_actions" not in app.blueprints:
    app.register_blueprint(photo_actions.bp)

PAGE = {"Accept": "text/html"}  # what a browser sends when you open a page
PASSWORD = "password-1234"


def ok(message: str) -> None:
    print(f"[OK] {message}")


def text(response) -> str:
    return response.get_data(as_text=True)


def signup(client, username: str, password: str = PASSWORD, password2: str | None = None):
    return client.post("/signup", data={"username": username, "password": password,
                                        "password2": password if password2 is None else password2})


def login(client, username: str, password: str = PASSWORD, next_url: str | None = None):
    data = {"username": username, "password": password}
    if next_url is not None:
        data["next"] = next_url
    return client.post("/login", data=data)


def test_login_required() -> None:
    c = app.test_client()
    for path in ("/", "/keep", "/hold", "/stats", "/photo/1", "/no-such-page"):
        r = c.get(path, headers=PAGE)
        assert r.status_code == 302 and r.headers["Location"].startswith("/login?next="), path
    assert c.get("/keep?x=1", headers=PAGE).headers["Location"] == "/login?next=/keep?x%3D1"
    # requests sent by a script get an error instead of a login page
    assert c.get("/batch/abc/status").status_code == 401
    r = c.post("/batch")
    assert r.status_code == 401 and r.get_json()["error"] == "login_required"
    assert c.post("/photos/move", data={"ids": "1", "to": "keep"}).status_code == 401
    assert c.get("/static/style.css").status_code == 200
    assert c.get("/login", headers=PAGE).status_code == 200
    assert c.get("/signup", headers=PAGE).status_code == 200
    # the information pages are open, so the privacy policy can be read before signing up
    for path in ("/about", "/faq", "/privacy"):
        assert c.get(path, headers=PAGE).status_code == 200, path
    assert 'href="/privacy"' in text(c.get("/signup", headers=PAGE))
    ok("every screen needs a login (pages -> /login?next=..., scripts -> 401), "
       "except static files and the information pages (about, faq, privacy)")


def test_signup_and_login() -> tuple[int, int]:
    c = app.test_client()
    for name, pw, pw2, expected in (("ab", PASSWORD, None, "3~20자"),
                                    ("good_name", "short", None, "자 이상"),
                                    ("good_name", PASSWORD, "different-pass", "서로 달라요")):
        r = signup(c, name, pw, pw2)
        assert r.status_code == 400 and expected in text(r), (name, text(r)[:200])
    assert db.count_users() == 0
    r = signup(c, "cheolu")
    assert r.status_code == 302 and r.headers["Location"] == "/"
    u1 = db.check_login("cheolu", PASSWORD)["id"]
    with c.session_transaction() as s:
        assert s["user_id"] == u1 and "password" not in str(dict(s))
    r = c.get("/", headers=PAGE)
    assert r.status_code == 200 and "가입됐어요" in text(r)
    assert c.get("/login", headers=PAGE).status_code == 302  # already logged in
    ok("signup (rules, password typed twice) logs the new user in")

    r = c.post("/logout")
    assert r.status_code == 302 and r.headers["Location"] == "/login"
    assert c.get("/keep", headers=PAGE).status_code == 302
    r = signup(c, "CHEOLU")
    assert r.status_code == 400 and "이미 있는" in text(r)
    for name, pw in (("cheolu", "wrong-password"), ("nobody", PASSWORD)):
        r = login(c, name, pw)
        assert r.status_code == 401 and "맞지 않아요" in text(r)  # same message for both
    assert login(c, "cheolu", next_url="/keep").headers["Location"] == "/keep"
    c.post("/logout")
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example"):
        assert login(c, "cheolu", next_url=bad).headers["Location"] == "/"  # never to another site
        c.post("/logout")
    ok("logout / login (wrong password and unknown id look the same, next= stays on this site)")

    c2 = app.test_client()
    signup(c2, "friend")
    u2 = db.check_login("friend", PASSWORD)["id"]
    with db._connect() as conn:  # the account disappears (e.g. the DB was reset)
        conn.execute("DELETE FROM users WHERE id = ?", (u2,))
    assert c2.get("/keep", headers=PAGE).status_code == 302
    with c2.session_transaction() as s:
        assert "user_id" not in s
    u2 = db.create_user("friend", PASSWORD)

    os.environ["MAX_USERS"] = "2"
    c3 = app.test_client()
    assert "마감" in text(c3.get("/signup", headers=PAGE))
    signup(c3, "third_user")
    assert db.count_users() == 2
    os.environ["MAX_USERS"] = ""
    ok("a session of a deleted account is logged out, MAX_USERS closes the sign-up screen")
    return u1, u2


def test_photo_actions(u1: int, u2: int) -> None:
    # stand-ins for S3: a move only changes the DB, a download address is a fixed string
    real_move, real_url = aws_utils.move_photo, aws_utils.get_download_url

    def fake_move(s3_key: str, to_folder: str) -> str:
        if "broken" in s3_key:
            raise RuntimeError("S3 error (test)")
        new_key = to_folder + "/" + s3_key.split("/", 1)[1]
        db.update_photo_location(s3_key, new_key, to_folder)
        return new_key

    aws_utils.move_photo = fake_move
    aws_utils.get_download_url = lambda key, name, **kw: f"https://s3.example/{key}?name={name}"
    try:
        mine = [db.save_photo_record(f"m{i}.jpg", f"keep/2026/12/m{i}.jpg", "keep", [], 100,
                                     user_id=u1) for i in range(3)]
        broken = db.save_photo_record("b.jpg", "keep/2026/12/broken.jpg", "keep", [], 100, user_id=u1)
        theirs = db.save_photo_record("t.jpg", "keep/2026/12/t.jpg", "keep", [], 100, user_id=u2)
        with db._connect() as conn:  # viewed long ago: must not count against it after the move
            conn.execute("UPDATE photos SET last_viewed = '2026-01-01T00:00:00+00:00'")

        c = app.test_client()
        login(c, "cheolu")
        r = c.post("/photos/move", data={"ids": [mine[0], mine[1], mine[1], theirs, broken, 9999],
                                         "to": "hold", "back": "/keep"})
        assert r.status_code == 302 and r.headers["Location"] == "/keep"
        assert sorted(p["id"] for p in db.get_photos("hold", u1)) == mine[:2]
        assert db.get_photo(theirs)["folder"] == "keep"   # someone else's photo is not moved
        assert db.get_photo(broken)["folder"] == "keep"   # one failure does not stop the rest
        moved = db.get_photo(mine[0])
        assert moved["kept_at"] is None and moved["last_viewed"] > "2026-12"  # hold period restarts
        assert db.get_old_hold_photos(user_id=u1) == []
        page = text(c.get("/hold", headers=PAGE))
        assert "2장을 보류함으로 옮겼어요" in page and "1장은 옮기지 못했어요" in page
        ok("bulk move: only my photos, a failure does not stop the others, hold period restarts")

        r = c.post("/photos/move", data={"ids": mine[:2], "to": "keep", "back": "//evil.example"})
        assert r.headers["Location"] == "/hold" and db.get_photo(mine[0])["kept_at"]
        assert c.post("/photos/move", data={"ids": mine, "to": "trash"}).status_code == 400
        assert c.post("/photos/move", data={"ids": "abc", "to": "hold"}).status_code == 400
        assert c.post("/photos/move", data={"to": "hold"}).status_code == 302  # nothing checked
        result = aws_utils.move_photos(mine, "keep", u1)
        assert result == {"moved": [], "skipped": mine, "failed": []}  # already there
        ok("bulk move back to keep, bad input refused, already-there photos skipped")

        r = c.get(f"/photo/{mine[0]}/download")
        assert r.status_code == 302 and r.headers["Location"].startswith("https://s3.example/keep/")
        assert c.get(f"/photo/{theirs}/download").status_code == 404
        assert c.get("/photo/9999/download").status_code == 404
        ok("download: my photo -> S3 address, someone else's photo looks like 'not found'")
    finally:
        aws_utils.move_photo, aws_utils.get_download_url = real_move, real_url


def test_trash_and_folders(u1: int, u2: int) -> None:
    # stand-ins for S3: only the DB half of trash / restore / purge
    real = aws_utils.trash_photo, aws_utils.restore_photo, aws_utils.purge_photo

    def fake_trash(s3_key: str) -> str:
        db.move_record_to_trash(s3_key, db.TRASH_PREFIX + s3_key)
        return db.TRASH_PREFIX + s3_key

    def fake_restore(trash_key: str) -> str:
        db.restore_record_from_trash(trash_key, trash_key[len(db.TRASH_PREFIX):])
        return trash_key[len(db.TRASH_PREFIX):]

    aws_utils.trash_photo, aws_utils.restore_photo = fake_trash, fake_restore
    aws_utils.purge_photo = lambda trashed: db.delete_trash_record(trashed["s3_key"])
    try:
        food = [db.save_photo_record(f"f{i}.jpg", f"keep/2026/12/f{i}.jpg", "keep", [], 100, f"fh{i}",
                                     "food", user_id=u1) for i in range(3)]
        dog = db.save_photo_record("d.jpg", "keep/2026/12/d.jpg", "keep", [], 100, "dh", "dog", user_id=u1)
        theirs = db.save_photo_record("x.jpg", "keep/2026/12/x.jpg", "keep", [], 100, "xh", "food", user_id=u2)

        c = app.test_client()
        login(c, "cheolu")
        folders = text(c.get("/keep", headers=PAGE))
        assert 'href="/keep?group=food"' in folders and 'href="/keep?group=dog"' in folders
        assert 'class="pick"' not in folders                       # folders first, photos inside
        inside = text(c.get("/keep?group=food", headers=PAGE))
        assert inside.count('class="pick"') == 3 and "d.jpg" not in inside and "휴지통으로" in inside
        assert 'class="pick-group"' in text(c.get("/keep?group=all", headers=PAGE))
        assert c.get("/keep?group=city", headers=PAGE).headers["Location"] == "/keep"  # empty group
        ok("vault folders: groups as folders, one group inside, all photos with per-group select")

        r = c.post("/photos/delete", data={"ids": [food[0], food[1], food[1], theirs, 9999],
                                           "back": "/keep?group=food"})
        assert r.status_code == 302 and r.headers["Location"] == "/keep?group=food"
        assert db.count_trash(u1) == 2 and db.get_photo(theirs) is not None and db.count_trash(u2) == 0
        assert "2장을 휴지통으로 옮겼어요" in text(c.get("/keep?group=food", headers=PAGE))
        page = text(c.get("/trash", headers=PAGE))
        assert "f0.jpg" in page and "f1.jpg" in page and "f2.jpg" not in page and "되살리기" in page
        r = c.post(f"/photo/{dog}/delete", data={"back": "/keep"})    # the single delete button
        assert r.headers["Location"] == "/keep" and db.get_photo(dog) is None and db.count_trash(u1) == 3
        ok("delete = move to the trash (many at once or one), only my photos, shown on /trash")

        other = app.test_client()
        login(other, "chaemin")
        assert "f0.jpg" not in text(other.get("/trash", headers=PAGE))
        other.post("/trash/restore", data={"ids": [food[0]]})
        other.post("/trash/delete", data={"ids": [food[0]]})
        assert db.count_trash(u1) == 3                                 # someone else cannot touch it
        c.post("/trash/restore", data={"ids": [food[0], dog]})
        assert db.get_photo(food[0], u1)["folder"] == "keep" and db.get_photo(dog, u1) is not None
        c.post("/trash/delete", data={"ids": [food[1]]})
        assert db.count_trash(u1) == 0 and db.get_photo(food[1]) is None
        assert "휴지통이 비어 있어요" in text(c.get("/trash", headers=PAGE))
        assert c.post("/trash/restore", data={"ids": "abc"}).status_code == 400
        anon = app.test_client()
        assert anon.post("/photos/delete", data={"ids": [food[2]]}).status_code == 401
        assert anon.get("/trash", headers=PAGE).headers["Location"].startswith("/login")
        ok("trash: restore to where it was, delete for good, other users and visitors kept out")
    finally:
        aws_utils.trash_photo, aws_utils.restore_photo, aws_utils.purge_photo = real


def test_cookie_secure() -> None:
    from flask import Flask

    def cookie_secure(value: str | None) -> bool:
        """What auth.init_app() decides for a new app when .env has COOKIE_SECURE=value."""
        if value is None:
            os.environ.pop("COOKIE_SECURE", None)
        else:
            os.environ["COOKIE_SECURE"] = value
        mini = Flask("cookie_test")
        auth.init_app(mini)
        return bool(mini.config["SESSION_COOKIE_SECURE"])

    before = os.environ.get("COOKIE_SECURE")
    try:
        assert [cookie_secure(v) for v in (None, "", "false", "true", " TRUE ")] == \
            [False, False, False, True, True]
    finally:
        os.environ.pop("COOKIE_SECURE", None)
        if before is not None:
            os.environ["COOKIE_SECURE"] = before

    # what the browser is told at login, without and with the setting
    old = app.config["SESSION_COOKIE_SECURE"]
    try:
        for secure in (False, True):
            app.config["SESSION_COOKIE_SECURE"] = secure
            r = login(app.test_client(), "cheolu")
            cookie = r.headers["Set-Cookie"]
            assert r.status_code == 302 and ("Secure" in cookie) == secure, cookie
            assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    finally:
        app.config["SESSION_COOKIE_SECURE"] = old
    ok("COOKIE_SECURE=true: the login cookie is sent only over HTTPS (off by default)")


def main() -> int:
    try:
        db.init_db()
        test_login_required()
        u1, u2 = test_signup_and_login()
        test_photo_actions(u1, u2)
        test_trash_and_folders(u1, u2)
        test_cookie_secure()
    finally:
        _remove_db()
    print("\nAll web tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

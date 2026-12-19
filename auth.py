"""Sign-up, login, logout screens (owner: A).

How it plugs into the app (app.py):
    import auth
    auth.init_app(app)

After that every screen needs a login. A visitor who is not logged in is sent
to /login and comes back to the page they asked for. Other code asks who is
logged in with auth.current_user_id(), and templates can use `current_user`
({"id", "username", "created_at"} or None).

What is stored in the browser: only the user's id, inside Flask's signed
session cookie (the visitor cannot change it without FLASK_SECRET_KEY).
The password is checked by db.check_login() and never kept anywhere.
"""

import os
from datetime import timedelta

from flask import (Blueprint, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

import db

bp = Blueprint("auth", __name__)

# screens that work without a login. about / faq / privacy (routes in app.py) are the
# service's information pages: the privacy policy has to be readable before signing up.
OPEN_ENDPOINTS = {"auth.login", "auth.signup", "auth.logout", "static",
                  "about", "faq", "privacy"}
STAY_LOGGED_IN = timedelta(days=14)

SIGNUP_MESSAGES = {
    "full": "지금은 가입이 마감됐어요.",
    "username": "아이디는 영문, 숫자, 밑줄(_)로 3~20자여야 해요.",
    "password": f"비밀번호는 {db.MIN_PASSWORD_LEN}자 이상이어야 해요.",
    "taken": "이미 있는 아이디예요.",
    "mismatch": "비밀번호 두 개가 서로 달라요.",
}


def current_user_id() -> int | None:
    """Id of the logged-in user, or None. Pass it to A's functions as user_id."""
    user = getattr(g, "user", None)
    return user["id"] if user else None


def _safe_next(target: str | None) -> str:
    """Only allow going back to a page of this site (never to another site)."""
    if target and target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return url_for("index")


def _log_in(user_id: int) -> None:
    session.clear()  # start from an empty session, so an old one cannot be reused
    session["user_id"] = user_id
    session.permanent = True  # stay logged in for STAY_LOGGED_IN, also after closing the browser


def _require_login():
    """Runs before every request: find out who is logged in, stop everyone else."""
    user_id = session.get("user_id")
    g.user = db.get_user(user_id) if user_id is not None else None
    if g.user is None and user_id is not None:
        session.pop("user_id", None)  # the account no longer exists (e.g. the DB was reset)
    if g.user or request.endpoint in OPEN_ENDPOINTS:
        return None
    if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
        return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
    # requests sent by a script (photo upload, status check) get an error, not a login page
    return jsonify(error="login_required", message="로그인이 필요해요."), 401


def init_app(app) -> None:
    """Add the login screens to the Flask app and require a login everywhere."""
    if app.config.get("SESSION_COOKIE_SAMESITE") is None:
        # other sites cannot make a logged-in browser send a form to this site
        app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    if os.environ.get("COOKIE_SECURE", "").strip().lower() == "true":
        # the server has HTTPS (deploy/setup_https.sh sets this in .env):
        # the browser sends the login cookie only over an encrypted connection
        app.config["SESSION_COOKIE_SECURE"] = True
    app.permanent_session_lifetime = STAY_LOGGED_IN
    app.register_blueprint(bp)
    app.before_request(_require_login)
    app.context_processor(lambda: {"current_user": getattr(g, "user", None)})


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("index"))
    next_url = _safe_next(request.values.get("next"))
    error, username = None, ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        user = db.check_login(username, request.form.get("password", ""))
        if user:
            _log_in(user["id"])
            return redirect(next_url)
        # the same message for "no such id" and "wrong password", on purpose
        error = "아이디나 비밀번호가 맞지 않아요."
    return render_template("login.html", error=error, username=username, next_url=next_url,
                           signup_open=db.count_users() < db.max_users()), (401 if error else 200)


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    if g.user:
        return redirect(url_for("index"))
    closed = db.count_users() >= db.max_users()
    error, username = None, ""
    if request.method == "POST" and not closed:
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        problem = db.signup_problem(username, password)
        if not problem and password != request.form.get("password2", ""):
            problem = "mismatch"
        if not problem:
            user_id = db.create_user(username, password)
            if user_id:
                _log_in(user_id)
                flash(f"{username}님, 가입됐어요. 사진을 올려 보세요.")
                return redirect(url_for("index"))
            problem = db.signup_problem(username, password) or "taken"  # someone was faster
        error = SIGNUP_MESSAGES[problem]
    return render_template("signup.html", error=error, username=username, closed=closed,
                           min_password=db.MIN_PASSWORD_LEN), (400 if error else 200)


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("로그아웃했어요.")
    return redirect(url_for("auth.login"))

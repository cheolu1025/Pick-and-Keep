"""Photo actions added by A: move or delete many photos at once, the trash, download.

How it plugs into the app (app.py):
    import photo_actions
    app.register_blueprint(photo_actions.bp)

Both screens need a login (auth.py) and only touch the logged-in user's photos.
"""

from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request

import auth
import aws_utils
import db

bp = Blueprint("photo_actions", __name__)

FOLDER_NAME = {"keep": "평생 보관함", "hold": "보류함"}
MAX_PER_MOVE = 500  # photos moved by one request
KST = timezone(timedelta(hours=9))


@bp.app_context_processor
def _trash_words():
    """Every template can say how long the trash keeps photos: {{ trash_period }}."""
    return {"trash_period": db.trash_period_label()}


def _checked_ids() -> list[int]:
    """The photo ids of the checked boxes (form field "ids", many)."""
    try:
        return [int(v) for v in request.form.getlist("ids")]
    except ValueError:
        abort(400)


def _safe_back(target: str | None, default: str) -> str:
    if target and target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return default


@bp.route("/photos/move", methods=["POST"])
def move_many():
    """Move the checked photos (form field "ids", many) to the folder in "to"."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    to_folder = request.form.get("to", "")
    if to_folder not in FOLDER_NAME:
        abort(400)
    try:
        photo_ids = [int(v) for v in request.form.getlist("ids")]
    except ValueError:
        abort(400)
    back = _safe_back(request.form.get("back"), "/" + ("hold" if to_folder == "keep" else "keep"))
    if not photo_ids:
        flash("옮길 사진을 먼저 골라 주세요.")
        return redirect(back)
    if len(photo_ids) > MAX_PER_MOVE:
        flash(f"한 번에 {MAX_PER_MOVE}장까지 옮길 수 있어요.")
        return redirect(back)

    result = aws_utils.move_photos(photo_ids, to_folder, user_id)
    message = f"{len(result['moved'])}장을 {FOLDER_NAME[to_folder]}으로 옮겼어요."
    if result["failed"]:
        message += f" {len(result['failed'])}장은 옮기지 못했어요. 다시 시도해 주세요."
    flash(message)
    return redirect(back)


@bp.route("/photos/delete", methods=["POST"])
def trash_many():
    """Move the checked photos to the trash (they can be restored until it is emptied)."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    photo_ids = _checked_ids()
    back = _safe_back(request.form.get("back"), "/keep")
    if not photo_ids:
        flash("지울 사진을 먼저 골라 주세요.")
        return redirect(back)
    if len(photo_ids) > MAX_PER_MOVE:
        flash(f"한 번에 {MAX_PER_MOVE}장까지 지울 수 있어요.")
        return redirect(back)

    result = aws_utils.trash_photos(photo_ids, user_id)
    message = (f"{len(result['trashed'])}장을 휴지통으로 옮겼어요. "
               f"{db.trash_period_label()} 뒤에 완전히 지워져요.")
    if result["failed"]:
        message += f" {len(result['failed'])}장은 옮기지 못했어요. 다시 시도해 주세요."
    flash(message)
    return redirect(back)


def _days_left(deleted_at: str) -> str:
    """'29일 뒤 완전히 삭제' / '3분 뒤 완전히 삭제' / '곧 완전히 삭제'."""
    left = datetime.fromisoformat(deleted_at) + db.trash_period() - datetime.now(timezone.utc)
    seconds = left.total_seconds()
    if seconds <= 0:
        return "곧 완전히 삭제"
    if db.trash_period() < timedelta(days=1):
        return f"{max(1, round(seconds / 60))}분 뒤 완전히 삭제"
    return f"{max(1, left.days + (1 if left.seconds else 0))}일 뒤 완전히 삭제"


@bp.route("/trash")
def trash_view():
    """The trash: deleted photos, newest first, with restore / delete for good."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    photos = db.get_trash(user_id)
    for p in photos:
        p["url"] = aws_utils.get_thumb_url(p)  # list image only: opening the trash is not "viewing"
        p["from_name"] = FOLDER_NAME.get(p["folder"], p["folder"])
        p["deleted"] = datetime.fromisoformat(p["deleted_at"]).astimezone(KST).strftime("%Y.%m.%d")
        p["left"] = _days_left(p["deleted_at"])
    return render_template("trash.html", photos=photos, period=db.trash_period_label(),
                           total_size=sum(p["size"] or 0 for p in photos))


@bp.route("/trash/restore", methods=["POST"])
def trash_restore():
    """Bring the checked photos back to the folder they were in."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    photo_ids = _checked_ids()
    if not photo_ids:
        flash("되살릴 사진을 먼저 골라 주세요.")
        return redirect("/trash")
    result = aws_utils.restore_photos(photo_ids[:MAX_PER_MOVE], user_id)
    message = f"{len(result['restored'])}장을 원래 보관함으로 되살렸어요."
    if result["duplicate"]:
        message += f" {len(result['duplicate'])}장은 같은 사진이 이미 보관함에 있어서 그대로 뒀어요."
    if result["failed"]:
        message += f" {len(result['failed'])}장은 되살리지 못했어요. 다시 시도해 주세요."
    flash(message)
    return redirect("/trash")


@bp.route("/trash/delete", methods=["POST"])
def trash_purge():
    """Delete the checked photos for good (this cannot be undone)."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    photo_ids = _checked_ids()
    if not photo_ids:
        flash("완전히 지울 사진을 먼저 골라 주세요.")
        return redirect("/trash")
    result = aws_utils.purge_photos(photo_ids[:MAX_PER_MOVE], user_id)
    message = f"{len(result['purged'])}장을 완전히 지웠어요."
    if result["failed"]:
        message += f" {len(result['failed'])}장은 지우지 못했어요. 다시 시도해 주세요."
    flash(message)
    return redirect("/trash")


@bp.route("/photo/<int:photo_id>/download")
def download(photo_id: int):
    """Send the browser to a 5-minute S3 address that saves the original file."""
    user_id = auth.current_user_id()
    if user_id is None:
        abort(401)
    photo = db.get_photo(photo_id, user_id)
    if photo is None:
        abort(404)  # also for someone else's photo: "not yours" looks like "not found"
    return redirect(aws_utils.get_download_url(photo["s3_key"], photo["filename"]))

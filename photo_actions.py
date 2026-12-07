"""Photo actions added by A: move many photos at once, download the original.

How it plugs into the app (app.py):
    import photo_actions
    app.register_blueprint(photo_actions.bp)

Both screens need a login (auth.py) and only touch the logged-in user's photos.
"""

from flask import Blueprint, abort, flash, redirect, request

import auth
import aws_utils
import db

bp = Blueprint("photo_actions", __name__)

FOLDER_NAME = {"keep": "평생 보관함", "hold": "보류함"}
MAX_PER_MOVE = 500  # photos moved by one request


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

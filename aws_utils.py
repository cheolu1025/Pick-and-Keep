"""S3 helpers for Pick & Keep (owner: A).

No credentials in code: locally boto3 reads ~/.aws/credentials,
on EC2 it uses the LabInstanceProfile IAM role.
"""

import mimetypes
import os
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote

import boto3
from botocore.config import Config
from dotenv import load_dotenv

import db

load_dotenv()

_s3_client = None
MOVE_WORKERS = 8  # photos moved at the same time by move_photos()


# ---------- internal helpers ----------

def _bucket() -> str:
    name = os.getenv("S3_BUCKET_NAME")
    if not name:
        raise RuntimeError("S3_BUCKET_NAME is not set in .env")
    return name


def _s3():
    """Create the S3 client once and reuse it."""
    global _s3_client
    if _s3_client is None:
        _s3_client = boto3.client(
            "s3",
            region_name=os.getenv("AWS_REGION", "us-east-1"),
            config=Config(signature_version="s3v4"),
        )
    return _s3_client


def _make_s3_key(folder: str, filename: str) -> str:
    """Build 'folder/YYYY/MM/<uuid12>_<ascii-name>.ext' (ascii part optional)."""
    stem, ext = os.path.splitext(os.path.basename(filename))
    ext = ext.lower() if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext) else ""
    ascii_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:50]
    uid = uuid.uuid4().hex[:12]
    name = f"{uid}_{ascii_stem}" if ascii_stem else uid
    now = datetime.now(timezone.utc)
    return f"{folder}/{now:%Y}/{now:%m}/{name}{ext}"


def thumb_key_for(s3_key: str) -> str:
    """Where the list thumbnail of a photo lives: 'thumbs/YYYY/MM/<name>.jpg'.

    Built from the part of the key after keep/ or hold/, so it stays the same
    when the photo moves between folders. thumbs/ is outside keep/, so the
    lifecycle rule never moves thumbnails to Glacier IR: list pages stay fast
    and cost no retrieval fee.
    """
    _, _, rest = s3_key.partition("/")
    return f"thumbs/{os.path.splitext(rest)[0]}.jpg"


def _download_name(filename: str, s3_key: str) -> str:
    """File name for the browser's save dialog: the original name, but with the
    extension of what is really stored (a HEIC upload is stored as JPG)."""
    stem, _ = os.path.splitext(os.path.basename(filename or ""))
    stem = re.sub(r'[\x00-\x1f\x7f"\\/]+', "_", stem).strip() or "photo"
    return stem + os.path.splitext(s3_key)[1].lower()


# ---------- interface (agreed with B) ----------

def upload_photo(file_path: str, folder: str) -> str:
    """Upload a local file to S3 under keep/ or hold/ and return its S3 key."""
    if folder not in db.FOLDERS:
        raise ValueError(f"folder must be one of {db.FOLDERS}, got {folder!r}")
    key = _make_s3_key(folder, file_path)
    content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    _s3().upload_file(file_path, _bucket(), key,
                      ExtraArgs={"ContentType": content_type})
    return key


def get_photo_url(s3_key: str, expires: int = 3600, *,
                  mark_viewed: bool = True) -> str:
    """Return a temporary (presigned) URL.

    mark_viewed=True records the view time in the DB (opening one photo).
    Use mark_viewed=False for list/thumbnail pages, so that simply opening the
    hold list does not reset the 60-day timer of every photo in it.
    """
    url = _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": _bucket(), "Key": s3_key},
        ExpiresIn=expires,
    )
    if mark_viewed:
        db.update_last_viewed(s3_key)
    return url


def upload_thumbnail(thumb_path: str, s3_key: str) -> str:
    """Upload the small list image of an already uploaded photo; return its key.

    thumb_path: the JPEG made by image_utils.make_thumbnail().
    s3_key: what upload_photo() returned for the same photo.
    Pass the result to db.save_photo_record(..., thumb_key=...).
    """
    key = thumb_key_for(s3_key)
    _s3().upload_file(thumb_path, _bucket(), key, ExtraArgs={"ContentType": "image/jpeg"})
    return key


def get_thumb_url(photo: dict, expires: int = 3600) -> str:
    """Temporary URL for list pages: the thumbnail, or the photo itself for
    photos saved before thumbnails existed. Never counts as viewing.

    photo is a dict from db.get_photos() / db.get_photo().
    """
    return get_photo_url(photo.get("thumb_key") or photo["s3_key"], expires,
                         mark_viewed=False)


def get_download_url(s3_key: str, filename: str, expires: int = 300, *,
                     mark_viewed: bool = True) -> str:
    """Temporary URL that makes the browser save the photo as a file.

    filename is the original name from the DB (Korean is fine). The link is
    short-lived (5 minutes) because it is used right after the button click.
    Downloading counts as viewing, like opening the photo.
    """
    name = _download_name(filename, s3_key)
    ascii_name = name.encode("ascii", "replace").decode().replace("?", "_")
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    url = _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": _bucket(), "Key": s3_key,
                "ResponseContentDisposition": disposition},
        ExpiresIn=expires,
    )
    if mark_viewed:
        db.update_last_viewed(s3_key)
    return url


def delete_photo(s3_key: str) -> None:
    """Delete the S3 object and its thumbnail. Call db.delete_photo_record() as well.

    The thumbnail key is worked out from s3_key, so this also cleans up when the
    DB record was never written. Deleting a key that does not exist is not an error.
    """
    bucket = _bucket()
    _s3().delete_object(Bucket=bucket, Key=s3_key)
    _s3().delete_object(Bucket=bucket, Key=thumb_key_for(s3_key))


def move_photo(s3_key: str, to_folder: str) -> str:
    """Move a photo between folders (e.g. hold -> keep) and return the new key.

    Order: copy -> update DB -> delete original. If the DB update fails the
    copy is removed, so S3 and DB never point to different places.
    """
    if to_folder not in db.FOLDERS:
        raise ValueError(f"folder must be one of {db.FOLDERS}, got {to_folder!r}")
    from_folder, _, rest = s3_key.partition("/")
    if from_folder == to_folder:
        return s3_key
    new_key = f"{to_folder}/{rest}"
    bucket = _bucket()

    _s3().copy_object(Bucket=bucket, Key=new_key,
                      CopySource={"Bucket": bucket, "Key": s3_key})
    try:
        db.update_photo_location(s3_key, new_key, to_folder)
    except Exception:
        _s3().delete_object(Bucket=bucket, Key=new_key)
        raise
    _s3().delete_object(Bucket=bucket, Key=s3_key)
    return new_key


def move_photos(photo_ids: list[int], to_folder: str, user_id: int | None = None) -> dict:
    """Move several photos to keep or hold at once.

    Returns {"moved": [ids], "skipped": [ids], "failed": [ids]}.
    skipped = no such photo, not this user's photo, or already in that folder.
    One photo failing does not stop the others. Photos are moved a few at a
    time in parallel, because each move is two S3 calls (copy + delete).
    """
    if to_folder not in db.FOLDERS:
        raise ValueError(f"folder must be one of {db.FOLDERS}, got {to_folder!r}")
    result = {"moved": [], "skipped": [], "failed": []}
    to_move = []
    for photo_id in dict.fromkeys(photo_ids):  # same id twice -> once, order kept
        photo = db.get_photo(photo_id, user_id)
        if photo is None or photo["folder"] == to_folder:
            result["skipped"].append(photo_id)
        else:
            to_move.append(photo)

    def move_one(photo: dict) -> bool:
        try:
            move_photo(photo["s3_key"], to_folder)
            return True
        except Exception as e:  # report and go on with the rest
            print(f"[aws_utils] move failed for photo {photo['id']}: {e}", file=sys.stderr)
            return False

    with ThreadPoolExecutor(max_workers=MOVE_WORKERS) as pool:
        for photo, ok in zip(to_move, pool.map(move_one, to_move)):
            result["moved" if ok else "failed"].append(photo["id"])
    return result

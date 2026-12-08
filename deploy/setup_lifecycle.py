"""Show or set the S3 lifecycle rule: keep/ -> Glacier Instant Retrieval after 90 days.

Usage (laptop, project root, venv active, Learner Lab running):
    venv/bin/python deploy/setup_lifecycle.py           # show current + planned rules (no change)
    venv/bin/python deploy/setup_lifecycle.py --apply   # register the rule on the bucket

Only the rule with ID 'keep-to-glacier-ir' is added or replaced; other rules on
the bucket are kept. hold/ is not touched (hold photos are deleted or moved by
the user, so archiving them would only add the Glacier IR 90-day minimum charge).
For the live demo, see archive_keep.py (KEEP_DEMO_MINUTES).

Proof that S3 itself moves photos (the 90-day rule never fires before the deadline,
and the demo mode is our own script):
    venv/bin/python deploy/setup_lifecycle.py --test-start   # 1-day rule on lifecycle-test/ + one photo
    venv/bin/python deploy/setup_lifecycle.py --test-check   # has S3 moved it yet?
    venv/bin/python deploy/setup_lifecycle.py --test-end     # delete the test photo and the test rule
The test folder is separate from keep/ and hold/, and the photo is not in the DB,
so it never shows up on the site. The real rule and real photos are not touched.
"""

import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aws_utils  # noqa: E402

RULE_ID = "keep-to-glacier-ir"
KEEP_DAYS = 90

RULE = {
    "ID": RULE_ID,
    "Status": "Enabled",
    "Filter": {"Prefix": "keep/"},
    "Transitions": [{"Days": KEEP_DAYS, "StorageClass": "GLACIER_IR"}],
}


# ---- proof test: a separate folder with the shortest rule S3 allows (1 day) ----
TEST_RULE_ID = "lifecycle-test-1day"
TEST_PREFIX = "lifecycle-test/"
TEST_KEY = TEST_PREFIX + "proof_photo.jpg"
TEST_RULE = {
    "ID": TEST_RULE_ID,
    "Status": "Enabled",
    "Filter": {"Prefix": TEST_PREFIX},
    "Transitions": [{"Days": 1, "StorageClass": "GLACIER_IR"}],
}
MIN_MOVE_BYTES = 128 * 1024   # S3 does not move objects smaller than this
KST = timezone(timedelta(hours=9))


def current_rules(s3, bucket: str) -> list[dict]:
    try:
        return s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    except s3.exceptions.ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchLifecycleConfiguration":
            return []
        raise


def _kst(t: datetime) -> str:
    return t.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def _test_photo_bytes() -> bytes:
    """A photo-sized JPEG (random dots, so it stays well above MIN_MOVE_BYTES)."""
    from PIL import Image
    img = Image.frombytes("RGB", (640, 480), os.urandom(640 * 480 * 3))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _test_object(s3, bucket: str) -> dict | None:
    try:
        return s3.head_object(Bucket=bucket, Key=TEST_KEY)
    except s3.exceptions.ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _move_time(uploaded: datetime) -> datetime:
    """When S3 may move the photo: upload time + 1 day, rounded up to midnight UTC."""
    due = uploaded.astimezone(timezone.utc) + timedelta(days=1)
    midnight = due.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight if midnight == due else midnight + timedelta(days=1)


def test_start(s3, bucket: str) -> int:
    """Register the 1-day test rule (other rules are kept) and upload one test photo."""
    rules = current_rules(s3, bucket)
    planned = [r for r in rules if r.get("ID") != TEST_RULE_ID] + [TEST_RULE]
    s3.put_bucket_lifecycle_configuration(Bucket=bucket,
                                          LifecycleConfiguration={"Rules": planned})
    print(f"rules  : {[r['ID'] for r in current_rules(s3, bucket)]}")
    if _test_object(s3, bucket):
        print("photo  : already there (kept, so the waiting time does not start again)")
    else:
        body = _test_photo_bytes()
        if len(body) <= MIN_MOVE_BYTES:
            print(f"test photo is too small ({len(body)} bytes)", file=sys.stderr)
            return 1
        s3.put_object(Bucket=bucket, Key=TEST_KEY, Body=body, ContentType="image/jpeg")
        print(f"photo  : uploaded {TEST_KEY} ({len(body) // 1024} KB)")
    return test_check(s3, bucket)


def test_check(s3, bucket: str) -> int:
    """Show whether S3 has moved the test photo to Glacier Instant Retrieval."""
    has_rule = any(r.get("ID") == TEST_RULE_ID for r in current_rules(s3, bucket))
    print(f"rule   : {TEST_RULE_ID} {'registered' if has_rule else 'NOT registered'}")
    obj = _test_object(s3, bucket)
    if obj is None:
        print(f"photo  : {TEST_KEY} not found (run --test-start)")
        return 1
    storage = obj.get("StorageClass", "STANDARD")
    print(f"photo  : {TEST_KEY} ({obj['ContentLength'] // 1024} KB)")
    print(f"upload : {_kst(obj['LastModified'])}")
    print(f"class  : {storage}")
    if storage == "GLACIER_IR":
        print("result : MOVED by S3 (nobody ran a script for this photo)")
    else:
        print(f"result : not yet. S3 may move it from {_kst(_move_time(obj['LastModified']))},"
              " and it can take about a day more")
    return 0


def test_end(s3, bucket: str) -> int:
    """Delete the test photo(s) and the test rule. The real rule stays."""
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=TEST_PREFIX)
    keys = [o["Key"] for page in pages for o in page.get("Contents", [])]
    for key in keys:
        s3.delete_object(Bucket=bucket, Key=key)
    rules = [r for r in current_rules(s3, bucket) if r.get("ID") != TEST_RULE_ID]
    if rules:
        s3.put_bucket_lifecycle_configuration(Bucket=bucket,
                                              LifecycleConfiguration={"Rules": rules})
    else:
        s3.delete_bucket_lifecycle(Bucket=bucket)
    print(f"deleted: {keys or '(no test photo)'}")
    print(f"rules  : {[r['ID'] for r in current_rules(s3, bucket)]}")
    return 0


def main() -> int:
    s3, bucket = aws_utils._s3(), aws_utils._bucket()
    for flag, action in (("--test-start", test_start), ("--test-check", test_check),
                         ("--test-end", test_end)):
        if flag in sys.argv:
            return action(s3, bucket)
    rules = current_rules(s3, bucket)
    print(f"bucket : {bucket}")
    print(f"current: {json.dumps(rules, indent=2) if rules else '(no lifecycle rules)'}")

    planned = [r for r in rules if r.get("ID") != RULE_ID] + [RULE]
    print(f"planned: {json.dumps(planned, indent=2)}")

    if "--apply" not in sys.argv:
        print("\n(dry run) add --apply to register the rule")
        return 0
    s3.put_bucket_lifecycle_configuration(Bucket=bucket,
                                          LifecycleConfiguration={"Rules": planned})
    print(f"\napplied: {[r['ID'] for r in current_rules(s3, bucket)]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

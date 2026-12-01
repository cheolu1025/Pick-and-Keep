"""사진 한 장 분류 처리 (B 담당). 웹(app.py)과 SQS 워커(worker.py)가 같이 쓴다.

순서: HEIC 변환 → 스크린샷 판별·라벨(classify) → 썸네일 → 결과 파일 기록
결과 파일: tmp/<batch_id>/<photo_id>.result.json
  - 임시 파일에 먼저 쓰고 os.replace로 바꿔치기 → /status가 쓰다 만 파일을 읽지 않음 (A와 합의)
"""
import json
import logging
import os
import threading
import time

import classify
import image_utils

log = logging.getLogger("pickandkeep")

AWS_KEY_ERRORS = ("ExpiredToken", "UnrecognizedClient", "InvalidClientTokenId",
                  "NoCredentials", "Unable to locate credentials", "security token")


def is_id(s) -> bool:
    """batch_id, photo_id는 우리가 만든 12자리 hex만 허용 (경로 조작 방지)"""
    return isinstance(s, str) and len(s) == 12 and all(c in "0123456789abcdef" for c in s)


def batch_dir(batch_id: str) -> str | None:
    if not is_id(batch_id):
        return None
    path = os.path.join(image_utils.TMP_DIR, batch_id)
    return path if os.path.isdir(path) else None


def write_json(path: str, data) -> None:
    """임시 파일 → os.replace (다른 프로세스가 반쯤 쓴 파일을 읽지 않게)"""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"   # 프로세스·스레드마다 다른 임시 이름
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False)
    os.replace(tmp, path)


def result_path(batch_path: str, photo_id: str) -> str:
    return os.path.join(batch_path, f"{photo_id}.result.json")


def job_path(batch_path: str, photo_id: str) -> str:
    """SQS로 보낸 작업 정보 (워커가 안 돌 때 '지금 바로 분류'에서 다시 쓰려고 남겨 둠)"""
    return os.path.join(batch_path, f"{photo_id}.job.json")


def friendly_error(e: Exception) -> tuple[str, str | None]:
    """(사진 카드에 보일 짧은 문구, 오류 종류). 열쇠 문제면 kind="aws_key" """
    msg = str(e)
    if any(k in msg or k in type(e).__name__ for k in AWS_KEY_ERRORS):
        return "AWS 연결이 만료돼서 분석하지 못했어요", "aws_key"
    return "이 사진은 분석하지 못했어요", None


def classify_saved(batch_path: str, photo_id: str, original_name: str, stored_path: str) -> dict:
    """저장된 원본 한 장을 분류하고 결과 파일을 남긴다. 실패해도 결과 파일(오류 표시)은 남긴다."""
    try:
        path = image_utils.to_jpeg_if_heic(stored_path)
        started = time.perf_counter()
        result = classify.classify_photo(original_name, path)
        result["seconds"] = round(time.perf_counter() - started, 2)   # 분석에 걸린 시간
        thumb = image_utils.make_thumbnail(path)
        result.update(
            photo_id=photo_id,
            original_name=original_name,
            path=path,
            thumb=os.path.basename(thumb),
            size=os.path.getsize(stored_path),          # 원본 크기 = 확보 가능 용량 계산용
            hash=image_utils.file_hash(stored_path),    # 원본 기준 (HEIC 변환 전)
            error=None,
        )
    except Exception as e:  # 한 장 실패가 전체를 멈추지 않게
        log.exception("분류 실패: %s", original_name)
        short, kind = friendly_error(e)
        result = {"photo_id": photo_id, "original_name": original_name,
                  "error": short, "error_kind": kind, "error_detail": str(e),
                  "is_screenshot": False, "labels": [], "thumb": None}
    result["done_at"] = time.time()   # 배치 전체 걸린 시간 계산용
    write_json(result_path(batch_path, photo_id), result)
    return result

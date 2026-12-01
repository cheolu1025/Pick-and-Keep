"""오래된 업로드 임시 폴더 정리 (B 담당)

올린 원본 사진과 썸네일은 tmp/<batch_id>/에 남는다. 저장(S3)이 끝났거나 고르지 않은 사진이라
일정 시간이 지나면 지워도 된다. 서버 디스크가 차지 않게 cron으로 하루 한 번 돌리면 된다.

실행:  python cleanup_tmp.py              (기본: 24시간 지난 폴더 삭제)
       python cleanup_tmp.py --hours 6
       python cleanup_tmp.py --dry-run    (지울 폴더만 보여주고 안 지움)
지우지 않는 것: _cache(Rekognition 캐시), _local_store(로컬 저장 모드 사진), 그 밖의 _로 시작하는 폴더
"""
import argparse
import os
import shutil
import time

from dotenv import load_dotenv

load_dotenv()
TMP_DIR = os.environ.get("TMP_DIR", "tmp")


def is_batch(name: str) -> bool:
    return len(name) == 12 and all(c in "0123456789abcdef" for c in name)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not os.path.isdir(TMP_DIR):
        print(f"{TMP_DIR} 폴더가 없어요.")
        return
    limit = time.time() - args.hours * 3600
    removed, freed = 0, 0
    for name in sorted(os.listdir(TMP_DIR)):
        path = os.path.join(TMP_DIR, name)
        if not (is_batch(name) and os.path.isdir(path)):
            continue
        if os.path.getmtime(path) > limit:
            continue
        size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)
        print(("지울 예정: " if args.dry_run else "삭제: ") + f"{name} ({size / 1048576:.1f}MB)")
        if not args.dry_run:
            shutil.rmtree(path, ignore_errors=True)
        removed += 1
        freed += size
    print(f"{'지울 예정' if args.dry_run else '삭제'} {removed}개 폴더, {freed / 1048576:.1f}MB")


if __name__ == "__main__":
    main()

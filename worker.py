"""SQS 워커: 큐에서 분류 작업을 꺼내 처리한다 (B 담당)

실행 (프로젝트 폴더, 웹과 같은 서버에서):
    python worker.py
필요한 .env: AWS_REGION, SQS_QUEUE_URL, TMP_DIR(웹과 같은 값), REKOGNITION_MOCK, REKOGNITION_CACHE
           WORKER_THREADS (동시에 분류할 사진 수, 기본 4)

흐름: 메시지 받기(롱 폴링) → 사진 분류(pipeline.classify_saved, 웹과 같은 함수)
      → tmp/<batch_id>/<photo_id>.result.json 기록(임시 파일 → os.replace) → 메시지 삭제
- 이미 결과 파일이 있으면 다시 분류하지 않고 메시지만 지운다 (같은 메시지가 두 번 와도 안전)
- 분류 중 오류가 나도 '오류 표시' 결과 파일을 남기고 메시지를 지운다 (화면이 멈추지 않게)
- 워커가 처리 도중 죽으면 메시지가 120초 뒤 다시 보이게 되어 다른 시도에서 처리된다
"""
import json
import logging
import os
import signal
import time
import threading

from dotenv import load_dotenv

load_dotenv()

import pipeline  # noqa: E402  (.env를 먼저 읽은 뒤 import)
import sqs_utils  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [worker] %(message)s")
log = logging.getLogger("pickandkeep")

THREADS = max(1, int(os.environ.get("WORKER_THREADS", "4")))
_running = True
_busy = 0                      # 지금 사진을 분류하고 있는 스레드 수
_busy_lock = threading.Lock()


def _stop(*_):
    global _running
    if not _running:           # 두 번째 Ctrl+C → 기다리지 않고 바로 종료
        log.info("바로 종료합니다")
        os._exit(1)
    _running = False
    log.info("종료 신호 받음: 처리 중인 사진만 끝내고 멈춥니다 (바로 끄려면 Ctrl+C 한 번 더)")


def handle(msg: dict) -> None:
    try:
        job = json.loads(msg["Body"])
        batch_id, photo_id = job["batch_id"], job["photo_id"]
        name, file = job["original_name"], os.path.basename(job["file"])
    except (KeyError, ValueError, TypeError):
        log.warning("형식이 맞지 않는 메시지라 버립니다: %s", msg.get("Body", "")[:200])
        sqs_utils.delete(msg["ReceiptHandle"])
        return

    batch_path = pipeline.batch_dir(batch_id)
    if batch_path is None or not pipeline.is_id(photo_id):
        log.warning("배치 폴더가 없어서 버립니다: %s/%s", batch_id, photo_id)
        sqs_utils.delete(msg["ReceiptHandle"])
        return

    if os.path.exists(pipeline.result_path(batch_path, photo_id)):
        log.info("이미 처리됨: %s", name)
    else:
        started = time.perf_counter()
        r = pipeline.classify_saved(batch_path, photo_id, name, os.path.join(batch_path, file))
        log.info("분류 완료 %.2fs: %s → %s%s", time.perf_counter() - started, name,
                 "스크린샷" if r.get("is_screenshot") else (r.get("group") or "-"),
                 f" (오류: {r['error']})" if r.get("error") else "")
    sqs_utils.delete(msg["ReceiptHandle"])


def _loop(n: int) -> None:
    """스레드 하나가 '받기 → 처리'를 계속 반복한다.
    진짜 SQS는 메시지가 적을 때 한 번에 1~2개만 주기도 해서, 스레드마다 따로 받아야
    WORKER_THREADS장이 실제로 동시에 처리된다."""
    while _running:
        try:
            messages = sqs_utils.receive(max_messages=1)
        except Exception:
            log.exception("[%d] 큐에서 메시지를 받지 못했어요. 10초 뒤 다시 시도합니다", n)
            time.sleep(10)
            continue
        global _busy
        for m in messages:
            with _busy_lock:
                _busy += 1
            try:
                handle(m)
            except Exception:
                log.exception("[%d] 메시지 처리 실패 (120초 뒤 다시 시도됨)", n)
            finally:
                with _busy_lock:
                    _busy -= 1


def main() -> None:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if not sqs_utils.queue_url():
        raise SystemExit(".env에 SQS_QUEUE_URL이 없어요. 워커를 시작할 수 없습니다.")
    log.info("워커 시작: 큐 %s, 동시에 %d장", sqs_utils.queue_url().rsplit("/", 1)[-1], THREADS)
    threads = [threading.Thread(target=_loop, args=(n + 1,), daemon=True) for n in range(THREADS)]
    for th in threads:
        th.start()
    # 메인 스레드는 짧게 자면서 기다린다 → Windows에서도 Ctrl+C가 바로 먹힘
    while _running and any(th.is_alive() for th in threads):
        time.sleep(0.5)
    # 사진을 분류하던 스레드만 끝날 때까지 기다린다. 메시지를 기다리던 스레드는 기다리지 않음
    # (그 스레드가 받은 메시지는 지우지 않았으니 120초 뒤 큐에 다시 나타나 다음에 처리된다)
    waited = 0.0
    while _busy and waited < 60:
        time.sleep(0.2)
        waited += 0.2
    log.info("워커 종료")


if __name__ == "__main__":
    main()

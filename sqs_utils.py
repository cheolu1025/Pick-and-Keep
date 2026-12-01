"""SQS 큐에 분류 작업 보내기/받기 (B 담당)

.env
  USE_SQS=true          SQS 사용 (false면 업로드 요청 안에서 바로 분류 = 기존 방식)
  SQS_QUEUE_URL=...     큐 주소는 여기서만 읽는다 (코드에 쓰지 않음)
                        B: 본인 Learner Lab 테스트 큐 / 서버: A 계정의 실제 큐
메시지 내용 (JSON): {"batch_id", "photo_id", "file", "original_name"}
  file은 batch 폴더 안의 파일 이름만 (경로 X). 워커는 웹과 같은 서버에서 같은 tmp 폴더를 본다.
"""
import json
import os

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")
_client = None


def enabled() -> bool:
    return os.environ.get("USE_SQS", "false").strip().lower() == "true"


def queue_url() -> str:
    return os.environ.get("SQS_QUEUE_URL", "").strip()


def problem() -> str | None:
    if enabled() and not queue_url():
        return "USE_SQS=true인데 SQS_QUEUE_URL이 비어 있어요. 업로드 요청 안에서 바로 분류합니다."
    return None


def client():
    global _client
    if _client is None:
        _client = boto3.client("sqs", region_name=REGION)
    return _client


def send_job(job: dict) -> None:
    client().send_message(QueueUrl=queue_url(), MessageBody=json.dumps(job, ensure_ascii=False))


def receive(max_messages: int = 10, wait_seconds: int = 20, visibility: int = 120) -> list[dict]:
    """롱 폴링: 메시지가 없으면 최대 wait_seconds 기다렸다가 빈 목록"""
    res = client().receive_message(QueueUrl=queue_url(), MaxNumberOfMessages=max_messages,
                                   WaitTimeSeconds=wait_seconds, VisibilityTimeout=visibility)
    return res.get("Messages", [])


def delete(receipt_handle: str) -> None:
    client().delete_message(QueueUrl=queue_url(), ReceiptHandle=receipt_handle)

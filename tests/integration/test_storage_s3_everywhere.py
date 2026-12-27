"""공통 계약 시험을 실제 RustFS(RAG_RECOVERY_S3)의 버킷 셋에 돌림: 판이 남는 것 · 판이 없는 것 · 잠글 수 있는 것."""
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from storage_contract import *  # noqa: F403
from storage_contract import Place
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.storage import S3Storage


def open_rustfs(endpoint: str, bucket: str) -> S3Storage:
    return S3Storage(boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                                  config=Config(retries={"total_max_attempts": 1}, s3={"addressing_style": "path"})), bucket)


def _break(storage: S3Storage, kind: str) -> None:
    """실제 거절을 받아 냄: 틀린 열쇠 · 없는 자리. 요청 오류만 만들어 넣음(RustFS 는 틀린 판 ID 에 404 를 줌)."""
    endpoint = storage.client.meta.endpoint_url
    options = {"region_name": "us-east-1", "config": Config(retries={"total_max_attempts": 1}, s3={"addressing_style": "path"})}
    if kind == "access":
        storage.client = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id="wrong", aws_secret_access_key="wrong", **options)
    elif kind == "transient":
        storage.client = boto3.client("s3", endpoint_url="http://127.0.0.1:9", **options)
    else:
        def refuse(**_):
            raise ClientError({"Error": {"Code": "InvalidArgument"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "GetObject")
        storage.client.get_object = storage.client.head_object = refuse


@pytest.fixture(params=["versioned", "plain", "locked"])
def place(request):
    with rustfs() as (s3, bucket):
        if request.param != "versioned":
            bucket = f"{request.param}-{uuid4().hex}"
            s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=request.param == "locked")
        yield Place(open_rustfs, (s3.meta.endpoint_url, bucket), break_it=_break)

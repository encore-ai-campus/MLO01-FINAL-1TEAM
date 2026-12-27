"""원천 버킷 판 순서(OriginalStore.versions)가 판 목록을 끝 쪽까지 읽는지(PR #98 팀 리뷰 3). 실제 boto3 클라이언트와 paginator 를
botocore Stubber 로 연결 없이 부름: 둘째 요청이 첫 쪽의 NextKeyMarker · NextVersionIdMarker 를 이어 받는지까지 봄."""
from datetime import datetime, timedelta, timezone

import boto3
from botocore.stub import Stubber

from rag_pipeline.storage import OriginalStore, S3Storage

T = datetime(2026, 12, 2, tzinfo=timezone.utc)


def version(key, vid, seconds):
    return {"Key": key, "VersionId": vid, "LastModified": T + timedelta(seconds=seconds)}


def test_s3_order_reads_every_listing_page_and_keeps_only_that_key_newest_first():
    s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    store = OriginalStore(S3Storage(s3, "raw"))
    with Stubber(s3) as stub:
        # S3 처럼 키 순, 한 키 안에서는 새 판부터. 같은 접두어의 다른 키(a.md.bak)가 섞임
        stub.add_response("list_object_versions",
                          {"Versions": [version("a.md", "v3", 3), version("a.md", "v2", 2)], "IsTruncated": True,
                           "NextKeyMarker": "a.md", "NextVersionIdMarker": "v2"},
                          {"Bucket": "raw", "Prefix": "a.md"})
        stub.add_response("list_object_versions",
                          {"Versions": [version("a.md", "v1", 1), version("a.md.bak", "b9", 9)], "IsTruncated": False},
                          {"Bucket": "raw", "Prefix": "a.md", "KeyMarker": "a.md", "VersionIdMarker": "v2"})
        assert store.versions("a") == ["v3", "v2", "v1"]
        stub.assert_no_pending_responses()

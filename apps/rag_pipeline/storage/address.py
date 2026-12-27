"""저장소 주소 만들기 · 풀기 · 비교 한 곳.

단계 1 은 기존 `s3://<버킷>/<키>` 형식을 유지하며, 주소 문자열 조립·분해·버킷 확인을 한 모듈로 모은다.
"""
from uuid import UUID

from rag_pipeline.storage.ports import StorageAddressError, VersionRef, is_unpinned


def original_key(doc_id: str) -> str:
    return f"{doc_id}.md"


def archive_key(version_id: str | UUID) -> str:
    return f"content/{version_id}.json"


def original_uri(bucket: str, doc_id: str) -> str:
    return f"s3://{bucket}/{original_key(doc_id)}"


def archive_uri(bucket: str, version_id: str | UUID) -> str:
    return f"s3://{bucket}/{archive_key(version_id)}"


def parse_s3_uri(uri: str | None) -> tuple[str, str]:
    """`s3://<bucket>/<key>` 를 `(bucket, key)` 로 분해한다. 형식이 틀리면 `ValueError`."""
    if not isinstance(uri, str) or not uri.startswith("s3://"):
        raise ValueError("Invalid storage URI")
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    if not bucket or not key:
        raise ValueError("Invalid storage URI")
    return bucket, key


def same_archive_uri(uri: str | None, bucket: str, version_id: str | UUID) -> bool:
    if not bucket or not isinstance(uri, str):
        return False
    return uri == archive_uri(bucket, version_id)


def pinned_key(root: str, ref: VersionRef, label: str) -> str:
    """DB 에 적힌 주소에서 이 저장소(`root`)의 이름을 꺼냄. 다른 저장소의 주소나 판이 없는 것은 거절."""
    inside = isinstance(ref.uri, str) and ref.uri.startswith(f"{root}/")
    key = ref.uri.removeprefix(f"{root}/") if inside else ""
    if not key or is_unpinned(ref.version_id):
        raise StorageAddressError(f"{label} URI bucket or version differs", cause_name="ValueError")
    return key

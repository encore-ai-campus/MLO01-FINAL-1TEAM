"""DB 에 적는 저장소 주소 한 곳: `store://<공간>/<이름>`. 저장소를 바꿔도 뜻이 같음. 판 ID 는 따로 적음.

앞서 적은 `s3://<버킷>/<이름>` 은 그 공간이 지금도 그 버킷을 쓸 때만 같은 것으로 봄.
"""
from uuid import UUID

from rag_pipeline.storage.ports import Storage, StorageAddressError, VersionRef, is_unpinned


def original_key(doc_id: str) -> str:
    return f"{doc_id}.md"


def archive_key(version_id: str | UUID) -> str:
    return f"content/{version_id}.json"


def store_uri(space: str, key: str) -> str:
    return f"store://{space}/{key}"


def original_uri(doc_id: str) -> str:
    return store_uri("original", original_key(doc_id))


def archive_uri(version_id: str | UUID) -> str:
    return store_uri("archive", archive_key(version_id))


def same_place(uri: str | None, storage: Storage, space: str, key: str) -> bool:
    return uri in (store_uri(space, key), f"{storage.url}/{key}")


def pinned_key(ref: VersionRef, storage: Storage, space: str) -> str:
    """DB 에 적힌 주소에서 이름을 꺼냄. 다른 공간이나 다른 버킷의 주소, 판이 없는 것은 거절."""
    uri = ref.uri if isinstance(ref.uri, str) else ""
    for root in (store_uri(space, ""), f"{storage.url}/"):
        if uri.startswith(root) and uri != root and not is_unpinned(ref.version_id):
            return uri.removeprefix(root)
    raise StorageAddressError(f"Not an address in {space}, or no version", cause_name="ValueError")

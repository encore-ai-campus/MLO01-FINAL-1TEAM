"""공간 1(원본 문서)의 규칙. 판이 남는 저장소여야 하고, 판의 순서는 저장소의 것(경계 계약 4.10)."""
import hashlib
from collections.abc import Iterator
from time import monotonic

from rag_pipeline.storage.address import original_key, original_uri, pinned_key
from rag_pipeline.storage.ports import (
    OpenedVersion,
    Removal,
    Storage,
    StorageContentError,
    StorageNotFoundError,
    StoredVersion,
    UploadReservation,
    VersionRef,
    is_unpinned,
)

COMPARE_CHUNK = 64 * 1024


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("Reservation comparison timed out")


def _content_matches(opened: OpenedVersion, reservation: UploadReservation, deadline: float | None) -> bool:
    if reservation.sha256 is None:
        return False
    digest, seen = hashlib.sha256(), 0
    while seen <= reservation.size:
        _check_deadline(deadline)
        data = opened.read(min(COMPARE_CHUNK, reservation.size + 1 - seen))
        if not data:
            return seen == reservation.size and digest.hexdigest() == reservation.sha256
        digest.update(data)
        seen += len(data)
    return False


def _identity(version: StoredVersion) -> tuple:
    return version.version_id, version.size, version.tag, version.notes


class OriginalStore:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def close(self) -> None:
        self.storage.close()

    def check(self) -> None:
        self.storage.check()
        if not self.storage.supports("versions"):
            raise RuntimeError(f"원본 저장소 {self.storage.url} 의 버전 관리가 켜져 있지 않습니다")

    def put_version(self, doc_id: str, reservation: UploadReservation, data: bytes, sha256: str) -> VersionRef:
        version_id = self.storage.put(original_key(doc_id), data, sha256, media_type=reservation.media_type,
                                      tag=reservation.intake_id, notes={"uploaded_by": reservation.uploaded_by})
        if is_unpinned(version_id):
            raise RuntimeError("원본 저장소가 판 ID 를 돌려주지 않았습니다(버전 관리 확인)")
        return VersionRef(original_uri(doc_id), version_id)

    def read_version(self, ref: VersionRef, expected_sha256: str) -> bytes:
        data = self.storage.read(pinned_key(ref, self.storage, "original"), ref.version_id)
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise StorageContentError("Original checksum differs", cause_name="ValueError")
        return data

    def read(self, doc_id: str, version_id: str, expected_sha256: str) -> bytes:
        return self.read_version(VersionRef(original_uri(doc_id), version_id), expected_sha256)

    def remove(self, doc_id: str, version_id: str, remover: Storage) -> None:
        """그 판 하나를 되돌릴 수 없게 지움. `remover` 는 판 삭제 전용 열쇠로 연 같은 저장소(16차 171줄): 이 공간의 보통 열쇠로는 지우지 않음."""
        if found := self.storage.find(original_key(doc_id), version_id):
            remover.delete([found])

    def has_version(self, doc_id: str, version_id: str) -> bool:
        """지정한 원본 판이 저장소에 실존하는지 목록이 아니라 판 ID 로 직접 확인한다."""
        if is_unpinned(version_id):
            return False
        found = self.storage.find(original_key(doc_id), version_id)
        return found is not None and found.version_id == version_id

    def live(self) -> Iterator[StoredVersion]:
        """지금 지워지지 않은 판 모두. 이름은 저장소의 것(`original_key`)."""
        return self.storage.live()

    def removed(self, doc_id: str, version_id: str) -> Removal | None:
        return self.storage.removed(original_key(doc_id), version_id)

    def _listed(self, doc_id: str, deadline: float | None = None) -> Iterator[StoredVersion]:
        for version in self.storage.versions(original_key(doc_id)):
            _check_deadline(deadline)
            yield version
        _check_deadline(deadline)

    def versions(self, doc_id: str) -> list[str]:
        """그 문서의 판 ID 를 새것부터 끝까지."""
        return [v.version_id for v in self._listed(doc_id)]

    def find_reserved(self, doc_id: str, reservation: UploadReservation, *, deadline: float | None = None) -> VersionRef | None:
        """그 문서의 모든 판을 끝까지 확인한 뒤 가장 새 완전 일치 판을 돌려준다."""
        newest: str | None = None
        ambiguous = False
        for version in self._listed(doc_id, deadline):
            if is_unpinned(version.version_id):
                raise StorageContentError("Unverifiable object version", cause_name="ValueError")
            same = self._compare_reserved(version, reservation, deadline)
            if same is False:
                ambiguous = True
            elif same and newest is None:
                newest = version.version_id
        if ambiguous:
            raise StorageContentError("Reserved object identity, size or checksum differs", cause_name="ValueError")
        return VersionRef(original_uri(doc_id), newest) if newest is not None else None

    def _compare_reserved(self, listed: StoredVersion, reservation: UploadReservation, deadline: float | None) -> bool | None:
        """None: 다른 접수의 판. False: 같은 접수인데 올린 이 · 크기 · 본문이 다름. True: 완전 일치."""
        found = self.storage.find(listed.key, listed.version_id)
        if found is None:
            raise StorageNotFoundError(f"Listed version {listed.version_id} is gone")
        if found.version_id != listed.version_id:
            raise StorageContentError("Storage returned a different version", cause_name="ValueError")
        if found.tag != reservation.intake_id:
            return None
        if found.notes is not None and found.notes.get("uploaded_by") != reservation.uploaded_by:
            return False
        if reservation.size is None or found.size != reservation.size:
            return False
        with self.storage.open(listed.key, listed.version_id) as opened:
            return _identity(opened.stored) == _identity(found) and _content_matches(opened, reservation, deadline)

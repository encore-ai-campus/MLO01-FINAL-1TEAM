"""파이프라인 저장소 포트(공간 1 원본 · 공간 2 이전 판 조각)와 중립 오류 형."""
import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol
from uuid import UUID

from rag_shared.upload_formats import FORMATS, MARKDOWN

StorageErrorKind = Literal["missing", "access", "request", "transient"]


@dataclass(frozen=True)
class VersionRef:
    """저장소에 기록된 특정 판의 주소와 판 ID."""

    uri: str
    version_id: str


@dataclass(frozen=True)
class UploadReservation:
    """원본 저장과 예약 대조에 쓰는 예약 식별 정보."""

    intake_id: str
    uploaded_by: str
    size: int | None = None
    sha256: str | None = None
    media_type: str = FORMATS[MARKDOWN].media_type  # 저장할 객체의 파일 종류. 대조에는 쓰지 않음


class StorageError(Exception):
    """저장소 포트가 돌려주는 네 갈래 오류 기본형.

    `definitive_put_failure`: PUT 호출에서 객체가 저장되지 않았음이 확실할 때만 True.
    """

    kind: StorageErrorKind

    def __init__(
        self,
        message: str = "",
        *,
        definitive_put_failure: bool = False,
        cause_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.definitive_put_failure = definitive_put_failure
        self.cause_name = cause_name


class StorageNotFoundError(StorageError):
    """없음: 지정한 객체 또는 판이 저장소에 없음."""

    kind: StorageErrorKind = "missing"


class StorageAccessError(StorageError):
    """권한: 인증 · 접근 권한 거부."""

    kind: StorageErrorKind = "access"


class StorageRequestError(StorageError):
    """요청: 4xx 잘못된 요청 등 재시도해도 같은 오류."""

    kind: StorageErrorKind = "request"


class StorageTransientError(StorageError):
    """일시: 연결 · 시간 초과 · 5xx 등 재시도할 수 있는 오류."""

    kind: StorageErrorKind = "transient"


class StorageContentError(ValueError):
    """내용 불일치(네 갈래와 별도): 해시 · 길이 · 판 고정 불일치."""

    def __init__(self, message: str = "", *, cause_name: str | None = None) -> None:
        super().__init__(message)
        self.cause_name = cause_name


class StorageAddressError(ValueError):
    """잘못된 저장소 주소 형식 또는 공간 버킷 불일치."""

    def __init__(self, message: str = "", *, cause_name: str | None = None) -> None:
        super().__init__(message)
        self.cause_name = cause_name


def storage_error_name(exc: BaseException) -> str:
    """운영 로그 `code` 에 남길 원래 예외 이름. 저장소 포트가 감싼 예외는 원래 원인 이름을 돌려준다."""
    cause_name = getattr(exc, "cause_name", None)
    return cause_name if isinstance(cause_name, str) and cause_name else type(exc).__name__


STORE_ERROR_CODES = {
    "missing": "DATA:SOURCE_MISSING",
    "access": "OPS:STORE_ACCESS",
    "request": "OPS:STORE_REQUEST",
    "transient": "TEMP:STORE_READ",
}


def store_error_code(exc: StorageError | TimeoutError) -> str:
    """저장소 오류 네 갈래와 시간 초과를 파이프라인 작업 결과 코드로 바꾼다."""
    return STORE_ERROR_CODES["transient" if isinstance(exc, TimeoutError) else exc.kind]


class OriginalStore(Protocol):
    """공간 1(원본 문서) 저장소 포트."""

    def put_version(self, doc_id: str, reservation: UploadReservation, data: bytes, sha256: str) -> VersionRef: ...

    def read_version(self, ref: VersionRef, expected_sha256: str) -> bytes: ...

    def has_version(self, doc_id: str, version_id: str) -> bool:
        """그 판이 없다고 확인된 때만 False. 있는지 알 수 없으면 StorageError 를 낸다."""
        ...

    def versions(self, doc_id: str) -> list[str]: ...

    def find_reserved(
        self,
        doc_id: str,
        reservation: UploadReservation,
        *,
        deadline: float | None = None,
    ) -> VersionRef | None: ...

    def check(self) -> None: ...

    def close(self) -> None: ...


class ArchiveStore(Protocol):
    """공간 2(이전 판 조각 보관본) 저장소 포트."""

    def matches_uri(self, version_id: str | UUID, uri: str | None) -> bool: ...

    def put_once(self, version_id: str | UUID, data: bytes, sha256: str) -> VersionRef | None: ...

    def latest_ref(self, version_id: str | UUID) -> VersionRef: ...

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes: ...

    def check(self) -> None: ...

    def close(self) -> None: ...


class LawRawStore(Protocol):
    """법령 원본(주는 곳의 답 그대로) 저장소 포트."""

    def put_once(self, key: str, data: bytes) -> str | None:
        """한 번 쓰면 바꾸지 않음. 저장한 주소, 같은 이름에 다른 글이 이미 있으면 None. 같은 글이 있으면 그 주소."""
        ...

    def close(self) -> None: ...


class LineageLake(Protocol):
    """리니지 레이크(스트리밍이 쌓는 이력) 저장소 포트. 문서의 이력은 지우지 않음."""

    def delete_answer_runs_before(self, day: date) -> int:
        """이 날보다 앞의 답변 기록을 지움. 지운 수."""
        ...

    def close(self) -> None: ...


async def check_store(store: OriginalStore | ArchiveStore, *, timeout_s: float) -> None:
    """저장소 기동 확인을 지정한 시간 상한 안에서 실행한다."""
    async with asyncio.timeout(timeout_s):
        await asyncio.to_thread(store.check)

"""저장소의 공통 인터페이스 `Storage` 와 중립 오류 형.

저장소 종류(S3 호환 · 폴더)마다 구현 하나. 공간(원본 · 보관본 · 법령 원본 · 문서 이력)의 규칙은 그 위에 하나씩이고 저장소를 모름."""
import asyncio
import hashlib
import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from rag_shared.upload_formats import FORMATS, MARKDOWN

StorageErrorKind = Literal["missing", "access", "request", "transient"]
Feature = Literal[
    "versions",  # 한 이름에 지난 판이 남음
    "pins",  # 쓰면 판 ID 를 주고, 그 판만 짚어 읽음
    "create_once",  # 없을 때만 씀
    "lock",  # 기한까지 누구도 못 지움
    "expire",  # 기한이 지나면 저절로 지움
    "checksum",  # 쓸 때의 SHA-256 을 저장소가 적어 둠
]
DELETE_PROBE = "rag-delete-probe.txt"
NO_VERSION = "null"  # 판을 남기지 않는 저장소의 판 ID(S3 의 이름)
READ_CHUNK = 1024 * 1024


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
    """저장소가 돌려주는 네 갈래 오류 기본형.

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


class StorageDamagedError(StorageTransientError):
    """있는데 저장소가 아는 해시와 내용이 다름. 받는 동안 깨진 것이면 다시 받아 맞을 수 있어 일시."""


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


@dataclass(frozen=True)
class StoredVersion:
    """저장소에 있는 판 하나. 목록(`versions` · `scan`)이 채우는 것은 이름 · 판 ID · 크기 · 시각이고, 나머지는 `find` · `open` 이 채움."""

    key: str
    version_id: str
    size: int
    modified: datetime
    tag: str | None = None  # 쓸 때 준 표시(접수 ID)
    notes: Mapping[str, str] | None = None  # 쓸 때 준 덧붙임. 적어 두지 않는 저장소는 None
    sha256: str | None = None  # 저장소가 적어 둔 값(`checksum`). `open` 만 채움
    locked_until: datetime | None = None  # 누구도 못 지우는 잠금일 때만. 초 단위
    media_type: str | None = None  # 적어 두지 않는 저장소는 None


@dataclass(frozen=True)
class Removal:
    """그 판이 저장소에 없음. `marker` 는 지운 흔적(S3 의 삭제 표시)의 판 ID, 흔적이 없으면 None."""

    marker: str | None = None


@dataclass(frozen=True)
class OpenedVersion:
    stored: StoredVersion
    read: Callable[..., bytes]


class Storage(ABC):
    """저장소 종류마다 구현 하나. 문서 · 등급 · 접수를 모름. 오류는 `StorageError` 네 갈래."""

    url: str  # 뿌리의 주소. 맨 뒤에 / 가 없음

    @abstractmethod
    def supports(self, feature: Feature) -> bool:
        """지금 이 자리가 그 일을 하는지. S3 의 판과 잠금은 버킷마다 다르므로 물어봄."""

    @abstractmethod
    def put(self, key: str, body: bytes | Path, sha256: str, *, media_type: str, tag: str | None = None,
            notes: Mapping[str, str] | None = None, create_once: bool = False, lock_until: datetime | None = None) -> str | None:
        """쓴 판의 ID(판을 남기지 않으면 `NO_VERSION`). `create_once` 인데 이미 있으면 None.
        `lock_until` 은 시간대가 있는 초 단위. 잠그지 못하는 저장소는 거절함."""

    @abstractmethod
    def bring(self, version: StoredVersion, body: bytes, sha256: str) -> None:
        """이관: 다른 저장소의 판을 이름 · ID · 시각 그대로 둠(판이 쌓이는 공간만). 이미 옮긴 판이면 아무 일도 하지 않음."""

    @abstractmethod
    def open(self, key: str, version_id: str | None = None) -> AbstractContextManager[OpenedVersion]:
        """나눠 읽을 때. 판을 적지 않으면 가장 새것. 적었으면 그 판이라고 확인된 것만 줌(`find` 와 같음)."""

    @abstractmethod
    def find(self, key: str, version_id: str | None = None) -> StoredVersion | None:
        """없다고 확인된 때만 None. 판을 적어 물었는데 그 판인지 알 수 없으면 `StorageError`."""

    @abstractmethod
    def versions(self, key: str) -> Iterator[StoredVersion]:
        """그 이름의 판을 새것부터 끝까지."""

    @abstractmethod
    def scan(self, folder: str = "", *, with_leftovers: bool = False) -> Iterator[StoredVersion]:
        """`folder`(빈 글이거나 / 로 끝남) 아래의 모든 이름의 모든 판. 한 이름의 판은 이어서, 새것부터.
        `with_leftovers` 는 남김없이 지울 때: 지운 표시와 쓰다 만 것도."""

    def live(self) -> Iterator[StoredVersion]:
        """지금 지워지지 않은 판 모두. 지운 흔적을 남기지 않는 저장소는 있는 것이 곧 지워지지 않은 것."""
        return self.scan()

    def removed(self, key: str, version_id: str) -> Removal | None:
        """그 판이 없으면 `Removal`, 있으면 None. 목록이 아니라 그 판을 직접 물음. 알 수 없으면(자리가 안 보임도) `StorageError`."""
        return None if self.find(key, version_id) else Removal()

    @abstractmethod
    def delete(self, versions: Sequence[StoredVersion]) -> None:
        """그 판들을 되돌릴 수 없게 지움. 없는 것은 지운 것으로 봄."""

    @abstractmethod
    def check(self) -> None:
        """시작할 때 이 종류의 저장소가 스스로 보는 것. 어떤 성질이 있어야 하는지는 공간이 `supports` 로 봄."""

    def ping(self) -> None:
        """저장소가 응답하는지 가볍게 확인함."""
        self.find("server-check")

    def close(self) -> None:
        return None

    def read(self, key: str, version_id: str | None = None) -> bytes:
        with self.open(key, version_id) as opened:
            return opened.read()

    def download(self, key: str, version_id: str | None, to: Path) -> None:
        """큰 파일. 받은 파일은 이 계정만 읽음."""
        with self.open(key, version_id) as opened, open(os.open(to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
            os.fchmod(file.fileno(), 0o600)
            while data := opened.read(READ_CHUNK):
                file.write(data)


def can_delete_own(storage: Storage) -> bool:
    """이 계정이 자기가 쓴 것을 지울 수 있는지 하나를 써서 지워 봄. 못 지우면 남으므로 이름 하나를 다시 씀.
    잠금 대신 쓰기 · 지우기 권한 나누기로 지키는 자리는 이것이 거짓이어야 함."""
    if (probe := storage.find(DELETE_PROBE)) is None:
        storage.put(DELETE_PROBE, b"probe", hashlib.sha256(b"probe").hexdigest(), media_type="text/plain")
        probe = storage.find(DELETE_PROBE)
    try:
        storage.delete([probe])
    except StorageAccessError:
        return False
    return True


def is_unpinned(version_id: str | None) -> bool:
    return not version_id or version_id == NO_VERSION


async def check_store(store: Any, *, timeout_s: float) -> None:
    """저장소 기동 확인을 지정한 시간 상한 안에서 실행한다."""
    async with asyncio.timeout(timeout_s):
        await asyncio.to_thread(store.check)

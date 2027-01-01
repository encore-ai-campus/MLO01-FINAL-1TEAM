"""S3 호환 저장소(RustFS · AWS S3)의 `Storage`. 파이프라인 안에서 유일하게 boto3/botocore 를 import 한다."""
import base64
import binascii
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import boto3
from botocore.config import Config as S3Config
from botocore.exceptions import BotoCoreError, ChecksumError, ClientError, FlexibleChecksumError

from rag_pipeline.config import S3_ATTEMPTS, Config
from rag_pipeline.storage.ports import (
    NO_VERSION,
    Feature,
    OpenedVersion,
    Removal,
    Storage,
    StorageAccessError,
    StorageDamagedError,
    StorageError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
    StoredVersion,
    is_unpinned,
)

TAG = "intake_id"  # `tag` 를 두는 메타데이터의 이름. 이미 쌓인 객체와 같아야 함
LOCK = "COMPLIANCE"  # GOVERNANCE 로 잠근 판은 우회해 지울 수 있음
DELETE_AT_ONCE = 1000  # S3 가 한 번에 받는 수
ANY_TYPE = "application/octet-stream"
# S3 는 판 ID 와 시각을 스스로 정하므로, 이관한 판은 이름에 적어 둠: <이름>@<마이크로초>@<판 ID>
KEPT = re.compile(r"(?P<key>.+)@(?P<at>[0-9]{17})@(?P<version>[^@/]+)")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _checksum_b64(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode()


def _checksum_hex(value: str | None) -> str | None:
    try:
        return base64.b64decode(value, validate=True).hex() if value else None
    except binascii.Error:
        return None


def _put_surely_rejected(meta: dict, status: int, code: str) -> bool:
    # SDK 재시도 뒤 거절은 앞선 시도의 저장 여부를 증명할 수 없으므로 확실한 실패로 보지 않는다.
    if meta.get("RetryAttempts") or not 400 <= status < 500:
        return False
    return status not in (408, 429) and code not in ("RequestTimeout", "RequestTimeoutException")


def _translate_s3_error(exc: Exception, *, is_put: bool = False) -> StorageError:
    cause_name = type(exc).__name__
    if isinstance(exc, (ChecksumError, FlexibleChecksumError)):
        return StorageDamagedError(str(exc), cause_name=cause_name)
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        meta = exc.response.get("ResponseMetadata", {})
        status = meta.get("HTTPStatusCode", 0)
        definitive = is_put and _put_surely_rejected(meta, status, code)
        if code in ("NoSuchKey", "NoSuchVersion", "404"):
            return StorageNotFoundError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if code in ("AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
            return StorageAccessError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if status >= 500 or not status:
            return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)
        return StorageRequestError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
    return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)


@contextmanager
def _s3_errors(*, is_put: bool = False):
    try:
        yield
    except (ClientError, BotoCoreError) as exc:
        raise _translate_s3_error(exc, is_put=is_put) from None


@dataclass(frozen=True)
class _Kept(StoredVersion):
    """이관한 판."""
    place: str = ""  # 실제로 있는 이름


def _kept_key(version: StoredVersion) -> str:
    return f"{version.key}@{(version.modified - EPOCH) // timedelta(microseconds=1):017d}@{quote(version.version_id, safe='')}"


def _listed(item: dict) -> StoredVersion:
    size = item.get("Size", 0)
    if kept := KEPT.fullmatch(item["Key"]):
        return _Kept(kept["key"], unquote(kept["version"]), size, EPOCH + timedelta(microseconds=int(kept["at"])), place=item["Key"])
    return StoredVersion(item["Key"], item["VersionId"], size, item.get("LastModified"))


def _stored(key: str, answer: dict, asked: str | None) -> StoredVersion:
    """HEAD · GET 의 답. 판을 적어 물었는데(`asked`) 그 판이라고 답하지 않으면 있는지도 어느 판인지도 모르는 것."""
    version_id = answer.get("VersionId") or NO_VERSION
    if asked and version_id != asked:
        raise StorageTransientError("The store did not confirm the requested version", cause_name="VersionUnconfirmed")
    notes = dict(answer.get("Metadata", {}))
    make = partial(_Kept, place=answer["Place"]) if "Place" in answer else StoredVersion
    return make(key, version_id, answer.get("ContentLength", 0), answer.get("LastModified"),
                tag=notes.pop(TAG, None), notes=notes, sha256=_checksum_hex(answer.get("ChecksumSHA256")),
                locked_until=answer.get("ObjectLockRetainUntilDate") if answer.get("ObjectLockMode") == LOCK else None,
                media_type=answer.get("ContentType"))


class S3Storage(Storage):
    """버킷 하나. KMS 열쇠가 있으면 모든 쓰기에 걸림."""

    def __init__(self, client: Any, bucket: str, *, kms_key_id: str | None = None) -> None:
        self.client, self.bucket, self.url = client, bucket, f"s3://{bucket}"
        self._encryption = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key_id} if kms_key_id else {}

    def close(self) -> None:
        self.client.close()

    def check(self) -> None:
        """볼 것이 없음: 공간이 묻는 성질마다 권한이 달라, 지우기만 하는 열쇠에 다른 권한을 요구하지 않음."""

    def ping(self) -> None:
        """저장소가 응답하는지 `head_object` 한 번으로 확인함. 4xx 응답은 살아 있는 것으로 보고 일시 오류만 예외로 냄."""
        try:
            with _s3_errors():
                self.client.head_object(Bucket=self.bucket, Key="server-check")
        except StorageError as exc:
            if exc.kind == "transient":
                raise

    def supports(self, feature: Feature) -> bool:
        if feature in ("versions", "pins"):
            return self._versioning() == "Enabled"
        if feature == "lock":
            lock = self._bucket_config("get_object_lock_configuration", "ObjectLockConfigurationNotFoundError")
            return lock.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") == "Enabled"
        if feature == "expire":
            return self._expires()
        return True

    def _versioning(self) -> str | None:
        with _s3_errors():
            return self.client.get_bucket_versioning(Bucket=self.bucket).get("Status")

    def _expires(self) -> bool:
        """버킷 전체에 걸린 규칙만 봄. 판을 남긴 적이 있는 버킷에서 `Expiration` 은 지운 표시만 붙이므로 지난 판을 지우는 규칙도 있어야 함."""
        rules = self._bucket_config("get_bucket_lifecycle_configuration", "NoSuchLifecycleConfiguration").get("Rules", ())
        whole = [rule for rule in rules if rule.get("Status") == "Enabled" and not rule.get("Prefix")
                 and not any(rule.get("Filter", {}).values())]
        needed = {"Expiration", "NoncurrentVersionExpiration"} if self._versioning() else {"Expiration"}
        return needed <= {action for rule in whole for action in rule}

    def _bucket_config(self, method: str, unset: str) -> dict:
        """버킷의 설정. 정하지 않았으면 빈 것."""
        with _s3_errors():
            try:
                return getattr(self.client, method)(Bucket=self.bucket)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == unset:
                    return {}
                raise

    def put(self, key: str, body: bytes | Path, sha256: str, *, media_type: str, tag: str | None = None,
            notes: Mapping[str, str] | None = None, create_once: bool = False, lock_until: datetime | None = None) -> str | None:
        request = {"Bucket": self.bucket, "Key": key, "ContentType": media_type, "ChecksumSHA256": _checksum_b64(sha256), **self._encryption}
        if metadata := ({TAG: tag} if tag else {}) | dict(notes or {}):
            request["Metadata"] = metadata
        if create_once:
            request["IfNoneMatch"] = "*"
        if lock_until:
            if lock_until.microsecond or lock_until.tzinfo is None:  # 저장소가 초에서 자르므로 돌려받은 값과 견줄 수 없게 됨
                raise ValueError("lock_until must be in whole seconds with a time zone")
            request |= {"ObjectLockMode": LOCK, "ObjectLockRetainUntilDate": lock_until}
        with _s3_errors(is_put=True):
            try:
                answer = self._send(request, body)
            except ClientError as exc:
                if "IfNoneMatch" in request and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                    return None
                raise
        return answer.get("VersionId") or NO_VERSION

    def bring(self, version: StoredVersion, body: bytes, sha256: str) -> None:
        if self._in_list(version.key, version.version_id) is None:
            self.put(_kept_key(version), body, sha256, media_type=version.media_type or ANY_TYPE, tag=version.tag, notes=version.notes, create_once=True)

    def _send(self, request: dict, body: bytes | Path) -> dict:
        if isinstance(body, bytes):
            return self.client.put_object(**request, Body=body)
        with body.open("rb") as file:
            return self.client.put_object(**request, Body=file)

    def _request(self, key: str, version_id: str | None) -> dict:
        return {"Bucket": self.bucket, "Key": key} | ({"VersionId": version_id} if version_id else {})

    def _answer(self, method: str, key: str, version_id: str | None, **options: str) -> dict:
        """버킷이 지은 판이 아니면 목록에서 이관한 판을 찾음. S3 는 모양이 다른 판 ID 에 404 가 아니라 400 을 주므로, 목록에 없으면 없는 판."""
        call = getattr(self.client, method)
        with _s3_errors():
            try:
                return call(**self._request(key, version_id), **options)
            except ClientError as exc:
                error = _translate_s3_error(exc)
        if not isinstance(error, (StorageNotFoundError, StorageRequestError)):
            raise error
        try:
            found = self._in_list(key, version_id)
        except StorageAccessError:  # 목록을 볼 권한이 없는 열쇠. "없음"이 "권한"으로 바뀌지 않게
            raise error from None
        if found is None and version_id:
            raise StorageNotFoundError(str(error), cause_name=error.cause_name)
        if not isinstance(found, _Kept):
            raise error
        with _s3_errors():
            return call(Bucket=self.bucket, Key=found.place, **options) | {
                "VersionId": found.version_id, "LastModified": found.modified, "Place": found.place}

    def _in_list(self, key: str, version_id: str | None) -> StoredVersion | None:
        """shortcut: 판을 적지 않으면 버킷이 지은 판이 먼저. 이관한 원본은 늘 판을 적어 읽음. 적지 않고 읽는 판 쌓이는 공간이 생기면 `versions` 로 고름."""
        return next((v for v in self.versions(key) if version_id in (None, v.version_id)), None)

    @contextmanager
    def open(self, key: str, version_id: str | None = None) -> Iterator[OpenedVersion]:
        answer = self._answer("get_object", key, version_id, ChecksumMode="ENABLED")
        with _s3_errors(), answer["Body"] as body:
            yield OpenedVersion(_stored(key, answer, version_id), body.read)

    def find(self, key: str, version_id: str | None = None) -> StoredVersion | None:
        try:
            return _stored(key, self._answer("head_object", key, version_id), version_id)
        except StorageNotFoundError:
            return None

    def versions(self, key: str) -> Iterator[StoredVersion]:
        """S3 는 앞자리로 찾으므로 이름이 같은 것만."""
        return (version for version in self.scan(key) if version.key == key)

    def scan(self, folder: str = "", *, with_leftovers: bool = False) -> Iterator[StoredVersion]:
        """한 이름의 판을 시각으로 세움(이관한 판은 이름 순으로 옴). 같은 시각이면 S3 가 준 차례."""
        for _, group in groupby(self._scan(folder, with_leftovers), key=lambda version: version.key):
            yield from sorted(group, key=lambda version: version.modified, reverse=True)

    def _scan(self, folder: str, with_leftovers: bool) -> Iterator[StoredVersion]:
        with _s3_errors():
            for page in self.client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=folder):
                for item in (*page.get("Versions", ()), *(page.get("DeleteMarkers", ()) if with_leftovers else ())):
                    yield _listed(item)

    def _history(self, prefix: str) -> tuple[list[dict], dict[str, str]]:
        """(판 모두, 맨 위가 삭제 표시인 객체의 이름 → 그 표시의 판 ID). 한 이름의 판과 표시는 쪽을 넘어 나뉠 수 있어 끝까지 읽음."""
        versions: list[dict] = []
        markers: dict[str, str] = {}
        with _s3_errors():
            for page in self.client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=prefix):
                versions += page.get("Versions", ())
                markers |= {item["Key"]: item["VersionId"] for item in page.get("DeleteMarkers", ()) if item.get("IsLatest")}
        return versions, markers

    def live(self) -> Iterator[StoredVersion]:
        """이관한 판은 실제 이름마다 따로 지워지므로 실제 이름으로 봄."""
        versions, markers = self._history("")
        return (_listed(item) for item in versions if item["Key"] not in markers)

    def removed(self, key: str, version_id: str) -> Removal | None:
        """표시는 지금 그 판을 덮고 있는 것만: 판 자체가 없으면 그 자리에 남은 옛 표시는 이 지움의 흔적이 아님.
        목록은 늦을 수 있어, 거기 없으면 그 판을 직접 물음."""
        versions, markers = self._history(key)
        for item in versions:
            found = _listed(item)
            if (found.key, found.version_id) == (key, version_id):
                marker = markers.get(item["Key"])
                return None if marker is None else Removal(None if is_unpinned(marker) else marker)
        return super().removed(key, version_id)

    def _objects(self, version: StoredVersion) -> list[dict[str, str]]:
        """지울 객체. 이관한 판은 그 이름의 객체 판을 모두."""
        if not isinstance(version, _Kept):
            return [{"Key": version.key, "VersionId": version.version_id}]
        objects: list[dict[str, str]] = []
        with _s3_errors():
            for page in self.client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=version.place):
                objects.extend(
                    {"Key": version.place, "VersionId": item["VersionId"]}
                    for kind in ("Versions", "DeleteMarkers")
                    for item in page.get(kind, ())
                    if item["Key"] == version.place
                )
        return objects

    def delete(self, versions: Sequence[StoredVersion]) -> None:
        """판까지 지움(버킷이 지난 판을 남겨 두어도 남지 않게)."""
        objects = [obj for v in versions for obj in self._objects(v)]
        for start in range(0, len(objects), DELETE_AT_ONCE):
            batch = objects[start:start + DELETE_AT_ONCE]
            with _s3_errors():
                errors = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True}).get("Errors")
            if errors:
                denied = all(error.get("Code") == "AccessDenied" for error in errors)
                raise (StorageAccessError if denied else StorageTransientError)(
                    f"{len(errors)} objects were not deleted", cause_name=errors[0].get("Code"))


def make_s3_client(cfg: Config, *, max_attempts: int = S3_ATTEMPTS, key: tuple[str, str] | None = None):
    """`key`(번호, 비밀)를 주지 않으면 boto3 가 환경에서 찾는 보통 열쇠."""
    chosen = dict(zip(("aws_access_key_id", "aws_secret_access_key"), key)) if key else {}
    return boto3.client("s3", endpoint_url=cfg.s3_endpoint_url, **chosen, config=S3Config(
        connect_timeout=cfg.s3_connect_timeout_s, read_timeout=cfg.s3_read_timeout_s,
        retries={"mode": "legacy", "total_max_attempts": max_attempts}))


def open_bucket(cfg: Config, bucket: str, *, max_attempts: int = S3_ATTEMPTS, key: tuple[str, str] | None = None) -> S3Storage:
    return S3Storage(make_s3_client(cfg, max_attempts=max_attempts, key=key), bucket, kms_key_id=cfg.kms_key_id)

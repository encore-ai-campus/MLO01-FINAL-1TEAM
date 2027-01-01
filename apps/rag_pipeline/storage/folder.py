"""폴더 하나의 `Storage`: 로컬 폴더, 서버가 마운트한 공유 폴더(NFS · SMB) · NAS. 앱은 보통 파일로만 읽고 씀.

- 판이 하나인 공간: 이름이 곧 파일(`content/<판>.json`). 판 ID 는 내용의 SHA-256.
- 판이 쌓이는 공간: 이름마다 폴더, 판마다 파일(`IT-FIN-001.md` → `IT-FIN-001/<판 ID>.md`). 판 ID 는 `tag`(없으면 새로 지음), 순서는 파일 서버의 수정 시각.
- 뿌리의 `.rag-store` 는 설치하는 사람이 둠. 없으면 마운트가 풀린 것으로 보고, 없는 파일을 "없음"으로 답하지 않음.
- 뿌리는 링크여도 되지만 그 안의 링크는 거절하고, NAS 가 만드는 것(`@eaDir` · `desktop.ini`)은 없는 것으로 봄.
"""
import errno
import os
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from urllib.parse import quote, unquote

from rag_pipeline.storage.folder_files import File, copy, entries, file_hash, look, look_twice
from rag_pipeline.storage.ports import (
    NO_VERSION, Feature, OpenedVersion, Storage, StorageAccessError, StorageDamagedError,
    StorageError, StorageNotFoundError, StorageRequestError, StorageTransientError, StoredVersion,
)

MARKER = ".rag-store"
PROBE = ".rag-probe"
STAGING = ".staging"
TEMP = ".tmp-"
STALE_NS = 3600 * 10**9  # 쓰기 한 번의 시간 상한보다 훨씬 김
# 우리 이름. 점으로 시작하는 것은 표시 파일이나 쓰는 중인 파일, `@` · `#` · `$` · `~` 로 시작하는 것은 NAS 와 편집기가 만드는 것
SEGMENT = re.compile(r"(?!(?:desktop\.ini|thumbs\.db|lost\+found|system volume information)$)[\w%-][^/\0]*", re.IGNORECASE)
SHA256 = re.compile(r"[0-9a-f]{64}")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
TICK = timedelta(microseconds=1)  # 판의 때를 셈하는 단위
KINDS = {errno.ENOENT: StorageNotFoundError,
         **dict.fromkeys((errno.EACCES, errno.EPERM, errno.EROFS), StorageAccessError),
         **dict.fromkeys((errno.ENAMETOOLONG, errno.EINVAL, errno.ENOTDIR, errno.EISDIR, errno.ELOOP), StorageRequestError)}


def _version_name(version_id: str) -> str:
    """판 ID → 파일 이름. S3 에서 옮겨 온 판 ID 에는 파일 이름이 될 수 없는 글자가 있을 수 있음. `unquote` 로 되돌림."""
    name = re.sub(r"[^A-Za-z0-9_.-]", lambda m: quote(m[0], safe=""), version_id)
    return f"%{ord(name[0]):02X}{name[1:]}" if name[0] in ".~" else name  # 이 둘로 시작하는 파일은 우리 것으로 보지 않음(`SEGMENT`)


class FolderStorage(Storage):
    def __init__(self, root: Path, space: str, *, versioned: bool, put_limit_s: float | None = None) -> None:
        """`space` 는 `.rag-store` 첫 줄에 적힌 이름: 다른 공간의 폴더를 잘못 적은 것을 알아챔.
        `put_limit_s` 를 넘긴 쓰기는 최종 이름에 놓지 않음: 멈췄다 이어진 마운트에서, 대조가 이미 포기한 원본이 뒤늦게 나타나지 않게."""
        self.root, self.space, self.versioned, self.put_limit_s, self.url = root, space, versioned, put_limit_s, f"file://{root}"

    # --- 성질과 확인 ------------------------------------------------------------------------------------------
    def supports(self, feature: Feature) -> bool:
        return feature == "pins" or feature == ("versions" if self.versioned else "create_once")

    def check(self) -> None:
        """표시 파일, 그리고 이 파일 시스템에서 하드 링크로 "없을 때만 쓰기"가 되는지."""
        name = self._first_line(self._marker())
        if name != self.space.encode():
            raise RuntimeError(f"{self.root / MARKER} 의 첫 줄이 {self.space} 이(가) 아닙니다. 다른 공간의 폴더인지 확인하세요")
        probe = self.root / PROBE  # 판이 있는 자리에서는 지우지 않으므로 이름 하나를 두고, 서버마다 같은 내용인지 봄
        with self._errors():
            with self._staged(name + b"\n") as temp:
                self._check_links(temp)
                self._link(temp, probe)
            # 임시 이름을 지운 뒤에 읽음: SMB 는 한 파일의 두 이름을 함께 열지 못함
            if self._first_line(probe.read_bytes()) != name:  # 둘째 줄부터는 사람이 고치는 메모
                raise RuntimeError(f"{probe} 의 내용이 {MARKER} 와 다릅니다")

    @staticmethod
    def _first_line(content: bytes) -> bytes:
        return content.split(b"\n", 1)[0].strip()

    def _check_links(self, temp: Path) -> None:
        twin = temp.with_name(TEMP + uuid.uuid4().hex)
        try:
            os.link(temp, twin)
            with suppress(FileExistsError):
                os.link(temp, twin)
                raise RuntimeError(f"{self.root} 에서 하드 링크가 이미 있는 이름을 덮어씁니다. 저장소로 쓸 수 없습니다")
        except OSError as exc:
            raise RuntimeError(f"{self.root} 에서 하드 링크를 만들 수 없습니다({exc.strerror}). 저장소로 쓸 수 없습니다") from None
        finally:
            twin.unlink(missing_ok=True)

    def ping(self) -> None:
        """표시 파일을 읽어 마운트가 살아 있는지 확인함."""
        self._marker()

    def _marker(self) -> bytes:
        try:
            return (self.root / MARKER).read_bytes()
        except FileNotFoundError:
            raise StorageTransientError(f"{self.root} has no {MARKER}: not mounted?", definitive_put_failure=True,
                                        cause_name="StoreNotMounted") from None
        except OSError as exc:
            raise self._translate(exc, definitive=True) from None

    # --- 쓰기 --------------------------------------------------------------------------------------------------
    def put(self, key: str, body: bytes | Path, sha256: str, *, media_type: str, tag: str | None = None,
            notes: Mapping[str, str] | None = None, create_once: bool = False, lock_until: datetime | None = None) -> str | None:
        """`media_type` 과 `notes` 는 둘 자리가 없어 버림(올린 이는 DB 의 접수 기록에 있음)."""
        if lock_until is not None or (create_once and self.versioned):
            raise StorageRequestError("This folder cannot do that", definitive_put_failure=True, cause_name="Unsupported")
        version_id = (tag or uuid.uuid4().hex) if self.versioned else sha256
        return version_id if self._write(key, version_id, body, sha256, create_once=create_once) else None

    def bring(self, version: StoredVersion, body: bytes, sha256: str) -> None:
        if not self.versioned:
            raise StorageRequestError("This folder keeps no versions", definitive_put_failure=True, cause_name="Unsupported")
        self._write(version.key, version.version_id, body, sha256, at=version.modified)

    def _write(self, key: str, version_id: str, body: bytes | Path, sha256: str, *, create_once: bool = False, at: datetime | None = None) -> bool:
        """`create_once` 인데 이미 있으면 False. `at` 이 없으면 때는 파일 서버가 매긴 것."""
        began = monotonic()
        self._marker()
        final = self._version_path(key, version_id) if self.versioned else self._path(key)
        placing = False
        try:
            with self._staged(body, sha256) as temp:
                self._make_folder(final.parent)
                if self.put_limit_s is not None and monotonic() - began > self.put_limit_s:
                    raise StorageTransientError("Write took too long", definitive_put_failure=True, cause_name="PutTooLate")
                if self.versioned:
                    self._set_time(temp, key, at)
                placing = True
                if not self._place(temp, final, sha256, create_once):
                    return False
            self._sync(final.parent)
        except OSError as exc:
            raise self._translate(exc, definitive=not placing) from None
        return True

    def _set_time(self, temp: Path, key: str, at: datetime | None) -> None:
        """이관이면 그 판의 때. 새 판은 가장 새 판보다 앞서지 않게 함: 파일 서버의 시계가 뒤로 가면 나중에 올린 것이 옛 판이 됨."""
        if at is not None:
            ns = (at - EPOCH) // TICK * 1000
        else:
            newest = next(iter(self._version_files(key)), None)
            if newest is None or newest.modified_ns < temp.stat().st_mtime_ns // 1000 * 1000:
                return
            ns = (newest.modified_ns // 1000 + 1) * 1000
        os.utime(temp, ns=(ns, ns))

    def _place(self, temp: Path, final: Path, sha256: str, create_once: bool) -> bool:
        if not self.versioned and not create_once:
            os.replace(temp, final)
        elif not self._link(temp, final):
            if create_once:
                return False
            if file_hash(final) != sha256:  # 같은 접수를 두 번 쓴 것이면 내용이 같아야 함
                raise StorageRequestError(f"{final.name} exists with other content", cause_name="VersionExists")
        return True

    @contextmanager
    def _staged(self, body: bytes | Path, sha256: str | None = None) -> Iterator[Path]:
        """작업용 폴더에 다 쓰고 디스크까지 내린 임시 파일. 최종 이름에는 통째로 놓여 반쪽 파일이 보이지 않음."""
        temp = self.root / STAGING / (TEMP + uuid.uuid4().hex)
        try:
            with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640), "wb") as file:
                digest = copy(body, file)
                file.flush()
                os.fsync(file.fileno())
            if sha256 not in (None, digest):
                raise StorageRequestError("Body checksum differs", definitive_put_failure=True, cause_name="BadDigest")
            self._sweep(temp)
            yield temp
        finally:
            with suppress(OSError):
                temp.unlink()

    @staticmethod
    def _sweep(own: Path) -> None:
        """쓰다 죽어 남은 임시 파일. 때는 방금 쓴 파일과 견줌(파일 서버의 시계 하나로 셈)."""
        now = own.stat().st_mtime_ns
        for file, _ in entries(own.parent, lambda name: name.startswith(TEMP)):
            if now - file.modified_ns > STALE_NS:
                file.path.unlink(missing_ok=True)  # 다른 서버가 먼저 지웠을 수 있음

    def _link(self, temp: Path, final: Path) -> bool:
        """이미 있으면 False. NFS 는 응답이 사라지면 다시 보내므로, 우리가 놓은 것인데 "이미 있음"이 올 수 있음."""
        try:
            os.link(temp, final)
        except FileExistsError:
            self._look_again(final.parent)
            return os.path.samestat(temp.stat(), final.stat())
        return True

    def _make_folder(self, folder: Path) -> None:
        for level in self._levels(folder)[1:]:
            with suppress(FileExistsError):
                level.mkdir(mode=0o750)
                self._sync(level.parent)
            look(level)  # 링크면 그 너머에 만들기 전에 거절
        self._look_again(folder)  # 다른 서버가 방금 만든 것이면 "이미 있음" 뒤에도 없는 것으로 보임

    @staticmethod
    def _sync(folder: Path) -> None:
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        except OSError as exc:
            if exc.errno != errno.EINVAL:  # 폴더를 디스크로 내리는 일이 없는 파일 시스템
                raise
        finally:
            os.close(handle)

    # --- 읽기 --------------------------------------------------------------------------------------------------
    @contextmanager
    def open(self, key: str, version_id: str | None = None) -> Iterator[OpenedVersion]:
        with self._errors():
            stored, path = self._locate(key, version_id)
            file = path.open("rb")

        def read(size: int = -1) -> bytes:
            with self._errors():
                return file.read(size)
        with file:
            yield OpenedVersion(stored, read)

    def find(self, key: str, version_id: str | None = None) -> StoredVersion | None:
        try:
            with self._errors():
                return self._locate(key, version_id)[0]
        except StorageNotFoundError:
            return None

    def _levels(self, folder: Path) -> list[Path]:
        """뿌리부터 `folder` 까지."""
        return [p for p in reversed((folder, *folder.parents)) if p.is_relative_to(self.root)]

    def _look_again(self, folder: Path) -> None:
        """뿌리에서 `folder` 까지 하나씩 엶. NFS 는 폴더를 열 때만 서버에 다시 물으므로, 그냥 찾으면 다른 서버가 방금 쓴 것을
        수십 초 동안 "없음"으로 답함(이름으로 바로 찾아도 같음)."""
        for level in self._levels(folder):
            if level != self.root and look_twice(level) is None:
                return
            with suppress(NotADirectoryError):
                os.close(os.open(level, os.O_RDONLY))

    def _locate(self, key: str, version_id: str | None) -> tuple[StoredVersion, Path]:
        """판을 적으면 목록이 아니라 이름으로 바로 찾음."""
        if self.versioned and version_id is None:
            file = next(iter(self._version_files(key)), None)
        else:
            path = self._version_path(key, version_id) if self.versioned else self._path(key)
            self._look_again(path.parent)
            file = look_twice(path)
        if file is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), key)
        stored = self._stored(key, file, None if self.versioned else file_hash(file.path))
        if version_id not in (None, stored.version_id):
            if SHA256.fullmatch(version_id):  # 우리가 지은 판 ID 는 내용의 해시라, 없어진 것이 아니라 내용이 바뀐 것
                raise StorageDamagedError(f"{key} has other content than version {version_id}", cause_name="ValueError")
            raise FileNotFoundError(errno.ENOENT, "No such version", key)
        return stored, file.path

    def _stored(self, key: str, file: File, sha256: str | None = None) -> StoredVersion:
        """판이 하나인 공간의 목록에서는 내용을 읽지 않아 판 ID 를 모름(`NO_VERSION`)."""
        modified = EPOCH + timedelta(microseconds=file.modified_ns // 1000)
        if not self.versioned:
            return StoredVersion(key, sha256 or NO_VERSION, file.size, modified)
        version_id = unquote(file.path.stem)
        return StoredVersion(key, version_id, file.size, modified, tag=version_id)

    def versions(self, key: str) -> Iterator[StoredVersion]:
        with self._errors():
            self._marker()
            if self.versioned:
                yield from [self._stored(key, file) for file in self._version_files(key)]
                return
            self._look_again(self._path(key).parent)
            if file := look_twice(self._path(key)):
                yield self._stored(key, file)

    def scan(self, folder: str = "", *, with_leftovers: bool = False) -> Iterator[StoredVersion]:
        with self._errors():
            self._marker()
            top = self._path(folder.rstrip("/")) if folder else self.root
            self._look_again(top)
            yield from self._walk(top, folder, with_leftovers)

    def _walk(self, folder: Path, prefix: str, with_leftovers: bool) -> Iterator[StoredVersion]:
        """`with_leftovers` 는 지우려는 것이므로, 지울 것이 아직 없어도 지울 수 없는 폴더면 바로 알림."""
        def ours(name: str) -> bool:
            return (with_leftovers and name not in (MARKER, PROBE)) if name.startswith(".") else bool(SEGMENT.fullmatch(name))
        files = []
        for file, is_dir in entries(folder, ours):
            if is_dir and not file.name.startswith("."):
                yield from self._walk(file.path, f"{prefix}{file.name}/", with_leftovers)
            elif not is_dir and (prefix or not self.versioned):  # 판은 이름마다의 폴더 안에만 있음
                files.append(file)
        if files and with_leftovers and not os.access(folder, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "Cannot delete in this folder", prefix)
        if self.versioned:  # 끝이 다른 이름은 폴더를 같이 씀(a.md · a.txt)
            files.sort(key=lambda file: file.path.suffix)
        for file in files:
            yield self._stored(prefix.rstrip("/") + file.path.suffix if self.versioned else prefix + file.name, file)

    # --- 지우기 -----------------------------------------------------------------------------------------------
    def delete(self, versions: Sequence[StoredVersion]) -> None:
        """비는 폴더는 둠: 다른 서버가 그 안에 쓰려는 참일 수 있음."""
        with self._errors():
            self._marker()
            for version in versions:
                with suppress(FileNotFoundError):
                    self._deletable(version).unlink()

    def _deletable(self, version: StoredVersion) -> Path:
        if version.version_id != NO_VERSION:
            return self._locate(version.key, version.version_id)[1]
        folder, _, name = version.key.rpartition("/")  # `scan` 이 알려 준 이름. 쓰다 만 것은 점으로 시작함
        if name in ("", ".", ".."):
            raise StorageRequestError(f"Not a storage key: {version.key!r}", cause_name="ValueError")
        parent = self._path(folder) if folder else self.root
        self._look_again(parent)
        return parent / name

    # --- 이름과 오류 ------------------------------------------------------------------------------------------
    def _path(self, key: str) -> Path:
        if not all(SEGMENT.fullmatch(part) for part in key.split("/")):
            raise StorageRequestError(f"Not a storage key: {key!r}", definitive_put_failure=True, cause_name="ValueError")
        return self.root / key

    def _version_path(self, key: str, version_id: str) -> Path:
        path = self._path(key)
        return path.with_suffix("") / (_version_name(version_id) + path.suffix)

    def _version_files(self, key: str) -> list[File]:
        path = self._path(key)
        self._look_again(path.with_suffix(""))
        return [file for file, _ in entries(path.with_suffix(""), lambda name: bool(SEGMENT.fullmatch(name))) if file.path.suffix == path.suffix]

    @contextmanager
    def _errors(self) -> Iterator[None]:
        try:
            yield
        except OSError as exc:
            raise self._translate(exc) from None

    def _translate(self, exc: OSError, *, definitive: bool = False) -> StorageError:
        """없는 파일은 마운트가 살아 있을 때만 "없음". 아니면 다시 시도하게 일시."""
        if exc.errno == errno.ENOENT:
            self._marker()
        cause = errno.errorcode.get(exc.errno, type(exc).__name__)
        return KINDS.get(exc.errno, StorageTransientError)(str(exc), definitive_put_failure=definitive, cause_name=cause)

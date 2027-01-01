"""폴더 저장소가 파일을 보는 법. 마운트한 폴더에서는 이 서버의 캐시가 늦을 수 있어, "없음"을 한 번에 믿지 않음."""
import errno
import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, NamedTuple

from rag_pipeline.storage.ports import READ_CHUNK


class File(NamedTuple):
    """차례가 곧 오래된 것부터(같은 때면 이름 순)."""
    modified_ns: int
    name: str
    size: int
    path: Path


def look(path: Path) -> File | None:
    """링크면 따라가지 않고 거절함: 저장소의 폴더 밖을 읽고 쓰고 지우게 됨."""
    try:
        info = path.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, "Links are not followed inside a store", str(path))
    return File(info.st_mtime_ns, path.name, info.st_size, path)


def look_twice(path: Path) -> File | None:
    """"없음"은 목록으로 한 번 더 확인함: SMB 는 없던 이름을 1초쯤 기억하고, 목록을 읽어야 잊음.
    목록에는 있는데 열리지 않으면 이 서버의 캐시가 늦은 것이므로 없다고 하지 않음(`ESTALE` 은 일시 오류)."""
    if (file := look(path)) is not None:
        return file
    try:
        listed = path.name in os.listdir(path.parent)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if listed and (file := look(path)) is None:
        raise OSError(errno.ESTALE, "Listed but cannot be opened yet", str(path))
    return file


def entries(folder: Path, wanted: Callable[[str], bool]) -> list[tuple[File, bool]]:
    """폴더 안에서 이름이 맞는 것의 (파일, 폴더인지), 새것부터. 읽는 사이에 없어진 것은 빼고, 아직 없는 폴더는 빈 것."""
    found = []
    try:
        with os.scandir(folder) as listing:
            found = [(file, entry.is_dir(follow_symlinks=False)) for entry in listing
                     if wanted(entry.name) and (file := look(folder / entry.name))]
    except (FileNotFoundError, NotADirectoryError):
        pass
    return sorted(found, reverse=True)


def file_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def copy(body: bytes | Path, file: BinaryIO) -> str:
    if isinstance(body, bytes):
        file.write(body)
        return hashlib.sha256(body).hexdigest()
    digest = hashlib.sha256()
    with body.open("rb") as source:
        while data := source.read(READ_CHUNK):
            digest.update(data)
            file.write(data)
    return digest.hexdigest()

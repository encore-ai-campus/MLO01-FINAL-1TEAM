"""이관할 폴더에서 파일을 찾아 읽음(`batch_import`). 폴더에는 아무것도 쓰지 않음."""
import asyncio
import os
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.guides import GUIDES
from rag_pipeline.convert.package import check_format
from rag_pipeline.convert.process import convert
from rag_pipeline.original import text_of, unpack
from rag_pipeline.upload_file import UploadedFile
from rag_shared.policy_settings.upload_formats import UploadFormatsPolicy
from rag_shared.processing import read_source
from rag_shared.source_check import TITLE_MAX
from rag_shared.upload_formats import MARKDOWN, save_as, shown

_TITLE_LINE = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.M)


class CannotImport(Exception):
    """이 파일은 넣지 못함. 까닭은 부른 사람에게 보임."""


@dataclass(frozen=True)
class SourceFile:
    path: str  # 폴더부터의 상대 경로. 맥이 풀어 쓴 한글도 모아 쓴 글자로 맞춤: 옮긴 서버가 바뀌어도 같은 파일
    file: Path


@dataclass(frozen=True)
class ImportedText:
    """파일 하나에서 읽은 것."""
    title: str
    body: str  # 분류할 때 볼 글
    folders: tuple[str, ...]
    uploaded: UploadedFile

    def is_in(self, stored: bytes) -> bool:
        """앞서 넣은 원본이 이 파일인지. 그때 서버가 쓴 머리말은 뺌."""
        original = unpack(stored)
        if self.uploaded.source_format != MARKDOWN:
            return original.file == self.uploaded.data
        return original.source_format == MARKDOWN and read_source(original.text).body == self.uploaded.text.strip()


def find_files(root: Path) -> tuple[list[SourceFile], list[str]]:
    """(파일, 읽지 못한 폴더). 링크는 따라가지 않음: 폴더 밖의 파일이 딸려 오지 않게. 점으로 시작하는 것은 운영체제와 편집기의 것."""
    unread: list[str] = []
    found = []
    for folder, folders, names in os.walk(root, onerror=lambda exc: unread.append(_relative(root, Path(exc.filename)))):
        folders[:] = [name for name in folders if not name.startswith(".")]
        found += [Path(folder, name) for name in names if not name.startswith((".", "~$"))]
    files = [SourceFile(_relative(root, file), file) for file in found if file.is_file() and not file.is_symlink()]
    return sorted(files, key=lambda f: f.path), sorted(unread)


def _relative(root: Path, file: Path) -> str:
    return unicodedata.normalize("NFC", file.relative_to(root).as_posix())


async def read_file(source: SourceFile, formats: UploadFormatsPolicy, max_bytes: int) -> ImportedText:
    suffix = source.file.suffix.lower()
    kind = suffix.removeprefix(".")
    if kind not in formats.allowed:
        raise CannotImport(f"{shown(formats.allowed)} 만 받습니다. {save_as(suffix, formats.allowed)}".strip())
    try:
        if source.file.stat().st_size > max_bytes:
            raise CannotImport(f"{max_bytes:,}바이트를 넘습니다")
        data = await asyncio.to_thread(source.file.read_bytes)
    except OSError as exc:
        raise CannotImport(f"파일을 읽지 못했습니다({type(exc).__name__})") from None
    uploaded, body = await _text(data, kind, formats)
    heading = _TITLE_LINE.search(body)
    # 큰따옴표는 머리말에 쓰지 못하는 글자
    title = (heading[1] if heading else Path(source.path).stem).replace('"', "'").strip()[:TITLE_MAX]
    return ImportedText(title, body, Path(source.path).parts[:-1], uploaded)


async def _text(data: bytes, kind: str, formats: UploadFormatsPolicy) -> tuple[UploadedFile, str]:
    if kind == MARKDOWN:
        return _markdown(data)
    try:
        await asyncio.to_thread(check_format, data, kind)
        done = await convert(data, kind, Limits(formats.max_pages, formats.timeout_seconds))
    except ConvertError as exc:
        raise CannotImport(GUIDES.get(exc.code, exc.code)) from None
    return UploadedFile(kind, data), done.markdown


def _markdown(data: bytes) -> tuple[UploadedFile, str]:
    try:
        text = text_of(data)
    except UnicodeDecodeError:
        raise CannotImport("UTF-8 이 아닌 파일입니다") from None
    if text.startswith("---"):
        raise CannotImport("머리말이 있는 파일입니다. 업로드 화면으로 올립니다")
    if not text.strip():
        raise CannotImport("글이 없습니다")
    return UploadedFile(MARKDOWN, data, text), text


def same_name_twice(files: Collection[SourceFile]) -> set[str]:
    """글자를 맞추니 이름이 같아진 파일: 어느 것이 앞서 넣은 것인지 알 수 없음."""
    seen: set[str] = set()
    return {f.path for f in files if f.path in seen or seen.add(f.path)}

"""올린 파일 하나를 형식에 맞게 읽음(접수의 첫 부분). 권한 · 머리말 · 저장은 `ingestion`.

확장자는 본문을 읽기 전에, 내용은 다 읽은 뒤에 봄. 바꿀 형식은 압축 목록과 앞부분만 보고, 글로 바꾸는 일은 워커가 함.
"""
import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from starlette.datastructures import UploadFile

from rag_pipeline.convert.errors import ConvertError
from rag_pipeline.convert.guides import GUIDES
from rag_pipeline.convert.package import check_format
from rag_pipeline.original import Original, pack
from rag_shared.source_header import invalid
from rag_shared.upload_formats import MARKDOWN, shown

SAVE_AS = {".hwp": "한글에서 HWPX(.hwpx)로 저장해 올려 주세요.", ".doc": "Word 에서 DOCX(.docx)로 저장해 올려 주세요."}


@dataclass(frozen=True)
class UploadedFile:
    source_format: str
    data: bytes  # 올린 그대로
    text: str = ""  # Markdown 이면 그 글. 바꿀 형식이면 비어 있고 머리말은 화면 입력으로 씀

    def stored(self, text: str, *, rewritten: bool) -> bytes:
        """원천에 넣을 바이트. 머리말을 고치지 않은 Markdown 은 올린 바이트 그대로(재설계 v0.6 결정 27)."""
        if self.source_format == MARKDOWN and not rewritten:
            return self.data
        return pack(Original(text, self.source_format, self.data))


def upload_format(file: Any, allowed: Collection[str]) -> str:
    """확장자로 고른 형식. 파일이 아니거나 회사가 받지 않는 형식이면 422."""
    suffix = PurePosixPath(file.filename or "").suffix.lower() if isinstance(file, UploadFile) else ""
    name = suffix.removeprefix(".")
    if name not in allowed:
        raise invalid(["DATA:INVALID_VALUE:file"], f"{shown(allowed)} 파일 하나를 올립니다. {SAVE_AS.get(suffix, '')}".strip())
    return name


async def read_upload(file: UploadFile, source_format: str) -> UploadedFile:
    data = await file.read()
    if source_format == MARKDOWN:
        try:
            return UploadedFile(source_format, data, data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n"))
        except UnicodeDecodeError:
            raise invalid(["DATA:INVALID_VALUE:file"], "UTF-8 이 아닌 파일입니다.") from None
    try:
        await asyncio.to_thread(check_format, data, source_format)
    except ConvertError as e:
        raise invalid([e.code], GUIDES[e.code]) from None
    return UploadedFile(source_format, data)

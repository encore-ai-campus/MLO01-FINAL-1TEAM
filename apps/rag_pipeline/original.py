"""원천 객체의 모양. 키는 형식과 관계없이 `{doc_id}.md` 하나(경계 계약 5.5)이고, 원본을 넣고 꺼내는 자리는 모두 여기를 부름.

- Markdown: 글 그대로(머리말 + 본문).
- 그 밖의 형식: 머리말 + `0xFF` + 올린 파일 그대로. UTF-8 글에는 `0xFF` 가 없어 첫 `0xFF` 에서 정확히 갈라지고,
  이 모양을 모르는 옛 워커는 글로 풀지 못해 실패로 닫힌다. 형식은 머리말의 마지막 줄에 서버가 적는다.
"""
import re
from dataclasses import dataclass

from rag_shared.upload_formats import CONVERTED, HEADER_KEY, MARKDOWN

_SPLIT = b"\xff"
_END = "---\n"
_FORMAT_LINE = re.compile(rf'{HEADER_KEY}: "({"|".join(CONVERTED)})"\n{_END}\Z')


@dataclass(frozen=True)
class Original:
    text: str  # 머리말과 본문. 바꿀 형식이면 머리말만(형식 줄은 뺌)
    source_format: str = MARKDOWN
    file: bytes = b""  # 바꿀 형식의 올린 파일


def text_of(data: bytes) -> str:
    """UTF-8 글. BOM 을 떼고 줄바꿈을 맞춤. 다른 인코딩이면 `UnicodeDecodeError`."""
    return data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def pack(original: Original) -> bytes:
    if original.source_format == MARKDOWN:
        return original.text.encode("utf-8")
    header = f'{original.text.removesuffix(_END)}{HEADER_KEY}: "{original.source_format}"\n{_END}'
    return header.encode("utf-8") + _SPLIT + original.file


def unpack(data: bytes) -> Original:
    """약속한 모양이 아니면 `ValueError`."""
    head, split, file = data.partition(_SPLIT)
    text = text_of(head)
    if not split:
        return Original(text)
    line = _FORMAT_LINE.search(text)
    if line is None:
        raise ValueError("원본의 형식을 읽을 수 없습니다")
    return Original(text[:line.start()] + _END, line[1], file)

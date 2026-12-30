"""올릴 수 있는 문서 형식. 형식의 이름 · 확장자 · 보여 줄 이름 · 원천 객체의 파일 종류는 여기서만 정함.

`md` 는 올린 글을 그대로 쓰고, 나머지는 문서 처리 워커가 글로 바꾼다(`CONVERTED`).
"""
from dataclasses import dataclass
from typing import Literal

FormatName = Literal["md", "docx", "hwpx", "pdf"]
MARKDOWN: FormatName = "md"
HEADER_KEY = "source_format"  # 원본 머리말에 서버만 적는 칸. 올린 파일에 있으면 받지 않음(`validate_source`)


@dataclass(frozen=True)
class UploadFormat:
    name: FormatName  # 확장자와 같음. 설정 · DB · 감사 상세에 적는 값
    label: str  # 화면과 오류 글에 보일 이름
    media_type: str = "application/octet-stream"  # 원천 객체의 파일 종류. 바꿀 형식은 머리말과 파일을 함께 넣어 그대로는 열리지 않음
    old_suffix: str = ""  # 받지 않는 옛 형식의 확장자. 이 형식으로 저장해 올리라고 안내함
    save_as: str = ""


FORMATS: dict[str, UploadFormat] = {f.name: f for f in (
    UploadFormat("md", "Markdown", "text/markdown; charset=utf-8"),
    UploadFormat("docx", "Word", old_suffix=".doc", save_as="Word 에서 DOCX(.docx)로 저장해 올려 주세요."),
    UploadFormat("hwpx", "한글(HWPX)", old_suffix=".hwp", save_as="한글에서 HWPX(.hwpx)로 저장해 올려 주세요."),
    UploadFormat("pdf", "PDF"),
)}
CONVERTED = tuple(name for name in FORMATS if name != MARKDOWN)


def shown(names) -> str:
    """`Markdown(.md) · Word(.docx)` 처럼 보여 줄 글."""
    return " · ".join(f"{FORMATS[name].label}(.{name})" for name in names)


def save_as(suffix: str, allowed) -> str:
    """옛 확장자의 안내. 바꿔 저장할 형식을 회사가 받지 않으면 빈 글."""
    return next((FORMATS[name].save_as for name in allowed if suffix and FORMATS[name].old_suffix == suffix), "")

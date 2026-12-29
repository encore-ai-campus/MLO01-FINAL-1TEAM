"""파일 바이트 → 바뀐 글과 경고. 별도 프로세스 안(`child.py`)과 시험에서 부름."""
from typing import TYPE_CHECKING

from rag_pipeline.convert.copy_ban import check_marks
from rag_pipeline.convert.docx import read_docx
from rag_pipeline.convert.errors import Converted, ConvertError, Limits, Notices
from rag_pipeline.convert.hwpx import read_hwpx
from rag_pipeline.convert.markdown import write
from rag_pipeline.convert.package import Package, check_format

if TYPE_CHECKING:
    from rag_pipeline.convert.scans import Pictures

_PACKAGED = {"docx": read_docx, "hwpx": read_hwpx}


def run(data: bytes, kind: str, limits: Limits, pictures: "Pictures | None" = None) -> Converted:
    """`pictures` 가 없으면 스캔한 쪽을 읽지 않음."""
    check_format(data, kind)
    notices, ledger = Notices(), None
    if kind == "pdf":
        from rag_pipeline.convert.pdf import read_pdf  # Word · 한글에는 PDF 도구를 올리지 않음
        blocks = read_pdf(data, limits, notices, pictures)
    else:
        found, ledger = _PACKAGED[kind](Package(data, limits.max_xml_bytes), notices)
        blocks = list(found)
        check_marks(notices.margins, limits.copy_ban or ())
    written = write(blocks, notices)
    if ledger:
        ledger.check(written.everything)
    if not written.markdown.strip():
        raise ConvertError("EMPTY")
    return Converted(written.markdown, notices.codes(), "\n".join(notices.left_out), notices.is_unread)

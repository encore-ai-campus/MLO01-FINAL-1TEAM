"""파일 바이트 → 바뀐 글과 경고. 별도 프로세스 안(`child.py`)과 시험에서 부름."""
from rag_pipeline.convert.docx import read_docx
from rag_pipeline.convert.errors import Converted, ConvertError, Limits, Notices
from rag_pipeline.convert.hwpx import read_hwpx
from rag_pipeline.convert.markdown import write
from rag_pipeline.convert.package import Package, check_format

_PACKAGED = {"docx": read_docx, "hwpx": read_hwpx}


def run(data: bytes, kind: str, limits: Limits) -> Converted:
    check_format(data, kind)
    notices = Notices()
    found, ledger = _PACKAGED[kind](Package(data, limits.max_xml_bytes), notices)
    written = write(list(found), notices)
    ledger.check(written.everything)
    if not written.markdown.strip():
        raise ConvertError("EMPTY")
    return Converted(written.markdown, notices.codes())

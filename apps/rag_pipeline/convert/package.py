"""압축된 문서(.docx · .hwpx)를 엶. 형식 가리기, 암호 · 문서 보안 알아보기, 푼 크기를 세며 읽기.

`check_format` 은 접수 때도 부를 수 있게 XML 을 거의 풀지 않습니다(암호를 보는 작은 목록 하나만).
"""
import io
import zipfile
import zlib
from collections.abc import Iterator
from xml.etree.ElementTree import Element

from rag_pipeline.convert.errors import MAX_XML_BYTES, ConvertError
from rag_pipeline.convert.xml_read import Budget, elements

MAX_FILES = 3000  # 압축 안의 파일 수. 그림이 많은 규정집도 수백 개
_ENTRY = b"PK\x01\x02"  # 압축 목록의 한 줄마다 붙는 표시
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # 옛 .doc · .hwp, 그리고 암호 걸린 .docx
_ENCRYPTED_OLE = "EncryptedPackage".encode("utf-16-le")
_DRM = (b"DRMONE", b"SCDSA", b"<DOCUMENT SAFER", b"MarkAny")  # 문서 보안 제품이 파일 앞에 붙이는 표시
_MANIFEST = "META-INF/manifest.xml"
MAX_MANIFEST_BYTES = 256 << 10  # 접수 앱이 직접 읽는 유일한 XML 이라 작게. 실물은 수백 바이트
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, ValueError, OSError, KeyError)


def check_format(data: bytes, wanted: str) -> None:
    """`wanted`(docx · hwpx · pdf) 파일이 맞고 잠겨 있지 않으면 그냥 돌아오고, 아니면 `ConvertError`."""
    head = data[:1024]
    if data.startswith(_OLE):
        raise ConvertError("ENCRYPTED" if _ENCRYPTED_OLE in data else "FORMAT_MISMATCH")
    if any(mark in head for mark in _DRM):
        raise ConvertError("ENCRYPTED")
    if wanted == "pdf":
        if b"%PDF-" not in head:
            raise ConvertError("FORMAT_MISMATCH")
        return
    package = Package(data)
    if package.kind != wanted:
        raise ConvertError("FORMAT_MISMATCH")
    package.refuse_encrypted()


class Package:
    def __init__(self, data: bytes, max_xml_bytes: int = MAX_XML_BYTES):
        if not data.startswith(b"PK\x03\x04"):
            raise ConvertError("FORMAT_MISMATCH")
        if data.count(_ENTRY) > MAX_FILES:  # 목록을 읽기 전에 셈: 적힌 파일 수는 거짓일 수 있음
            raise ConvertError("TOO_LARGE")
        self.budget = Budget(max_xml_bytes)
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
        except _ZIP_ERRORS:
            raise ConvertError("BROKEN") from None
        self.names = self._zip.namelist()
        if len(set(self.names)) != len(self.names):  # 같은 이름이 둘이면 프로그램마다 다른 글을 보여 줌
            raise ConvertError("BROKEN")

    @property
    def kind(self) -> str | None:
        if "word/document.xml" in self.names:
            return "docx"
        if "mimetype" in self.names and self._first_bytes("mimetype").strip() == b"application/hwp+zip":
            return "hwpx"
        return None

    def refuse_encrypted(self) -> None:
        """압축 자체의 암호와, 압축은 멀쩡하지만 안의 파일이 잠긴 한글 문서(목록에 `encryption-data` 가 있음)."""
        if any(info.flag_bits & 1 for info in self._zip.infolist()):
            raise ConvertError("ENCRYPTED")
        if _MANIFEST in self.names and any(
                el.tag.endswith(":encryption-data") for unit in self.elements(_MANIFEST, 2, Budget(MAX_MANIFEST_BYTES)) for el in unit.iter()):
            raise ConvertError("ENCRYPTED")

    def elements(self, name: str, depth: int, budget: Budget | None = None) -> Iterator[Element]:
        """`name` 의 XML 에서 `depth` 깊이의 요소를 하나씩. `budget` 이 없으면 문서 전체의 상한에서 뺌."""
        try:
            with self._zip.open(name) as raw:
                yield from elements(raw, depth, budget or self.budget)
        except _ZIP_ERRORS:
            raise ConvertError("BROKEN") from None
        except RuntimeError as e:  # zipfile 은 암호 걸린 파일을 RuntimeError 로 알림
            raise ConvertError("FAILED" if isinstance(e, RecursionError) else "ENCRYPTED") from None

    def optional(self, name: str, depth: int) -> Iterator[Element]:
        """없을 수도 있는 부분."""
        return self.elements(name, depth) if name in self.names else iter(())

    def _first_bytes(self, name: str) -> bytes:
        try:
            with self._zip.open(name) as raw:
                return raw.read(64)
        except (*_ZIP_ERRORS, RuntimeError):
            raise ConvertError("BROKEN") from None

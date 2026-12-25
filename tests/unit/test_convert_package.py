"""압축 열기와 XML 흘려 읽기: 형식 가리기, 잠긴 파일, 나쁜 압축과 나쁜 XML."""
import io
import struct
import zipfile

import pytest
from convert_files import W, docx, hwpx, packed

from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.package import MAX_FILES, Package, check_format

MANIFEST = '<odf:manifest xmlns:odf="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"><odf:file-entry full-path="Contents/section0.xml">{}</odf:file-entry></odf:manifest>'


def code(call, *args):
    with pytest.raises(ConvertError) as e:
        call(*args)
    return e.value.code.removeprefix("DATA:CONVERT_")


def body(xml, limit=1 << 20):
    data = packed({"word/document.xml": xml})
    return ["".join(el.itertext()) for el in Package(data, limit).elements("word/document.xml", 3)]


def document(inner, head='<?xml version="1.0"?>'):
    return f"{head}<w:document {W}><w:body>{inner}</w:body></w:document>"


def test_each_format_is_told_apart_by_its_contents():
    xlsx = packed({"[Content_Types].xml": "<a/>", "xl/workbook.xml": "<a/>"})
    check_format(docx("가"), "docx")
    check_format(hwpx("가"), "hwpx")
    check_format(b"%PDF-1.7\n", "pdf")
    for data, wanted in ((docx("가"), "hwpx"), (hwpx("가"), "docx"), (docx("가"), "pdf"), (b"%PDF-1.7\n", "docx"), (xlsx, "docx"), (xlsx, "hwpx"),
                         ("# 글".encode(), "docx"), (b"", "pdf")):
        assert code(check_format, data, wanted) == "FORMAT_MISMATCH"


def test_locked_files_are_reported_as_encrypted():
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600
    assert code(check_format, ole + "EncryptedPackage".encode("utf-16-le"), "docx") == "ENCRYPTED"
    assert code(check_format, ole, "docx") == "FORMAT_MISMATCH"  # 옛 .doc · .hwp 의 확장자만 바꿈
    assert code(check_format, b"\x9b DRMONE  This Document is encrypted", "pdf") == "ENCRYPTED"
    assert code(check_format, hwpx("가", **{"META-INF__manifest": MANIFEST.format("<odf:encryption-data/>")}), "hwpx") == "ENCRYPTED"
    check_format(hwpx("가", **{"META-INF__manifest": MANIFEST.format("")}), "hwpx")
    flagged = bytearray(docx("가"))
    flagged[flagged.rfind(b"PK\x01\x02") + 8] |= 1
    assert code(check_format, bytes(flagged), "docx") == "ENCRYPTED"


def test_the_list_of_locked_files_is_read_only_up_to_a_small_size():
    data = hwpx("가", **{"META-INF__manifest": MANIFEST.format("<a/>" * 100_000)})
    assert len(data) < 5_000
    assert code(check_format, data, "hwpx") == "TOO_LARGE"


def test_unpacked_size_is_counted_not_trusted():
    data = packed({"word/document.xml": document("<w:p><w:r><w:t>가</w:t></w:r></w:p>" * 20_000)})
    assert code(lambda: list(Package(data, 100_000).elements("word/document.xml", 3))) == "TOO_LARGE"
    raw = bytearray(data)
    for at in (22, raw.rfind(b"PK\x01\x02") + 24):
        raw[at:at + 4] = struct.pack("<I", 1000)  # 목록에는 1,000바이트라고 적음: 그만큼만 풀리고 검사값이 어긋남
    assert code(lambda: list(Package(bytes(raw), 100_000).elements("word/document.xml", 3))) == "BROKEN"


def test_size_limit_is_shared_by_all_parts():
    package = Package(packed({"word/document.xml": document("가" * 300), "word/styles.xml": document("가" * 300)}), 2500)
    list(package.elements("word/document.xml", 3))
    assert code(lambda: list(package.elements("word/styles.xml", 3))) == "TOO_LARGE"


def test_too_many_files_and_duplicate_names_are_refused():
    assert code(Package, packed({f"{i}.xml": "" for i in range(MAX_FILES + 1)})) == "TOO_LARGE"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z, pytest.warns(UserWarning):
        z.writestr("word/document.xml", "<a/>")
        z.writestr("word/document.xml", "<b/>")
    assert code(Package, out.getvalue()) == "BROKEN"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("dtd", ['<!DOCTYPE d [<!ENTITY m "12만원">]>', '<!DOCTYPE d [<!ENTITY m SYSTEM "file:///etc/hosts">]>', '<!DOCTYPE d SYSTEM "http://127.0.0.1:9/x.dtd">'])
def test_doctype_is_refused_in_any_encoding(dtd, encoding):
    xml = document("<w:p>&m;</w:p>" if "ENTITY" in dtd else "<w:p>가</w:p>", f'<?xml version="1.0" encoding="{encoding}"?>{dtd}')
    assert code(body, xml.encode(encoding)) == "UNSAFE_XML"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("size", [20_000, 40_000, 1_000_000])
def test_doctype_behind_a_long_comment_is_refused(size, encoding):
    xml = document("<w:p>&m;</w:p>", f'<?xml version="1.0" encoding="{encoding}"?><!--{"a" * size}--><!DOCTYPE d [<!ENTITY m "12만원">]>')
    assert code(body, xml.encode(encoding), 1 << 23) == "UNSAFE_XML"


def test_plain_xml_reads_in_any_encoding():
    xml = document("<w:p>가나다</w:p><w:p>라</w:p>", '<?xml version="1.0" encoding="utf-16"?>')
    assert body(xml.encode("utf-16")) == ["가나다", "라"]


def test_broken_zip_xml_and_deep_nesting():
    assert code(body, "<w:document") == "BROKEN"
    assert code(body, document("<w:p>" * 300 + "</w:p>" * 300)) == "BROKEN"
    good = docx("가" * 3000)
    assert code(check_format, good[:len(good) // 2], "docx") == "BROKEN"


def test_strict_word_files_use_the_same_short_names():
    xml = document("<w:p>가</w:p>").replace("http://schemas.openxmlformats.org/wordprocessingml/2006/main", "http://purl.oclc.org/ooxml/wordprocessingml/main")
    assert [el.tag for el in Package(packed({"word/document.xml": xml})).elements("word/document.xml", 3)] == ["w:p"]


def test_notices_hold_only_code_count_and_pages():
    notices = Notices()
    notices.add("IMAGE", 2, 7)
    notices.add("IMAGE", 1, 3)
    notices.add("RUBY")
    notices.add("COMMENT", 0)
    assert notices.codes() == ("WARN:CONVERT_IMAGE:3:p3,p7", "WARN:CONVERT_RUBY:1")

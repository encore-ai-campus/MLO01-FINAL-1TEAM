"""원천 객체의 모양: 넣은 파일이 바이트까지 그대로 나오고, 약속한 모양이 아니면 열리지 않음."""
import pytest

from rag_pipeline.original import Original, pack, unpack
from rag_shared.upload_formats import CONVERTED, FORMATS
from rag_shared.version_header import parse_source

HEADER = '---\ndoc_id: "IT-FIN-008"\ntitle: "지출결의서"\n---\n'


@pytest.mark.parametrize("name", CONVERTED)
@pytest.mark.parametrize("file", [b"", b"PK\x03\x04\xff\xff\x00", bytes(range(256)) * 3, b"\xff---\nsource_format: \"pdf\"\n---\n"])
def test_the_file_comes_back_byte_for_byte(name, file):
    original = Original(HEADER, name, file)
    assert unpack(pack(original)) == original
    assert parse_source(pack(original).partition(b"\xff")[0].decode())[0]["source_format"] == name  # 형식은 머리말의 한 칸
    with pytest.raises(UnicodeDecodeError):  # 이 모양을 모르는 옛 워커의 읽기
        pack(original).decode("utf-8-sig")


def test_markdown_is_the_text_itself_and_reads_like_before():
    text = HEADER + "# 지출\r\n본문\n"
    assert pack(Original(text)) == text.encode()
    assert unpack(b"\xef\xbb\xbf" + text.encode()) == Original(HEADER + "# 지출\n본문\n")


@pytest.mark.parametrize("data", [
    HEADER.encode() + b"\xff%PDF-", b"\xff%PDF-", "\ufeff".encode("utf-16-le") + "글".encode("utf-16-le"), "글".encode("cp949"),
    HEADER.replace("---\n", 'source_format: "hwp"\n---\n', 2).encode() + b"\xff", b'---\nsource_format: "pdf"\n---\n\xb0\xff%PDF-'])
def test_other_shapes_do_not_open(data):
    with pytest.raises(ValueError):
        unpack(data)


def test_only_markdown_is_stored_as_text():
    assert {name: f.media_type for name, f in FORMATS.items()} == {
        "md": "text/markdown; charset=utf-8", "docx": "application/octet-stream", "hwpx": "application/octet-stream", "pdf": "application/octet-stream"}

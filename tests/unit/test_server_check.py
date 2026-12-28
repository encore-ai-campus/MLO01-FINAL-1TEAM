"""글자 읽기 서버가 살아 있는지 묻기: 글자가 든 그림을 읽을 때와 같은 길로 보내고, 답이 왔는지만 봄."""
import asyncio

import pytest
from reading_server import reading_server

from rag_pipeline.job_setting import JobError
from rag_pipeline.server_check import TEXT_READING_DOWN, ask_reader, sample
from rag_shared.text_reading.client import text_reader
from rag_shared.text_reading.settings import TextReadingSettings


def asked(origin: str, taken: bool = False) -> str | None:
    async def go():
        reader = text_reader(TextReadingSettings(text_reading_origin=origin, text_reading_timeout_s=0.3, text_reading_max_concurrency=1))
        try:
            if not taken:
                return await ask_reader(reader)
            async with reader.slot():
                await ask_reader(reader)
        finally:
            await reader.close()
    try:
        asyncio.run(go())
    except JobError as e:
        return e.code


def test_only_a_server_that_does_not_read_is_down():
    with reading_server() as server:
        for status, answer, code in ((200, server.answer, None), (200, b"{}", None), (404, b"", None), (500, b"", TEXT_READING_DOWN), (503, b"", TEXT_READING_DOWN)):
            server.status, server.answer = status, answer
            assert asked(server.url) == code, status
        assert server.pictures == [sample()] * 5 and {path for path, _ in server.received} == {"/ocr"}
        server.finds([], [])  # 글자를 못 읽어도 답한 것
        server.status = 200
        assert asked(server.url) is None
        assert asked(server.url, taken=True) is None  # 바쁜 것은 꺼진 것이 아님
        server.go.clear()
        assert asked(server.url) == TEXT_READING_DOWN
    assert asked(server.url) == TEXT_READING_DOWN


def test_the_picture_has_something_to_read():
    pytest.importorskip("PIL")
    import io

    from PIL import Image
    dark = Image.open(io.BytesIO(sample())).convert("L").point(lambda v: 255 * (v < 128)).getbbox()
    assert dark and dark[2] - dark[0] > 200 and dark[3] - dark[1] > 60

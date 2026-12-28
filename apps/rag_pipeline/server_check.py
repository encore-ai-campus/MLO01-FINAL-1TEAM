"""한 번이라도 실패한 작업을 다시 하기 전에, 그 작업이 쓸 서버가 살아 있는지 물음(pipeline.md §4.6).

죽어 있으면 횟수를 쓰지 않는 `JobError`: 서버가 오래 꺼져도 올린 문서를 잃지 않고, 꺼진 동안 원본을 다시 받아 바꾸지 않음.
권한 없음처럼 기다려도 낫지 않는 답은 산 것으로 봄. 까닭은 처리하면서 드러남.
"""
import io
from functools import cache

from PIL import Image, ImageDraw, ImageFont

from rag_pipeline.job_setting import JobError
from rag_pipeline.storage import StorageError, check_store
from rag_shared.chunking import Chunk
from rag_shared.text_reading import BUSY, PASSING, ReadFailed, TextReader

STORE_DOWN, EMBED_DOWN, TEXT_READING_DOWN = "TEMP:STORE_DOWN", "TEMP:EMBED_DOWN", "TEMP:TEXT_READING_DOWN"
DOWN = frozenset((STORE_DOWN, EMBED_DOWN, TEXT_READING_DOWN))
_SHORT = Chunk("", "", "", "확인")


@cache
def sample() -> bytes:
    """글자가 든 작은 그림. 빈 그림이면 배치만 찾고 글을 읽는 모델은 부르지 않음."""
    image, out = Image.new("L", (640, 240), 255), io.BytesIO()
    ImageDraw.Draw(image).text((40, 40), "NOTICE 2026\nArticle 1 (Purpose)\nThis is a check.", 0, ImageFont.load_default(40))
    image.save(out, "JPEG")
    return out.getvalue()


async def ask_store(job, store, timeout_s: float) -> None:
    if not job.attempt_count:
        return
    try:
        await check_store(store, timeout_s=timeout_s)
    except TimeoutError:
        raise JobError(STORE_DOWN) from None
    except StorageError as e:
        if e.kind == "transient":
            raise JobError(STORE_DOWN) from None
    except RuntimeError:  # 답은 왔고 설정이 다름(버전 관리가 꺼짐)
        return


async def ask_embedder(worker, conn, job) -> None:
    """임베딩과 같은 몫 · 같은 시간 상한. 다른 모델의 서버면 임베딩처럼 `EmbeddingModelMismatch` 로 워커가 멈춤."""
    if not job.attempt_count:
        return
    try:
        await worker._embed(conn, [_SHORT], {})
    except JobError as e:
        if e.code.startswith("TEMP:"):
            raise JobError(EMBED_DOWN) from None


async def ask_reader(reader: TextReader) -> None:
    """원본을 읽기 전이 아니라 첫 그림을 보내기 바로 전에(`convert_step`): 스캔한 쪽이 없는 문서는 이 서버를 기다리지 않음.
    상태 주소로 묻지 않음: PaddleX 의 `/health` 는 뒤의 모델이 꺼져도 살아 있다고 답함. 무엇을 읽었는지는 보지 않음."""
    try:
        async with reader.slot():
            await reader.read(sample())
    except ReadFailed as e:
        if e.code in PASSING and e.code != BUSY:  # 자리가 나지 않은 것은 바쁜 것
            raise JobError(TEXT_READING_DOWN) from None

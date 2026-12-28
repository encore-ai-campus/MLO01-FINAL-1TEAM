"""한 번이라도 실패한 작업을 다시 하기 전에, 그 작업이 쓸 서버가 살아 있는지 물음(pipeline.md §4.6).

죽어 있으면 횟수를 쓰지 않는 `JobError`: 서버가 오래 꺼져도 올린 문서를 잃지 않고, 꺼진 동안 원본을 다시 받아 바꾸지 않음.
권한 없음처럼 기다려도 낫지 않는 답은 산 것으로 봄. 까닭은 처리하면서 드러남.
"""
from rag_pipeline.convert.process import Reading
from rag_pipeline.job_setting import JobError, job_policy
from rag_pipeline.storage import StorageError, check_store
from rag_shared.chunking import Chunk
from rag_shared.text_reading import PASSING, ReadFailed

STORE_DOWN, EMBED_DOWN, TEXT_READING_DOWN = "TEMP:STORE_DOWN", "TEMP:EMBED_DOWN", "TEMP:TEXT_READING_DOWN"
DOWN = frozenset((STORE_DOWN, EMBED_DOWN, TEXT_READING_DOWN))
_SHORT = Chunk("", "", "", "확인")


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


async def ask_reader(worker, conn, job) -> None:
    """스캔본인지는 바꿔 보아야 알므로 PDF 면 물음. 서버가 없거나 회사가 끈 설치는 묻지 않음."""
    if not job.attempt_count or job.source_format != "pdf" or worker.text_reader is None:
        return
    if Reading.of(worker.text_reader, await job_policy(conn, "scan", worker.last_policy, job.trace_id)) is None:
        return
    try:
        await worker.text_reader.check()
    except ReadFailed as e:
        if e.code in PASSING:
            raise JobError(TEXT_READING_DOWN) from None

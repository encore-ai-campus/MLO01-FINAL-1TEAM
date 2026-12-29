"""접수 앱과 워커가 기대는 서버의 상태(pipeline.md §4.6). 상태는 뒤에서 계속 물어 메모리에 두고(`rag_shared/server_state.py`), 처리하는 자리는 읽기만 함.

죽은 서버를 쓰는 작업은 횟수를 쓰지 않고 기다림: 서버가 오래 꺼져도 올린 문서를 잃지 않음. 살아나면 기다리던 작업을 바로 다시 하게 함.
"""
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import partial

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.job_setting import JobError
from rag_pipeline.reservation_locks import LOCK_SESSION
from rag_pipeline.storage import ArchiveStore, OriginalStore, StorageError
from rag_shared.database_gate import DB
from rag_shared.engine_health import EMBEDDING, TEXT_READING, Engines
from rag_shared.server_state import InThread, OverOneConnection, Probe, ServerStates
from rag_shared.text_reading import BUSY, TextReader
from rag_shared.text_reading.settings import TextReadingSettings

ORIGINAL, ARCHIVE, APP = "original_store", "archive_store", "app"
DOWN = {ORIGINAL: "TEMP:STORE_DOWN", ARCHIVE: "TEMP:STORE_DOWN", EMBEDDING: "TEMP:EMBED_DOWN", TEXT_READING: "TEMP:TEXT_READING_DOWN"}
STORE_EVERY_S, STORE_ANSWER_S = 5.0, 3.0  # 물을 때마다 저장소의 요청 값이 듦. 상한은 아래의 접속 · 답을 넘게
STORE_LIMIT_S = 2  # 접속 · 답 각각. 확인에만 쓰는 연결이라 문서를 읽고 쓰는 상한과 따로
_ABSENT = "server-check"  # 없는 이름
_WAKE_SQL = "UPDATE pipeline_job SET next_run_at = now() WHERE job_id = ANY($1::uuid[]) AND job_status = 'pending'"


def db_probe(cfg: Config) -> Probe:
    """요청이 쓰는 풀에서 빌리지 않음: 풀이 가득 찬 것은 DB 가 죽은 것이 아님."""
    return OverOneConnection(partial(asyncpg.connect, cfg.database_url, server_settings=LOCK_SESSION), full=asyncpg.TooManyConnectionsError).probe


def briefly(cfg: Config) -> Config:
    """확인에만 쓰는 저장소 연결의 설정."""
    return replace(cfg, s3_connect_timeout_s=STORE_LIMIT_S, s3_read_timeout_s=STORE_LIMIT_S)


def store_probe(store: OriginalStore | ArchiveStore) -> Probe:
    """`store` 는 확인에만 쓰는 연결. 끝낼 때 닫음."""
    def find() -> None:
        try:
            store.storage.find(_ABSENT)
        except StorageError as e:  # 권한 없음처럼 기다려도 낫지 않는 것은 답한 것. 까닭은 처리하면서 드러남
            if e.kind == "transient":
                raise

    async def close() -> None:
        store.close()
    return Probe(InThread(find), close, every_s=STORE_EVERY_S, limit_s=STORE_ANSWER_S)


def worker_states(cfg: Config, reading: TextReadingSettings, original: OriginalStore, archive: ArchiveStore | None) -> ServerStates:
    states, engines = ServerStates(), Engines(reading.text_reading_ca_file)
    states.add(DB, db_probe(cfg))
    states.add(ORIGINAL, store_probe(original))
    if archive is not None:
        states.add(ARCHIVE, store_probe(archive))
    states.add(EMBEDDING, *engines.probes(cfg.embed_health))
    if reading.text_reading_origin:
        states.add(TEXT_READING, *engines.probes(reading.health))
    return states


def _behind(job, code: str) -> str | None:
    """일시 오류의 코드 → 그 작업이 기대던 서버."""
    if code.startswith("TEMP:STORE_"):
        return ARCHIVE if job.job_type == "restore" else ORIGINAL
    if code.startswith("TEMP:EMBED_"):
        return EMBEDDING
    if code.startswith("TEMP:TEXT_READING_") and not code.endswith(f"_{BUSY}"):  # 자리가 나지 않은 것은 바쁜 것
        return TEXT_READING
    return None


@dataclass
class JobServers:
    """작업이 기대는 서버. 한 프로세스의 워커들이 함께 씀."""
    states: ServerStates = field(default_factory=ServerStates)
    waiting: dict[str, set[uuid.UUID]] = field(default_factory=lambda: defaultdict(set))  # 죽은 서버 → 그것을 기다리는 작업

    def tell(self, reader: TextReader | None) -> None:
        if reader is not None:
            reader.server = self.states[TEXT_READING]

    def require(self, name: str) -> None:
        if not self.states.alive(name):
            raise JobError(DOWN[name])

    async def blame(self, job, code: str) -> str:
        """일시 오류가 죽은 서버 때문이면 그 서버의 코드. 살아 있는데 실패한 작업만 횟수를 씀."""
        name = _behind(job, code)
        if code in DOWN.values() or name not in self.states:
            return code
        if await self.states[name].confirm():
            return code
        return DOWN[name]

    def wait(self, job, code: str) -> None:
        self.waiting[_behind(job, code)].add(job.job_id)

    async def wake(self, conn) -> None:
        """살아난 서버를 기다리던 작업을 바로 다시 할 것으로."""
        for name, jobs in list(self.waiting.items()):
            if jobs and self.states.alive(name):
                woken = list(jobs)
                await conn.execute(_WAKE_SQL, woken)
                jobs.difference_update(woken)

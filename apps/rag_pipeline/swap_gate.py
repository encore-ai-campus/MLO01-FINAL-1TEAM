"""임베딩 모델 교체의 기록 한 줄(`pipeline_checkpoint('embedding-swap')`)과, 교체하는 동안 조각을 쓰는 일을 멈추는 문 하나.

조각을 쓰는 일(워커의 작업 · 정해진 시각 작업 · 팩과 법령의 설치)은 `writing` 안에서만 함. 교체는 기록을 먼저 적고(그 뒤로 새 일은 시작하지
않음) 이미 하던 일이 문의 공유 잠금을 놓기를 기다림. 접수와 사전 따라가기 · 지난 판 내리기는 벡터를 만들지 않으므로 멈추지 않음.
"""
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from rag_pipeline.config import Config
from rag_pipeline.reservation_locks import RECONCILE_LOCK, shared_lock
from rag_shared.current_version import KST
from rag_shared.embed_check import EmbeddingModelMismatch, load_reference

log = logging.getLogger(__name__)
CHECKPOINT = "embedding-swap"
COMMAND_KEY = "embedding-swap-command"  # 교체 명령과, 기록을 닫는 새벽 작업이 하나만 돌게
KEEP = timedelta(days=3)  # 백업을 뜬 뒤 되돌릴 수 있는 기간(16차 회신 257줄, 04 ERD v2.5 104줄)
OVERDUE = timedelta(days=1)  # 이만큼 멈춰 있으면 정해진 시각 작업이 "건너뜀"이 아니라 실패로 알림
SAY_CLOSED_EVERY_S = 3600.0
GATE_KEY = "embedding-swap-gate"
IN_PROGRESS = ("preparing", "backed_up", "reembedding", "reembedded", "restoring")
OLD, NEW = "old", "new"
LOAD_SQL = f"SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = '{CHECKPOINT}'"
SAVE_SQL = f"""
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('{CHECKPOINT}', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""


@dataclass(frozen=True)
class Model:
    """임베딩 모델 하나. 이름은 서버마다 다르게 적을 수 있어, 같은 모델인지는 기준 벡터와 토크나이저의 지문으로 봄."""
    name: str
    tokenizer_sha256: str
    reference_sha256: str
    max_tokens: int

    @classmethod
    def of(cls, cfg: Config) -> "Model":
        return cls(cfg.embed_model, cfg.embed_tokenizer_sha256.strip().lower(), load_reference(cfg.embed_reference_path).digest, cfg.embed_max_tokens)

    def is_same(self, other: "Model") -> bool:
        return (self.reference_sha256, self.tokenizer_sha256) == (other.reference_sha256, other.tokenizer_sha256)


@dataclass(frozen=True)
class SwapRecord:
    """교체 하나. `stage` · `after` 는 다시 쓰기를 끝낸 판의 자리, `rewritten` 은 거기까지 쓴 조각 수."""
    swap_id: str
    status: str
    old: Model
    new: Model
    current: str = OLD  # 진행 중이 아닐 때 저장된 벡터가 어느 모델의 것인지
    taken_at: str | None = None
    files: dict[str, dict[str, Any]] | None = None  # 백업 파일마다 주소 · 줄 수 · 해시
    stage: str = "documents"
    after: str | None = None
    rewritten: int = 0
    finished_at: str | None = None
    stopped_at: str | None = None  # 조각을 쓰는 일을 멈춘 때
    came_from: str | None = None  # 되돌리기를 시작할 때의 상태와 그때까지 쓴 조각 수
    came_with: int = 0

    @property
    def in_progress(self) -> bool:
        return self.status in IN_PROGRESS

    @property
    def stored_model(self) -> Model:
        return self.new if self.current == NEW else self.old

    @property
    def restorable_until(self) -> datetime | None:
        """백업을 지우는 때. 뜨기 앞이면 None."""
        return datetime.fromisoformat(self.taken_at).astimezone(KST) + KEEP if self.taken_at else None

    @property
    def is_over(self) -> bool:
        """끝난 교체이고 백업을 지울 때가 지났음(백업 전 되돌리기는 바로 닫음): 기록을 닫아도 됨."""
        until = self.restorable_until
        return (self.status == "restored" and until is None) or (
            self.status in ("finished", "restored") and until is not None and until <= datetime.now(KST)
        )

    @property
    def is_overdue(self) -> bool:
        if not self.in_progress or self.stopped_at is None:
            return False
        return datetime.now(KST) - datetime.fromisoformat(self.stopped_at) > OVERDUE

    @property
    def can_go_back(self) -> bool:
        """다 끝난 교체를 되돌리기 시작했지만 한 조각도 고치지 않음."""
        return self.status == "restoring" and self.came_from in ("reembedded", "finished") and self.rewritten == 0

    def from_start(self, status: str) -> "SwapRecord":
        return replace(self, status=status, stage="documents", after=None, rewritten=0)


async def read_record(conn) -> SwapRecord | None:
    if (text := await conn.fetchval(LOAD_SQL)) is None:
        return None
    fields = json.loads(text)
    return SwapRecord(**fields | {side: Model(**fields[side]) for side in (OLD, NEW)})


async def save_record(conn, record: SwapRecord) -> SwapRecord:
    await conn.execute(SAVE_SQL, json.dumps(asdict(record), ensure_ascii=False))
    return record


@asynccontextmanager
async def writing(conn) -> AsyncIterator[bool]:
    """조각을 쓰는 일을 감쌈. 교체 중이면 거짓이고, 부르는 쪽은 아무것도 하지 않고 물러남. 기록은 잠금을 잡은 뒤에 읽음: 먼저 읽으면
    그 틈에 시작한 교체가 이 일을 기다리지 않음."""
    async with shared_lock(conn, RECONCILE_LOCK, GATE_KEY) as held:
        record = await read_record(conn) if held else None
        yield held and not (record and record.in_progress)


class ClosedNotice:
    """문이 닫힌 것을 처음 볼 때와 한 시간마다 운영 로그 한 줄. 열리면 처음부터."""

    def __init__(self) -> None:
        self.next_at: float | None = None

    def saw(self, is_open: bool) -> None:
        if is_open:
            self.next_at = None
        elif self.next_at is None or monotonic() >= self.next_at:
            self.next_at = monotonic() + SAY_CLOSED_EVERY_S
            log.warning("임베딩 모델을 바꾸는 중이라 새 작업을 집지 않음. 끝낼 때까지 업로드가 기다림", extra={"event": "worker.swap_in_progress"})


async def require_stored_model(conn, reference_sha256: str, tokenizer_sha256: str | None = None) -> None:
    """이 프로세스의 모델이 저장된 벡터의 모델인지. 교체 전에 띄워 둔 워커나 설정을 고치지 않은 명령이 두 모델의 벡터를 섞지 않게."""
    if (record := await read_record(conn)) is None:
        return
    stored = record.stored_model
    if reference_sha256 != stored.reference_sha256 or tokenizer_sha256 not in (None, stored.tokenizer_sha256):
        raise EmbeddingModelMismatch("저장된 벡터의 모델과 이 프로세스의 임베딩 설정(EMBED_REFERENCE_PATH · EMBED_TOKENIZER_SHA256)이 다릅니다."
                                     " 모델을 바꾼 뒤에는 설정을 고치고 다시 띄워야 합니다")

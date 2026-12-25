"""`retag` 의 훑기 하나: 무엇을 볼지, 어디까지 봤는지, 언제 마친 것인지. `pipeline_checkpoint('retag')` 에 한 줄로 적음."""
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from uuid import UUID

STAGES = ("documents", "laws")
# updated_at 은 고친 트랜잭션이 시작한 시각이라, 훑기 앞에 시작해 뒤에 커밋된 변경은 하루 겹쳐 봐야 잡힘
OVERLAP = timedelta(days=1)
BEFORE_ALL = UUID(int=0)

LOAD_SQL = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'retag'"
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('retag', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""


@dataclass
class Sweep:
    fingerprint: str  # 이 훑기가 쓰는 사전
    started_at: str  # 그 사전으로 보기 시작한 DB 시각
    since: str | None = None  # 이 뒤로 고쳐진 문서만. 없으면 전부
    stage: str = STAGES[0]
    after: str | None = None  # 이 단계에서 여기까지 봄
    redo: bool = False  # DB 오류로 못 고친 판이 있음
    finished: bool = False

    def window(self) -> tuple[UUID, datetime | None]:
        """다음 쪽을 읽는 SQL 의 인자: 이 ID 뒤부터, 이 시각 뒤에 고쳐진 것."""
        return UUID(self.after) if self.after else BEFORE_ALL, self.since and datetime.fromisoformat(self.since)

    def next_stage(self) -> bool:
        """이 단계를 다 봄. 더 볼 단계가 없으면 False."""
        following = STAGES.index(self.stage) + 1
        if following == len(STAGES):
            return False
        self.stage, self.after = STAGES[following], None
        return True

    def close(self) -> Sweep:
        """끝까지 봄. DB 오류가 있었으면 마친 것으로 치지 않고 다음 실행이 처음부터 다시 봄."""
        return Sweep(self.fingerprint, self.started_at, self.since, finished=not self.redo)


def next_sweep(last: Sweep | None, fingerprint: str, now: datetime) -> Sweep:
    """마친 적이 없거나 사전이 바뀌었으면 처음부터 모두, 하던 것이 있으면 이어서, 같은 사전으로 마쳤으면 그 뒤로 고쳐진 문서만."""
    if last is None or last.fingerprint != fingerprint:
        return Sweep(fingerprint, now.isoformat())
    if not last.finished:
        return last
    return Sweep(fingerprint, now.isoformat(), (datetime.fromisoformat(last.started_at) - OVERLAP).isoformat())


async def load(conn) -> Sweep | None:
    saved = await conn.fetchval(LOAD_SQL)
    return Sweep(**json.loads(saved)) if saved else None


async def save(conn, sweep: Sweep) -> None:
    await conn.execute(SAVE_SQL, json.dumps(asdict(sweep)))

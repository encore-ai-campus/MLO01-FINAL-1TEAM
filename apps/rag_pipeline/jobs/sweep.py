"""`retag` 의 훑기 하나: 무엇을 볼지, 어디까지 봤는지, 언제 마친 것인지. `pipeline_checkpoint('retag')` 에 한 줄로 적음."""
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from uuid import UUID

from rag_shared.current_version import KST

STAGES = ("documents", "laws")
# updated_at 은 고친 트랜잭션이 시작한 시각이라, 훑기 앞에 시작해 뒤에 커밋된 변경은 하루 겹쳐 봐야 잡힘
OVERLAP = timedelta(days=1)
BEFORE_ALL = UUID(int=0)

# 지문이 비어 있으면 `look_again` 이 남긴 표시. 어느 사전과도 다르므로 다음 실행이 `next_sweep` 의 "사전이 바뀜"으로 모두 다시 봄
LOCK_SQL = "SELECT FROM pipeline_checkpoint WHERE pipeline_name = 'retag' FOR UPDATE"
LOAD_SQL = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'retag'"
START_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('retag', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
SAVE_SQL = """
UPDATE pipeline_checkpoint SET metadata_json = $1::jsonb, last_processed_at = now()
WHERE pipeline_name = 'retag' AND metadata_json->>'fingerprint' <> ''
"""
LOOK_AGAIN_SQL = """
UPDATE pipeline_checkpoint SET metadata_json = jsonb_set(metadata_json, '{fingerprint}', '""')
WHERE pipeline_name = 'retag' AND metadata_json->>'fingerprint' <> $1
"""


@dataclass
class Sweep:
    fingerprint: str  # 이 훑기가 쓰는 사전
    started_at: str  # 그 사전으로 보기 시작한 DB 시각
    since: str | None = None  # 이 뒤로 고쳐진 문서만. 없으면 전부
    stage: str = STAGES[0]
    after: str | None = None  # 이 단계에서 여기까지 봄
    until: list | None = None  # 이 사전으로 바뀐 자리 [단계, ID]. 끝까지 간 뒤 앞에서 여기까지 더 봐야 마친 것
    last_lap: bool = False  # 앞에서 `until` 까지 보는 중
    redo: bool = False  # DB 오류로 못 고친 판이 있음
    finished: bool = False

    def _in_last_stage(self) -> bool:
        return self.last_lap and self.stage == self.until[0]

    def window(self) -> tuple[UUID, datetime | None, UUID | None]:
        """다음 쪽을 읽는 SQL 의 인자: 이 ID 뒤부터, 이 시각 뒤에 고쳐진 것, 이 ID 까지."""
        return (UUID(self.after) if self.after else BEFORE_ALL, self.since and datetime.fromisoformat(self.since),
                UUID(self.until[1] or BEFORE_ALL.hex) if self._in_last_stage() else None)

    def next_stage(self) -> bool:
        """이 단계를 다 봄. 더 볼 것이 없으면 False."""
        if self._in_last_stage():
            return False
        following = STAGES.index(self.stage) + 1
        if following == len(STAGES):
            if not self.until:
                return False
            following, self.last_lap = 0, True
        self.stage, self.after = STAGES[following], None
        return True

    def close(self) -> Sweep:
        """끝까지 봄. DB 오류가 있었으면 마친 것으로 치지 않고 다음 실행이 처음부터 다시 봄."""
        return Sweep(self.fingerprint, self.started_at, self.since, finished=not self.redo)


def next_sweep(last: Sweep | None, fingerprint: str, now: datetime) -> Sweep:
    """마친 적이 없으면 모두, 하던 것이 있으면 이어서, 같은 사전으로 마쳤으면 그 뒤로 고쳐진 문서만.
    하던 중에 사전이 바뀌었으면 그 자리에서 새 사전으로 모두: 처음으로 돌아가면 사전이 날마다 바뀌는 회사에서 뒤쪽 판에 영영 닿지 않음."""
    at = now.astimezone(KST).isoformat()
    if last is None:
        return Sweep(fingerprint, at)
    if last.fingerprint != fingerprint:
        if last.finished:
            return Sweep(fingerprint, at)
        return Sweep(fingerprint, at, stage=last.stage, after=last.after, until=[last.stage, last.after])
    if not last.finished:
        return last
    return Sweep(fingerprint, at, (datetime.fromisoformat(last.started_at) - OVERLAP).isoformat())


async def start(conn, fingerprint: str) -> Sweep:
    """적힌 데서 이어 볼 훑기를 정하고 쓰기 전에 적음: 도중에 죽어도 이 사전으로 일부를 썼다는 것이 남음. 부르는 쪽이 `LOCK_SQL` 로 잠근 뒤."""
    saved = await conn.fetchval(LOAD_SQL)
    sweep = next_sweep(Sweep(**json.loads(saved)) if saved else None, fingerprint, await conn.fetchval("SELECT clock_timestamp()"))
    await conn.execute(START_SQL, json.dumps(asdict(sweep)))
    return sweep


async def save(conn, sweep: Sweep) -> None:
    """여기까지 봄. 도는 사이 `look_again` 이 불렸으면 그 표시를 지우지 않음."""
    await conn.execute(SAVE_SQL, json.dumps(asdict(sweep)))


async def look_again(conn, fingerprint: str = "") -> None:
    """`retag` 밖에서 색인 열(`tsv` · `concept_ids`)을 쓴 트랜잭션이 끝에 부름(팩 설치 · 법령 적재). 그 뒤 사전이 적힌 것으로 되돌아오면
    지문만으로는 그 청크가 다른 사전으로 쓰인 것을 알 수 없어, 다음 `retag` 가 모두 다시 보게 함. 새로 쓴 청크뿐이면 쓴 사전의 지문을
    줌: 적힌 것과 같으면 훑은 사전으로 쓴 것이라 표시를 남기지 않음. 옛 사전의 청크가 남았을 수 있으면 비움."""
    await conn.execute(LOOK_AGAIN_SQL, fingerprint)

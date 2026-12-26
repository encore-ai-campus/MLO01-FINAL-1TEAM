"""답변 기록을 DB 에(계획 4절): 응답을 돌려준 뒤 이벤트 로그 한 줄(`qa_answer`)과 `answer_run` 한 줄을 한 트랜잭션으로.

회사 설정 `answer_record.mode` 가 `feedback_only` 면 `answer_pending` 에 잠시 두고, `off` 면 쓰지 않음. 쓰지 못해도 답변은 그대로이고
운영 로그 `audit.write_failed` 로 알림. 앱이 죽거나 끌 때 시간 상한을 넘기면 그 줄은 잃음(`doc_view` 와 같음).
"""
import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from rag_api.audit.later import write_later
from rag_api.qa.trail import AnswerTrail
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_shared.audit import got_answer, record, write_failed
from rag_shared.current_version import KST

ACTION = "qa_answer"
RUN_SQL = "INSERT INTO answer_run (trace_id, answered_at, run) VALUES ($1, $2, $3::jsonb)"
PENDING_SQL = ("INSERT INTO answer_pending (trace_id, user_id, ip_address, answered_at, event, run)"
               " VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb)")
# 자료 판: 문서가 마지막으로 바뀐 때(게시 · 내림 · 열람 범위). 시각 하나만 읽음. 법령만 바뀐 것은 드러나지 않음
DATA_VERSION_SQL = "SELECT max(updated_at) FROM document"
# 본인 것이고 기한 안이면 지우면서 돌려주는 DB 함수(`rag_app` 은 이 표를 읽거나 지우지 못함)
TAKE_SQL = "SELECT event::text, run::text, ip_address, answered_at FROM fn_take_answer_pending($1, $2)"
LINK_LIMIT_S = 1.0  # 잇느라 신고가 기다리는 시간 상한(다른 트랜잭션의 잠금 등)


@dataclass(frozen=True)
class Reader:
    """답을 받은 사람. 이벤트 로그에만 적음."""
    user_id: UUID
    ip: str | None


def save_later(state, trail: AnswerTrail, reader: Reader, mode: str, snapshot: AppSettingsSnapshot) -> None:
    """`state` 는 앱의 것(`pool` · `versions`), `mode` · `snapshot` 은 요청에 고정한 설정."""
    if mode != "off":
        write_later(lambda: _save(state, trail, reader, mode, snapshot))


async def _save(state, trail: AnswerTrail, reader: Reader, mode: str, snapshot: AppSettingsSnapshot) -> None:
    trace_id, at = trail.response.trace_id, trail.answered_at
    try:
        async with state.pool.acquire() as conn, conn.transaction():
            data: datetime | None = await conn.fetchval(DATA_VERSION_SQL)
            event, run = trail.event(), _json(trail.run({
                **state.versions, "data": data and data.astimezone(KST).isoformat(), "policy": policy_versions(snapshot)}))
            if mode == "all":
                await write_both(conn, reader, event, at, run)
            else:
                await conn.execute(PENDING_SQL, trace_id, reader.user_id, reader.ip, at, _json(event), run)
    except Exception as e:  # 만드는 중의 오류도 여기로: 조용히 빠지지 않게
        write_failed(ACTION, trace_id, e)


async def write_both(conn, reader: Reader, event: dict, answered_at: datetime, run: str) -> None:
    await record(conn, ACTION, reader.user_id, None, event, reader.ip)
    await conn.execute(RUN_SQL, event["trace_id"], answered_at, run)


async def link(conn, reader_id: UUID, answer_trace_id: str | None, mode: str) -> str | None:
    """피드백이 가리킨 답변을 이음(부르는 쪽 트랜잭션 안): 그 사람이 받은 답변이면 번호를, 아니면 None.
    임시 줄이 있으면 두 줄로 옮김. 옮기기까지 한 SAVEPOINT 라 무엇이 실패하거나 오래 걸려도 이 안의 일만 되돌아가고 신고는 들어감.
    `all` 에서도 임시 줄을 봄: `feedback_only` 에서 바꾼 직후에 온 피드백."""
    if answer_trace_id is None or mode == "off":
        return None
    try:
        async with asyncio.timeout(LINK_LIMIT_S), conn.transaction():
            row = await conn.fetchrow(TAKE_SQL, answer_trace_id, reader_id)
            if row is not None:
                await write_both(conn, Reader(reader_id, row["ip_address"]), json.loads(row["event"]), row["answered_at"], row["run"])
            elif not await got_answer(conn, reader_id, answer_trace_id):
                return None
            return answer_trace_id
    except Exception as e:
        write_failed(ACTION, answer_trace_id, e)
        return None


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def policy_versions(snapshot: AppSettingsSnapshot) -> dict[str, int]:
    """회사가 바꾼 설정의 판(기본값인 키는 뺌). `policy_update` 의 `after_version` 과 맞춰 봄."""
    return {"active_packs": snapshot.active_packs_version, **{key: v for key, v in snapshot.policy_versions.items() if v}}

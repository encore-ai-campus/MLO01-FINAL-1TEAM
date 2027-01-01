"""답변 기록을 DB 에(계획 4절): 응답을 돌려주기 전에 이벤트 로그 한 줄(`qa_answer`)과 `answer_run` 한 줄을 한 트랜잭션으로.
응답에 실린 답변 번호로 바로 신고해도 기록이 이미 있음.

회사 설정 `answer_record.mode` 가 `feedback_only` 면 `answer_pending` 에 잠시 두고, `off` 면 쓰지 않음. 쓰지 못하면
운영 로그 `audit.write_failed` 로 알리고(`audit/later.py`) 답변도 내보내지 않음(503, `adapters/qa.py`): 기록 없이 나간 답변이 없게.
신고를 답변에 잇는 것(`link`)도 같음: 잇지 못하면 신고를 받지 않음(503).
"""
import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from rag_api.audit.later import write_now
from rag_api.knowledge_engine.ranking import Ranker
from rag_api.qa import shadow
from rag_api.qa.trail import AnswerTrail
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_shared import metrics
from rag_shared.audit import ShownDoc, got_answer, record, shown_docs
from rag_shared.current_version import KST
from rag_shared.errors import ApiError

log = logging.getLogger(__name__)

ACTION = "qa_answer"
RUN_SQL = "INSERT INTO answer_run (trace_id, answered_at, run) VALUES ($1, $2, $3::jsonb)"
PENDING_SQL = ("INSERT INTO answer_pending (trace_id, user_id, ip_address, answered_at, event, run)"
               " VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb)")
# 자료 판: 문서가 마지막으로 바뀐 때(게시 · 내림 · 열람 범위). 시각 하나만 읽음. 법령만 바뀐 것은 드러나지 않음.
# 저장할 때의 값: 답을 만드는 동안 게시된 것도 들어가므로, 답변이 실제로 쓴 판은 조각 번호의 판으로 봄
DATA_VERSION_SQL = "SELECT max(updated_at) FROM document"
# 본인 것이고 기한 안이면 지우면서 돌려주는 DB 함수(`rag_app` 은 이 표를 읽거나 지우지 못함)
TAKE_SQL = "SELECT event::text, run::text, ip_address, answered_at FROM fn_take_answer_pending($1, $2)"
LINK_LIMIT_S = 1.0  # 잇느라 신고가 기다리는 시간 상한(다른 트랜잭션의 잠금 등)


@dataclass(frozen=True)
class Asked:
    """요청이 시작할 때의 것: 처리하는 동안 설정이 바뀌어도 이 답변은 이 값으로 남김."""
    user_id: UUID
    ip: str | None
    mode: str
    snapshot: AppSettingsSnapshot
    shadow: Ranker | None = None  # 점수만 내는 모델


@dataclass(frozen=True)
class Kept:
    """남길 두 줄. `user_id` 와 `ip` 는 이벤트 로그에만 적음."""
    user_id: UUID
    ip: str | None
    answered_at: datetime
    event: dict
    run: str


class Link(NamedTuple):
    """피드백이 가리킨 답변. `shown` 은 그 답변이 화면에 보인 근거 문서."""
    found: bool
    shown: tuple[ShownDoc, ...] = ()


async def save(state, trail: AnswerTrail, asked: Asked) -> bool:
    """`state` 는 앱의 것(`pool` · `versions`). 응답 없이 끝난 요청은 근거가 LLM 으로 나갔을 때만 남기고, 신고할 답변이 없으므로
    임시 줄에는 두지 않음. 남길 것을 남기지 못했을 때만 False."""
    worth = {"all": any((trail.response, trail.sent, getattr(trail, "embedding_sent", ()))), "feedback_only": trail.response}  # `off` 는 없음
    if not worth.get(asked.mode):
        return True
    if asked.shadow:
        await asyncio.to_thread(shadow.measure, trail, asked.shadow, asked.snapshot.answer_evidence)
    return await write_now(state.pool, ACTION, trail.trace_id, lambda conn: _save(conn, state.versions, trail, asked))


async def _save(conn, versions: dict, trail: AnswerTrail, asked: Asked) -> None:
    write = _write_both if asked.mode == "all" else _hold
    async with conn.transaction():
        await write(conn, await _build(conn, versions, trail, asked))


async def _build(conn, versions: dict, trail: AnswerTrail, asked: Asked) -> Kept:
    data: datetime | None = await conn.fetchval(DATA_VERSION_SQL)
    run = trail.run({**versions, "data": data and data.astimezone(KST).isoformat(), "policy": policy_versions(asked.snapshot) | trail.models()})
    return Kept(asked.user_id, asked.ip, trail.answered_at, trail.event(), _json(run))


async def _write_both(conn, kept: Kept) -> None:
    await record(conn, ACTION, kept.user_id, None, kept.event, kept.ip)
    await conn.execute(RUN_SQL, kept.event["trace_id"], kept.answered_at, kept.run)


async def _hold(conn, kept: Kept) -> None:
    await conn.execute(PENDING_SQL, kept.event["trace_id"], kept.user_id, kept.ip, kept.answered_at, _json(kept.event), kept.run)


async def link(conn, user_id: UUID, answer_trace_id: str, trace_id: str) -> Link:
    """신고가 가리킨 답변을 이음(부르는 쪽 트랜잭션 안): 그 사람이 받은 답변인지. 확인하지 못하면 503 을 내고, 부르는 쪽
    트랜잭션이 되돌아가 신고도 옮기던 기록도 남지 않음: 번호가 빈 신고를 받아 두면 나중에 채울 길이 없음.
    `trace_id` 는 신고 요청의 것: 503 을 받은 사람이 알려 주는 번호로 로그를 찾음."""
    try:
        async with asyncio.timeout(LINK_LIMIT_S):
            found = await _move(conn, user_id, answer_trace_id) or await got_answer(conn, user_id, answer_trace_id)
            return Link(found, await shown_docs(conn, user_id, answer_trace_id) if found else ())
    except Exception as e:  # 원인은 이 한 줄로 알림: `from e` 면 오류 처리기가 같은 실패를 한 번 더 적음
        log.warning("신고를 답변 %s 에 잇지 못함 %s", answer_trace_id, type(e).__name__,
                    extra={"event": "feedback.link_failed", "trace_id": trace_id, "code": type(e).__name__})
        metrics.feedback_link_failed()
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from None


async def _move(conn, user_id: UUID, trace_id: str) -> bool:
    """기다리던 줄이 있으면 두 줄로 옮김. `all` 에서도 봄: `feedback_only` 에서 바꾼 직후에 온 피드백."""
    row = await conn.fetchrow(TAKE_SQL, trace_id, user_id)
    if row is not None:
        await _write_both(conn, Kept(user_id, row["ip_address"], row["answered_at"], json.loads(row["event"]), row["run"]))
    return row is not None


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def policy_versions(snapshot: AppSettingsSnapshot) -> dict[str, int]:
    """회사가 바꾼 설정의 판(기본값인 키는 뺌). `policy_update` 의 `after_version` 과 맞춰 봄."""
    return {"active_packs": snapshot.active_packs_version, **{key: v for key, v in snapshot.policy_versions.items() if v}}

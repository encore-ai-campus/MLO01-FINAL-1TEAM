"""답변 기록을 DB 에(계획 4절): 응답을 돌려준 뒤 이벤트 로그 한 줄(`qa_answer`)과 `answer_run` 한 줄을 한 트랜잭션으로.

회사 설정 `answer_record.mode` 가 `feedback_only` 면 `answer_pending` 에 잠시 두고, `off` 면 쓰지 않음. 쓰지 못해도 답변은 그대로이고
운영 로그 `audit.write_failed` 로 알림(`audit/later.py`). 앱이 갑자기 죽으면 그 줄은 잃음(`doc_view` 와 같음).
"""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from rag_api.audit import later
from rag_api.audit.later import write_later
from rag_api.qa.trail import AnswerTrail
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_shared.audit import got_answer, hold_log, record, write_failed
from rag_shared.current_version import KST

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
# 저장과 신고가 어느 차례로 와도 나중에 온 쪽이 이음: 둘 다 답변 번호의 잠금을 잡고, 저장이 아직이면 신고가 줄을 남김.
# 잠금과 읽기는 다른 문장이어야 함: 한 문장이면 기다리는 동안 상대가 커밋한 줄이 보이지 않음
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"
WAIT_SQL = "INSERT INTO answer_pending_feedback (feedback_id, created_at, trace_id, user_id) VALUES ($1, $2, $3, $4)"
LINK_SQL = "SELECT fn_link_pending_feedback($1, $2)"  # 그 사람이 남긴 줄을 지우며 신고에 번호를 적고, 이은 수를 돌려줌
LINK_LIMIT_S = 1.0  # 잇느라 신고가 기다리는 시간 상한(다른 트랜잭션의 잠금 등)


@dataclass(frozen=True)
class Asked:
    """요청이 시작할 때의 것: 처리하는 동안 설정이 바뀌어도 이 답변은 이 값으로 남김."""
    user_id: UUID
    ip: str | None
    mode: str
    snapshot: AppSettingsSnapshot


@dataclass(frozen=True)
class Kept:
    """남길 두 줄. `user_id` 와 `ip` 는 이벤트 로그에만 적음."""
    user_id: UUID
    ip: str | None
    answered_at: datetime
    event: dict
    run: str


@dataclass(frozen=True)
class Reported:
    """신고 하나가 가리킨 답변. `mode` 는 신고를 받을 때의 `answer_record.mode`(`off` 면 만들지 않음)."""
    user_id: UUID
    trace_id: str
    mode: str
    deadline: float  # 잇기와 줄 남기기가 함께 쓰는 시간 상한


def save_later(state, trail: AnswerTrail, asked: Asked) -> None:
    """`state` 는 앱의 것(`pool` · `versions`). 응답 없이 끝난 요청은 근거가 LLM 으로 나갔을 때만 남기고, 신고할 답변이 없으므로
    임시 줄에는 두지 않음."""
    worth = {"all": trail.response or trail.sent, "feedback_only": trail.response}  # `off` 는 없음
    if worth.get(asked.mode):
        write_later(state.pool, ACTION, trail.trace_id, lambda conn: _save(conn, state.versions, trail, asked))


async def _save(conn, versions: dict, trail: AnswerTrail, asked: Asked) -> None:
    deadline = asyncio.get_running_loop().time() + later.WRITE_LIMIT_S - LINK_LIMIT_S  # 잇지 못한 뒤에 쓸 시간을 남김
    async with conn.transaction():
        kept = await _build(conn, versions, trail, asked)

        async def link_waiting() -> int:
            await _lock(conn, trail.trace_id)
            return await conn.fetchval(LINK_SQL, trail.trace_id, asked.user_id)
        if asked.mode == "all":
            await _write_both(conn, kept)
        linked = await _try(conn, trail.trace_id, deadline, link_waiting)  # 잇지 못해도 기록은 남음
        if asked.mode != "all":
            await (_write_both if linked else _hold)(conn, kept)


async def _build(conn, versions: dict, trail: AnswerTrail, asked: Asked) -> Kept:
    data: datetime | None = await conn.fetchval(DATA_VERSION_SQL)
    run = trail.run({**versions, "data": data and data.astimezone(KST).isoformat(), "policy": policy_versions(asked.snapshot)})
    return Kept(asked.user_id, asked.ip, trail.answered_at, trail.event(), _json(run))


async def _write_both(conn, kept: Kept) -> None:
    await record(conn, ACTION, kept.user_id, None, kept.event, kept.ip)
    await conn.execute(RUN_SQL, kept.event["trace_id"], kept.answered_at, kept.run)


async def _hold(conn, kept: Kept) -> None:
    await conn.execute(PENDING_SQL, kept.event["trace_id"], kept.user_id, kept.ip, kept.answered_at, _json(kept.event), kept.run)


async def _lock(conn, trace_id: str) -> None:
    """잠그는 차례는 어디서나 감사 표 → 답변 번호 → 신고 표."""
    await hold_log(conn)
    await conn.execute(LOCK_SQL, trace_id)


def link_deadline() -> float:
    return asyncio.get_running_loop().time() + LINK_LIMIT_S


async def link(conn, answer: Reported) -> bool | None:
    """피드백이 가리킨 답변을 이음(부르는 쪽 트랜잭션 안): 그 사람이 받은 답변인지. 저장이 아직이거나 받은 답변이 아니면 False 이고, 부르는
    쪽이 신고를 넣은 뒤 `wait_for_answer` 를 부름. 실패해서 모르면 None 이고, 트랜잭션을 마친 뒤 `link_later` 를 부름."""
    async def find() -> bool:
        await _lock(conn, answer.trace_id)
        return await _move(conn, answer.user_id, answer.trace_id) or await got_answer(conn, answer.user_id, answer.trace_id)
    return await _try(conn, answer.trace_id, answer.deadline, find)


async def wait_for_answer(conn, answer: Reported, report) -> bool | None:
    """아직 저장되지 않은 답변의 신고(`feedback_id`, `created_at`)를 남겨 저장이 잇게 함. 남기지 못하면 None(`link` 와 같음)."""
    async def leave() -> bool:
        await conn.execute(WAIT_SQL, *report, answer.trace_id, answer.user_id)
        return False
    return await _try(conn, answer.trace_id, answer.deadline, leave)


async def _try(conn, trace_id: str, deadline: float, step: Callable[[], Awaitable]):
    """한 SAVEPOINT 라 무엇이 실패하거나 오래 걸려도 이 안의 일만 되돌아가고 신고(감사 줄)는 들어감. SAVEPOINT 를 만들고 푸는 문장은 시간
    상한 밖: 그 문장이 끊기면 바깥 트랜잭션까지 못 쓰게 됨."""
    try:
        async with conn.transaction(), asyncio.timeout_at(deadline):
            return await step()
    except Exception as e:
        _link_failed(trace_id, e)
        return None


def _link_failed(trace_id: str, error: Exception) -> None:
    """신고에 답변의 번호를 적지 못함. 기록을 잃은 것은 아님(그것은 `audit.write_failed`)."""
    log.warning("답변과 피드백을 잇지 못함 %s", type(error).__name__,
                extra={"event": "feedback.link_failed", "trace_id": trace_id, "code": type(error).__name__})


def link_later(pool, answer: Reported, report) -> None:
    """잇지 못한 신고를 응답 뒤에 한 번 더: 신고는 이미 받아 다시 오지 않고, 임시 줄은 기한 뒤 지워짐. 답변이 아직 저장되지 않았으면
    남긴 줄을 저장이 이음. 또 실패하면, 감사 줄이 따로 있는 답변은 잇기만 놓친 것이고 아니면 기록을 잃은 것."""
    user_id, trace_id = answer.user_id, answer.trace_id
    # shortcut: `feedback_only` 에서 `all` 로 바꾼 직후라 임시 줄이 있던 답변도 여기서는 감사 줄이 있다고 봄, 그 알림을 놓치는 일이 실제로 생기면 가름
    recorded = answer.mode == "all"

    async def again(conn) -> None:
        nonlocal recorded
        async with conn.transaction():
            await _lock(conn, trace_id)
            found = await got_answer(conn, user_id, trace_id)
            recorded = recorded or found
            await conn.execute(WAIT_SQL, *report, trace_id, user_id)
            if found or await _move(conn, user_id, trace_id):
                await conn.execute(LINK_SQL, trace_id, user_id)

    def failed(action: str, trace_id: str, error: Exception) -> None:
        if recorded:
            _link_failed(trace_id, error)
        else:
            write_failed(action, trace_id, error)
    write_later(pool, ACTION, trace_id, again, failed)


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

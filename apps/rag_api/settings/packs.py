"""업무 팩 조회 · 전환 · 평가 게이트(설정 API 명세 v0.5 3.1 · 3.2, 계획 v0.5 4절 E)."""
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.packs import PackListResponse, PackSwitchRequest, PackSwitchResponse, SyncDetails
from rag_api.settings.pipe_sync import sync_pipe
from rag_api.settings.snapshot import parse_gate_enforce, reload_app_snapshot
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.current_version import KST
from rag_shared.errors import CheckFailed
from rag_shared.packs import active_packs_setting_value, parse_active_packs_setting
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.pack_gate import PackGate

AVAILABLE_PACKS_SQL = """
        SELECT DISTINCT knowledge_pack
        FROM document
        WHERE knowledge_pack NOT IN ('base', 'benchmark')
        ORDER BY knowledge_pack
    """

_LOCK_ACTIVE_PACKS_SQL = """
SELECT setting_value::text AS val, version
FROM system_setting
WHERE setting_key = 'active_packs'
FOR UPDATE
"""

_GET_GATE_MODE_SQL = """
SELECT setting_value::text AS val
FROM system_setting
WHERE setting_key = 'pack_gate_mode'
"""

# 평가 종류(retrieval · qa · full)마다 가장 새 것 하나씩, 새 것부터.
# 보안 위반은 품질 유효 기간(`evaluation_days`)과 분리해 평가 종류별 마지막 결과를 끝까지 유지(`is_recent` 로 품질 기간만 구분).
_LATEST_EVALS_SQL = """
SELECT * FROM (
    SELECT DISTINCT ON (eval_scope) eval_id, eval_scope, recall_at_5, citation_precision,
           acl_leak_count, law_mix_count, passed, evaluated_at,
           (evaluated_at >= NOW() - make_interval(days => $2)) AS is_recent
    FROM pack_eval_run
    WHERE knowledge_pack = $1
    ORDER BY eval_scope, evaluated_at DESC, eval_id DESC
) latest
ORDER BY evaluated_at DESC, eval_id DESC
"""

_UPDATE_ACTIVE_PACKS_SQL = """
UPDATE system_setting
SET setting_value = $1::jsonb,
    version = version + 1,
    updated_by = $2
WHERE setting_key = 'active_packs'
RETURNING version
"""


@dataclass(frozen=True)
class GateEvaluation:
    security_ok: bool
    quality_ok: bool
    failure_code: str | None
    summary: dict[str, object]


def evaluate_pack_gate(
    evals: Sequence[Mapping[str, object]],
    *,
    enforce: bool,
    criteria: PackGate,
) -> GateEvaluation:
    """`pack_eval_run` 의 지표로 보안 · 품질 게이트를 직접 계산합니다(26차 3-2~3-5). `summary` 는 감사에 남는 것이라 그때의 기준도 적습니다. `evals` 는 평가 종류마다 가장 새 것 하나씩, 새 것부터.
    평가 종류별 마지막 보안 위반은 품질 유효 기간(`is_recent`)과 무관하게 막고(같은 종류를 다시 돌려 깨끗하면 풀림), 품질은 기간 내 지표마다 가장 새 값을 봅니다."""
    unsafe = next((row for row in evals if row["acl_leak_count"] or row["law_mix_count"]), None)
    recent = [row for row in evals if row.get("is_recent", True)]
    if unsafe is None and not recent:
        return GateEvaluation(
            security_ok=True,
            quality_ok=False,
            failure_code="NO_RECENT_EVAL",
            summary={
                "enforce": enforce,
                "passed": False,
                "reason": "NO_RECENT_EVAL",
                "eval_id": None,
                "eval_scope": None,
                "recall_at_5": None,
                "citation_precision": None,
                "acl_leak_count": None,
                "law_mix_count": None,
                "evaluated_at": None,
                "criteria": criteria.model_dump(),
            },
        )
    failure_code, blamed = ("SECURITY_VIOLATION", unsafe) if unsafe else _judge_quality(recent, criteria)
    row = blamed or recent[0]  # 막은 까닭이 된 줄, 없으면 기간 내 가장 새 줄

    summary: dict[str, object] = {
        "enforce": enforce,
        "passed": failure_code is None,
        "reason": failure_code,
        "eval_id": str(row["eval_id"]),
        "eval_scope": str(row["eval_scope"]),
        "recall_at_5": _number(row["recall_at_5"]),
        "citation_precision": _number(row["citation_precision"]),
        "acl_leak_count": int(row["acl_leak_count"]),
        "law_mix_count": int(row["law_mix_count"]),
        "row_passed": bool(row["passed"]),
        "evaluated_at": row["evaluated_at"].astimezone(KST).isoformat(),
        "criteria": criteria.model_dump(),
    }
    return GateEvaluation(security_ok=unsafe is None, quality_ok=failure_code is None, failure_code=failure_code, summary=summary)


def _number(value: object) -> float | None:
    return None if value is None else float(value)


def _judge_quality(evals: Sequence[Mapping[str, object]], criteria: PackGate) -> tuple[str | None, Mapping[str, object] | None]:
    """(막은 까닭, 그 줄). 검색 평가만 있으면 Recall@5 만 봄(26차 3-2)."""
    needed = {"recall_at_5": criteria.recall_at_5}
    if any(row["eval_scope"] != "retrieval" for row in evals):
        needed["citation_precision"] = criteria.citation_precision
    newest = {metric: next((row for row in evals if row[metric] is not None), None) for metric in needed}
    if None in newest.values():
        return "INCOMPLETE_METRICS", None
    below = next((row for metric, row in newest.items() if float(row[metric]) < needed[metric]), None)
    return ("QUALITY_BELOW_THRESHOLD", below) if below else (None, None)


async def list_available(conn_or_pool) -> list[str]:
    rows = await conn_or_pool.fetch(AVAILABLE_PACKS_SQL)
    return [row["knowledge_pack"] for row in rows]


async def get_packs(app, pool, trace_id: str) -> PackListResponse:
    """DB `system_setting('active_packs')` 정본과 PIPE `probe` 결과로 업무 팩 · 동기 상태를 반환합니다."""
    async with pool.acquire() as conn:
        available = await list_available(conn)
        snap = await reload_app_snapshot(app, conn)
    pipe_state = await sync_pipe(getattr(app.state, "pipe_sync_client", None), "probe", snap.active_packs_version)
    return PackListResponse(
        active_pack=snap.active_pack,
        available_packs=available,
        status="synced" if pipe_state == "synced" else "partial_sync",
        sync_details=SyncDetails(app="synced", pipe=pipe_state),
        trace_id=trace_id,
    )


async def switch_active_pack(
    app,
    pool,
    body: PackSwitchRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    pii_block: Collection[str],
    reauthenticated: bool = False,
) -> PackSwitchResponse:
    """업무 팩 전환(명세 v0.5 3.2): 유효성 → FOR UPDATE 무변경 → 게이트/사유 → DB+감사 원자 커밋 → APP 교체 + PIPE reload."""
    target = body.active_pack
    if not target or target != target.strip() or target in ("base", "benchmark"):
        raise ApiError(422, "VALIDATION_FAILED", "전환할 수 없는 업무 팩입니다.")

    async with pool.acquire() as conn:
        available = await list_available(conn)
        if target not in available:
            raise ApiError(422, "VALIDATION_FAILED", "문서가 적재되지 않은 업무 팩으로는 전환할 수 없습니다.")

        changed = False
        warnings: list[str] = []
        async with conn.transaction():
            row = await conn.fetchrow(_LOCK_ACTIVE_PACKS_SQL)
            if row is None:
                raise ApiError(503, "SERVICE_UNAVAILABLE", "활성 팩 설정을 확인하지 못했습니다.") from CheckFailed(
                    "system_setting('active_packs') 키가 없음"
                )
            current_pack = parse_active_packs_setting(row["val"])
            current_ver = int(row["version"])
            if current_pack == target:
                target_ver = current_ver
            else:
                gate_mode_row = await conn.fetchrow(_GET_GATE_MODE_SQL)
                enforce = parse_gate_enforce(gate_mode_row["val"]) if gate_mode_row is not None else False
                criteria = await read_policy(conn, "pack_gate")
                evals = await conn.fetch(_LATEST_EVALS_SQL, target, criteria.evaluation_days)
                gate = evaluate_pack_gate(evals, enforce=enforce, criteria=criteria)
                if not gate.security_ok:
                    raise ApiError(
                        409,
                        "CONFLICT",
                        "보안 검증(ACL 누수 또는 법령 혼입)에 위반된 팩으로는 전환할 수 없습니다.",
                        {"reason": gate.failure_code},
                    )
                if not gate.quality_ok:
                    if enforce:
                        raise ApiError(
                            409,
                            "CONFLICT",
                            "검증 게이트 강제 모드에서는 평가 기준을 충족하지 못한 팩으로 전환할 수 없습니다.",
                            {"reason": gate.failure_code},
                        )
                    if body.reason is None:
                        raise ApiError(
                            409,
                            "CONFLICT",
                            "최근 검증 기준을 충족한 평가 결과가 없어 강제 전환 사유가 필요합니다.",
                            {"reason": gate.failure_code},
                        )
                forced = not gate.quality_ok
                masked_reason, warnings = check_reason(body.reason, pii_block)

                payload = json.dumps(active_packs_setting_value(target), ensure_ascii=False)
                target_ver = int(await conn.fetchval(_UPDATE_ACTIVE_PACKS_SQL, payload, ctx.user_id))
                await audit.record(
                    conn,
                    "pack_switch",
                    ctx.user_id,
                    None,
                    {
                        **({"reauthenticated": True} if reauthenticated else {}),
                        "before": current_pack,
                        "after": target,
                        "forced": forced,
                        "reason": masked_reason,
                        "gate": gate.summary,
                        "trace_id": trace_id,
                    },
                    ip,
                )
                changed = True

        await reload_app_snapshot(app, conn)
    pipe_state = await sync_pipe(
        getattr(app.state, "pipe_sync_client", None),
        "reload" if changed else "probe",
        target_ver,
    )
    return PackSwitchResponse(
        active_pack=target,
        available_packs=available,
        status="synced" if pipe_state == "synced" else "partial_sync",
        sync_details=SyncDetails(app="synced", pipe=pipe_state),
        warnings=warnings,
        trace_id=trace_id,
    )

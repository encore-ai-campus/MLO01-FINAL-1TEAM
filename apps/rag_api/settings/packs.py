"""업무 팩 조회 · 전환 · 평가 게이트(설정 API 명세 v0.5 3.1 · 3.2, 계획 v0.5 4절 E)."""
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.packs import PackListResponse, PackSwitchRequest, PackSwitchResponse, SyncDetails
from rag_api.settings.pipe_sync import sync_pipe
from rag_api.settings.snapshot import apply_app_snapshot, load_app_snapshot, parse_gate_enforce
from rag_api.shared.config import Config
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.errors import CheckFailed
from rag_shared.limit_settings import request_limit
from rag_shared.packs import active_packs_setting_value, parse_active_packs_setting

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

_LATEST_EVAL_SQL = """
SELECT eval_id, eval_scope, recall_at_5, citation_precision,
       acl_leak_count, law_mix_count, passed, evaluated_at
FROM pack_eval_run
WHERE knowledge_pack = $1
  AND evaluated_at >= NOW() - make_interval(days => $2)
ORDER BY evaluated_at DESC, eval_id DESC
LIMIT 1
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
    eval_row: Mapping[str, object] | None,
    *,
    enforce: bool,
    recall5_min: float,
    citation_precision_min: float,
) -> GateEvaluation:
    """`pack_eval_run` 최근 행의 지표로 보안 · 품질 게이트를 직접 계산합니다(26차 3-2~3-5)."""
    if eval_row is None:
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
            },
        )
    scope = str(eval_row["eval_scope"])
    raw_recall = eval_row["recall_at_5"]
    raw_citation = eval_row["citation_precision"]
    recall5 = float(raw_recall) if raw_recall is not None else None
    citation = float(raw_citation) if raw_citation is not None else None
    acl_leaks = int(eval_row["acl_leak_count"])
    law_mix = int(eval_row["law_mix_count"])
    evaluated_at = eval_row["evaluated_at"]

    security_ok = acl_leaks == 0 and law_mix == 0
    if not security_ok:
        quality_ok = False
        failure_code: str | None = "SECURITY_VIOLATION"
    else:
        recall_ok = recall5 is not None and recall5 >= recall5_min
        citation_ok = True if scope == "retrieval" else (citation is not None and citation >= citation_precision_min)
        quality_ok = recall_ok and citation_ok
        if quality_ok:
            failure_code = None
        elif recall5 is None or (scope != "retrieval" and citation is None):
            failure_code = "INCOMPLETE_METRICS"
        else:
            failure_code = "QUALITY_BELOW_THRESHOLD"

    summary: dict[str, object] = {
        "enforce": enforce,
        "passed": security_ok and quality_ok,
        "reason": failure_code,
        "eval_id": str(eval_row["eval_id"]),
        "eval_scope": scope,
        "recall_at_5": recall5,
        "citation_precision": citation,
        "acl_leak_count": acl_leaks,
        "law_mix_count": law_mix,
        "row_passed": bool(eval_row["passed"]),
        "evaluated_at": evaluated_at.isoformat() if hasattr(evaluated_at, "isoformat") else str(evaluated_at),
    }
    return GateEvaluation(security_ok=security_ok, quality_ok=quality_ok, failure_code=failure_code, summary=summary)


async def list_available(conn_or_pool) -> list[str]:
    rows = await conn_or_pool.fetch(AVAILABLE_PACKS_SQL)
    return [row["knowledge_pack"] for row in rows]


async def get_packs(app, pool, trace_id: str) -> PackListResponse:
    """DB `system_setting('active_packs')` 정본과 PIPE `probe` 결과로 업무 팩 · 동기 상태를 반환합니다."""
    async with pool.acquire() as conn:
        available = await list_available(conn)
        snap = await load_app_snapshot(conn, current=getattr(app.state, "settings_snapshot", None))
    apply_app_snapshot(app, snap, on_pack_change=getattr(app.state, "on_pack_change", None))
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
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    pii_block: Collection[str],
) -> PackSwitchResponse:
    """업무 팩 전환(명세 v0.5 3.2): 유효성 → FOR UPDATE 무변경 → 게이트/사유 → DB+감사 원자 커밋 → APP 교체 + PIPE reload."""
    if request_limit("reason_max_chars", required=False) is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "사유 입력 한도 설정을 확인하지 못했습니다.") from CheckFailed(
            "api_limits.request.reason_max_chars 설정이 없음"
        )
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
                eval_row = await conn.fetchrow(_LATEST_EVAL_SQL, target, cfg.pack_gate_eval_max_age_days)
                gate = evaluate_pack_gate(
                    eval_row,
                    enforce=enforce,
                    recall5_min=cfg.pack_gate_recall5_min,
                    citation_precision_min=cfg.pack_gate_citation_precision_min,
                )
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

        snap = await load_app_snapshot(conn, current=getattr(app.state, "settings_snapshot", None))
    apply_app_snapshot(app, snap, on_pack_change=getattr(app.state, "on_pack_change", None))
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

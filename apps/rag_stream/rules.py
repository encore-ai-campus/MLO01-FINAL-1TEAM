"""이상한 일을 찾는 규칙 여섯의 판정. Flink 를 모르는 순수 함수이고 규칙의 값(`anomaly_rules`)은 부르는 쪽이 넘김. 때를 기다리는 일은 `watch.py`.

규칙은 두 가지: 시작한 일이 시한 안에 안 끝남(`STUCK`), 정한 시간 안에 서로 다른 것이 여러 번(`BURST`).
시각은 모두 DB 에 커밋된 때(`source.ts_ms`)의 밀리초.
"""
import json
from collections.abc import Iterator
from typing import NamedTuple

STUCK = ("ingestion_stuck", "restore_stuck")
SEVERITY = {"ingestion_stuck": "critical", "restore_stuck": "critical", "grade_a_probe": "critical",
            "mass_document_view": "warning", "mass_answer_view": "warning", "feedback_spike": "info"}
BATCH_VIAS = ("batch_import", "reconcile")
RESTORE_ACTIONS = ("doc_approve", "doc_rollback", "doc_reactivate")
PROBE_REASONS = ("grade_a_denied", "not_found")
NO_GRADE = [None, None]
DOC_ID_MAX = 64  # ops_debug_incident.doc_id
GRACE_MS = 30_000  # 시한이 지난 뒤 실제 시간으로 더 기다림: 시계가 먼저 뛰고 결과가 뒤에 읽힐 수 있음
TICK_MS = 10_000  # 기다리는 일을 다시 보는 주기: 시한을 줄여도 이미 기다리던 것이 따라옴
DONE_KEEP_MS = 3_600_000  # 결과가 시작보다 먼저 읽힐 때 끝난 것을 기억하는 시간


class Signal(NamedTuple):
    """한 규칙이 볼 것. 규칙과 열쇠마다 모임."""
    rule: str
    key: str
    at: int
    facts: dict


def _started(rule: str, key: str, at: int, kind: str | None, doc_id: str, trace_id: str | None, **ids) -> Signal:
    return Signal(rule, key, at, {"kind": kind, "doc_id": doc_id if len(doc_id) <= DOC_ID_MAX else None, "trace_id": trace_id, **ids})


def _seen(rule: str, key: str, at: int, trigger: str, trace_id: str | None, items: dict[str, list]) -> Signal:
    """`items` 는 셀 것 → [등급, 다른 부서인지]. 회사가 셀 것인지는 `counted` 가 정함."""
    return Signal(rule, key, at, {"trigger": trigger, "trace_id": trace_id, "items": items})


def _intake(row: dict, at: int) -> Iterator[Signal]:
    if row["kind"] != "ingest":
        return
    kind = "batch" if row["via"] in BATCH_VIAS else "markdown" if row["source_format"] == "md" else "converted"
    yield _started("ingestion_stuck", row["intake_id"], at, kind, row["doc_lineage_key"], row["trace_id"], intake_id=row["intake_id"])


def _result(row: dict, at: int, snapshot: bool) -> Iterator[Signal]:
    for rule, key in (("ingestion_stuck", row["intake_id"]), ("restore_stuck", row["job_id"] if row["job_type"] == "restore" else None)):
        if key:
            yield Signal(rule, key, at, {"finished": True, "snapshot": snapshot})


def _audit(row: dict, at: int) -> Iterator[Signal]:
    action, detail = row["action"], json.loads(row["detail_json"])
    trace_id, person = detail.get("trace_id"), row["actor_user_id"] or row["ip_address"]
    if action in RESTORE_ACTIONS and detail.get("deferred") and detail.get("job_id"):
        yield _started("restore_stuck", detail["job_id"], at, None, detail["doc_id"], trace_id, job_id=detail["job_id"])
    if not person:
        return
    if action == "acl_denied" and detail.get("reason") in PROBE_REASONS and trace_id:
        yield _seen("grade_a_probe", person, at, row["log_id"], trace_id, {trace_id: NO_GRADE})
    elif action == "doc_view":
        yield _seen("mass_document_view", person, at, row["log_id"], trace_id, {detail["doc_id"]: [detail.get("security_level"), detail.get("other_dept")]})
    elif action == "qa_answer":
        yield _seen("mass_answer_view", person, at, row["log_id"], trace_id, {d["doc_id"]: [d["security_level"], None] for d in detail["docs"] if d["shown"]})


def _feedback(row: dict, at: int) -> Iterator[Signal]:
    if row["feedback_type"] != "like":
        yield _seen("feedback_spike", row["feedback_type"], at, row["feedback_id"], row["trace_id"], {row["feedback_id"]: NO_GRADE})


READERS = {"document_intake": _intake, "auth_audit_log": _audit, "answer_feedback": _feedback}


def read_by(table: str, op: str) -> bool:
    """이상 찾기가 읽을 줄인지. 첫 스냅샷(`r`)에서는 작업 결과만: 나머지까지 읽으면 많은 감사 줄이 시계를 지금으로 밀어,
    뒤에 오는 결과를 못 기다리고 끝난 일로 울림."""
    return op != "r" or table == "pipeline_job_result"


def signals(table: str, op: str, row: dict, at: int) -> list[Signal]:
    """DB 의 한 줄이 규칙에 주는 것. 새로 들어온 줄(`c`)만 세고, 첫 스냅샷(`r`)에서는 작업 결과만 봄:
    슬롯이 버려진 사이에 온 결과는 스냅샷으로만 오므로, 버리면 끝난 일을 멈췄다고 알림."""
    if table == "pipeline_job_result":
        return list(_result(row, at, op == "r"))
    return list(READERS[table](row, at)) if op == "c" and table in READERS else []


def enabled(rule: str, settings: dict) -> bool:
    """답변을 모두 남기지 않는 회사에서는 답변으로 많이 본 것을 셀 수 없음."""
    return settings["anomaly_rules"][rule]["enabled"] and (rule != "mass_answer_view" or settings["answer_record"]["mode"] == "all")


def counted(items: dict[str, list], rule: dict) -> list[str]:
    """회사가 셀 것만: 셀 등급이거나 다른 부서의 문서. `other_dept` 가 없는 옛 줄과 비로그인(`null`)은 부서로는 세지 않음. 등급을 보지 않는 규칙은 모두."""
    if "levels" not in rule:
        return list(items)
    return [item for item, (level, other) in items.items() if level in rule["levels"] or (rule.get("other_depts") and other is True)]


def limit_ms(rule: str, kind: str | None, rules: dict) -> int:
    seconds = rules[rule]["seconds"]
    return (seconds[kind] if kind else seconds) * 1000


def count(seen: dict[str, int], items: list[str], at: int, rule: dict) -> tuple[dict[str, int], dict | None]:
    """`minutes` 분 안의 서로 다른 것을 모음 → (남길 것, 알릴 것). 알린 뒤에는 비움.
    Flink 의 창 대신 시각을 모아 둠: 늦게 온 줄도 세고, 바꾼 기준값이 바로 듣는다."""
    seen = {**seen, **{item: max(at, seen.get(item, 0)) for item in items}}
    newest = max(seen.values())
    seen = {item: at for item, at in seen.items() if at > newest - rule["minutes"] * 60_000}
    if len(seen) < rule["count"]:
        return seen, None
    return {}, {"count": len(seen), "limit": rule["count"], "minutes": rule["minutes"], "from_ms": min(seen.values()), "to_ms": newest}


def forget(seen: dict[str, int], now: int, rule: dict) -> dict[str, int]:
    """지난 것을 버림(시계가 갈 때)."""
    return {item: at for item, at in seen.items() if at > now - rule["minutes"] * 60_000}

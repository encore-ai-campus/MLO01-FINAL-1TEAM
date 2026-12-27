"""이상 찾기의 판정(apps/rag_stream/rules.py): 규칙마다 셀 것과 세지 않을 것."""
import copy
import json

import pytest

from rag_shared.policy_settings import DEFAULTS
from rag_stream import rules
from rag_stream.connector import HERE

SAVED = json.loads((HERE / "defaults.json").read_text(encoding="utf-8"))
RULES = SAVED["anomaly_rules"]
TOP, NEXT = RULES["mass_document_view"]["levels"]
MIN = 60_000


def test_defaults_are_those_of_the_applications():
    assert SAVED == {key: DEFAULTS[key].model_dump(mode="json") for key in ("anomaly_rules", "answer_record")}
    assert set(rules.SEVERITY) == set(RULES) - {"keep_days"}


def intake(**changes):
    return {"intake_id": "i-1", "kind": "ingest", "via": "upload", "doc_lineage_key": "D-1", "trace_id": "adm-1", "source_format": "md"} | changes


def audit(action, detail, **changes):
    return {"log_id": "l-1", "action": action, "actor_user_id": "u-1", "ip_address": "192.0.2.1", "detail_json": json.dumps({"trace_id": "t-1"} | detail)} | changes


def found(table, row, op="c"):
    return [(s.rule, s.key, s.facts) for s in rules.signals(table, op, row, 1000)]


def viewed(detail, settings=RULES):
    [(rule, key, facts)] = found("auth_audit_log", audit("doc_view", {"doc_id": "D-1"} | detail))
    assert (rule, key) == ("mass_document_view", "u-1")
    return rules.counted(facts["items"], settings[rule])


@pytest.mark.parametrize("changes, kind", [({}, "markdown"), ({"via": "builder"}, "markdown"), ({"source_format": "pdf"}, "converted"),
                                           ({"via": "batch_import", "source_format": "pdf"}, "batch"), ({"via": "reconcile"}, "batch")])
def test_an_intake_starts_waiting_with_its_own_limit(changes, kind):
    [(rule, key, facts)] = found("document_intake", intake(**changes))
    assert (rule, key, facts) == ("ingestion_stuck", "i-1", {"kind": kind, "doc_id": "D-1", "trace_id": "adm-1", "intake_id": "i-1"})
    assert rules.limit_ms(rule, kind, RULES) == RULES[rule]["seconds"][kind] * 1000


def test_what_is_not_waited_for():
    assert found("document_intake", intake(kind="delete")) == [] == found("document_intake", intake(), op="r")
    assert found("document_intake", intake(doc_lineage_key="batch/" + "x" * 90))[0][2]["doc_id"] is None  # 칸보다 긴 열쇠


def test_a_result_ends_the_wait_even_from_a_snapshot():
    row = {"job_id": "j-1", "job_type": "ingest", "intake_id": "i-1"}
    assert found("pipeline_job_result", row) == [("ingestion_stuck", "i-1", {"finished": True, "snapshot": False})]
    assert found("pipeline_job_result", row | {"job_type": "restore", "intake_id": None}, op="r") == [("restore_stuck", "j-1", {"finished": True, "snapshot": True})]
    assert found("pipeline_job_result", row | {"intake_id": None}) == []  # 버려진 예약


def test_a_restore_is_waited_for_from_its_request():
    asked = audit("doc_rollback", {"deferred": True, "job_id": "j-1", "doc_id": "D-1"})
    assert found("auth_audit_log", asked) == [("restore_stuck", "j-1", {"kind": None, "doc_id": "D-1", "trace_id": "t-1", "job_id": "j-1"})]
    assert found("auth_audit_log", asked, op="r") == [] == found("auth_audit_log", audit("doc_verify", {"doc_id": "D-1"}))
    assert rules.limit_ms("restore_stuck", None, RULES) == RULES["restore_stuck"]["seconds"] * 1000


@pytest.mark.parametrize("detail, counted", [
    ({"security_level": TOP}, True), ({"security_level": NEXT, "other_dept": False}, True), ({"security_level": "C", "other_dept": True}, True),
    ({"security_level": "C", "other_dept": False}, False), ({"security_level": "C", "other_dept": None}, False), ({"security_level": "C"}, False)])
def test_which_documents_count_as_opened(detail, counted):
    assert viewed(detail) == (["D-1"] if counted else [])


def test_the_company_chooses_what_counts():
    mine = copy.deepcopy(RULES)
    mine["mass_document_view"] |= {"levels": ["C"], "other_depts": False}
    assert viewed({"security_level": "C"}, mine) == ["D-1"] and viewed({"security_level": TOP, "other_dept": True}, mine) == []


def test_an_answer_counts_only_what_was_shown():
    docs = [{"doc_id": f"D-{i}", "security_level": level, "shown": shown} for i, (level, shown) in enumerate([(TOP, True), (TOP, False), ("C", True), (NEXT, True)])]
    [(rule, key, facts)] = found("auth_audit_log", audit("qa_answer", {"docs": docs}))
    assert (rule, key, facts["trigger"], facts["trace_id"]) == ("mass_answer_view", "u-1", "l-1", "t-1")
    assert rules.counted(facts["items"], RULES[rule]) == ["D-0", "D-3"]


def test_probing_is_counted_by_request_and_by_address_without_login():
    denied = audit("acl_denied", {"reason": "not_found"}, actor_user_id=None)
    assert found("auth_audit_log", denied) == [("grade_a_probe", "192.0.2.1", {"trigger": "l-1", "trace_id": "t-1", "items": {"t-1": [None, None]}})]
    assert found("auth_audit_log", audit("acl_denied", {"reason": "dept_forbidden"})) == []


def test_only_new_complaints_count():
    row = {"feedback_id": "f-1", "feedback_type": "error_report", "trace_id": None}
    assert [(rule, key) for rule, key, _ in found("answer_feedback", row)] == [("feedback_spike", "error_report")]
    assert found("answer_feedback", row, op="u") == [] == found("answer_feedback", row | {"feedback_type": "like"})


def test_counting_different_things_within_the_time():
    rule, held = {"minutes": 5, "count": 3}, {}
    for at, items in ((0, "ab"), (1 * MIN, "ab"), (5 * MIN + 1, "c")):  # a · b 는 1분에 다시 보였으므로 아직 5분 안
        held, hit = rules.count(held, items, at, rule)
    assert held == {} and hit == {"count": 3, "limit": 3, "minutes": 5, "from_ms": MIN, "to_ms": 5 * MIN + 1}
    held, hit = rules.count({"a": 0, "b": 0}, "c", 5 * MIN, rule)
    assert hit is None and held == {"c": 5 * MIN}
    # 늦게 읽힌 줄도 셈
    assert rules.count({"b": 2 * MIN, "c": 3 * MIN}, "a", MIN, rule)[1]["count"] == 3
    # 기준을 줄이면 모아 둔 것에 바로 들음
    assert rules.count({"a": 0}, "b", 1, rule | {"count": 2})[1]["count"] == 2
    assert rules.forget({"a": 0, "b": MIN}, 5 * MIN, rule) == {"b": MIN}


@pytest.mark.parametrize("mode, on", [("all", True), ("feedback_only", False), ("off", False)])
def test_answers_are_counted_only_when_all_are_recorded(mode, on):
    settings = {"anomaly_rules": RULES, "answer_record": SAVED["answer_record"] | {"mode": mode}}
    assert rules.enabled("mass_answer_view", settings) is on and rules.enabled("mass_document_view", settings)
    off = {"anomaly_rules": RULES | {"grade_a_probe": RULES["grade_a_probe"] | {"enabled": False}}, "answer_record": SAVED["answer_record"]}
    assert not rules.enabled("grade_a_probe", off)

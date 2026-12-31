"""정책 설정화 B: 신고 인용 판정(★1 · D5) · 내보내기 · 전이 표를 공용 값 · 설정으로 옮긴 뒤에도 고치기 전(B 병합 커밋)과
같은 결과인지 고정 파일로 대조. 고정 파일 `tests/fixtures/feedback_rules_before.json` 은 고치기 전 코드로 뜬 입력 · 결과다
(만든 스크립트는 저장소 밖 증거 폴더). 설정은 기본값."""
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from readers import default_reader, sees
from rag_api.auth.context import AuthContext
from rag_api.feedback import detail, export, process, review
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS

BEFORE = json.loads((Path(__file__).parents[1] / "fixtures" / "feedback_rules_before.json").read_text(encoding="utf-8"))
LEVELS = ["A", "B", "C", "D"]
AT = datetime(2026, 12, 21, tzinfo=UTC)
POLICY = DEFAULTS["feedback_policy"]


def test_judge_reason_and_dept_display_match_before(monkeypatch):
    for case in BEFORE["judge"]:
        document_level, target, allowed = case["input"]
        monkeypatch.setattr(review, "_archived_grade", lambda *_, t=target: None if t == "broken" else tuple(t))
        row = {"security_level": document_level, "is_current": target is None, "head": "", "document_allowed": allowed, "has_current": True}
        j = review.judge(row, sees((), ()))
        got = {"state": j.state, "levels": list(j.levels), "reason": j.reason, "hides_answer": j.hides_answer(()),
               "shows_dept": j.shows_dept}
        assert got == case["output"], case["input"]


def test_exportable_with_default_levels_matches_before():
    judgments = [review.UNVERIFIED, review.Judgment("denied", reason="header_unreadable")]
    judgments += [review.Judgment(state, levels, None if state == "visible" else "dept_forbidden")
                  for state in ("visible", "denied") for levels in itertools.product(LEVELS, LEVELS)]
    bits = "".join(str(int(export.exportable([("c1", None, a)] if a is b else [("c1", None, a), ("c2", None, b)],
                                             POLICY.golden_export_levels)))
                   for a, b in itertools.product(judgments, repeat=2))
    assert bits == BEFORE["exportable"]


@pytest.mark.parametrize("case", BEFORE["transitions"], ids=lambda c: "->".join(c["input"]))
def test_default_transition_table_matches_before(case):
    current, wanted = case["input"]
    ctx = AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role="ADMIN", dept_code="FIN",
                      active_pack="it_service", snapshot_at=AT)
    caller = detail.Caller(default_reader(ctx), {}, "t", None, "all", POLICY, DEFAULTS["input_pii_policy"].block_types, (), split=lambda version: {})
    row = {"review_status": current, "feedback_type": "wrong_answer", "resolution_note": None}
    try:
        got = sorted(process.process_changes(row, {"review_status": wanted}, AT, caller))
    except ApiError as e:
        got = ["error", e.http_status, e.extra["detail"]["reason"]]
    assert got == case["output"]

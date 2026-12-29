"""입력 개인정보 종류를 설정으로(정책 설정화 계획 1.1 C5 · D2): 막을 종류는 요청에 고정한 스냅샷의 `input_pii_policy.block_types`.

기본값에서는 지금 동작 · 안내 글과 같고(고정 파일 대조는 `test_policy_rules_before.py`), 회사가 연락처를 막는 종류로 옮기면
사유 · 신고 · QA 이력 · PIPE 업로드가 연락처를 막고 응답 문구에 연락처가 들어간다.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import settings_snapshot
from test_ingestion import DEPTS, DOC, upload
from test_ingestion import app as app  # noqa: F401  (고정물)

from rag_api.adapters.rest.deps import _REASON_400, pii_policy
from rag_api.contracts.qa import ConversationTurn
from rag_api.feedback.service import protect_texts
from rag_api.qa.rewrite import sanitize_history
from rag_api.shared.config import Config
from rag_api.shared.reasons import check_reason
from rag_pipeline import ingestion
from rag_shared.cleanse import LABELS, PII_BLOCK
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.policy_settings.input_pii_policy import _NUMBERED, _PLAIN, pii_phrase

BEFORE = json.loads((Path(__file__).parents[1] / "fixtures" / "policy_rules_before.json").read_text(encoding="utf-8"))["texts"]
PHONE_BLOCKED = parse_setting("input_pii_policy", {"block_types": [*sorted(PII_BLOCK), "phone_number"], "mask_types": ["salary"], "questions": "mask"})
PHONE = "담당자 010-1234-5678 확인"


def test_phrase_covers_every_known_type_and_default_texts_are_byte_same():
    assert set(_NUMBERED) | set(_PLAIN) == set(LABELS) and not set(_NUMBERED) & set(_PLAIN)
    default = DEFAULTS["input_pii_policy"]
    assert _REASON_400[0] == BEFORE["deps_reason_400"]
    assert ingestion.UPLOAD_BODY["requestBody"]["content"]["multipart/form-data"]["schema"]["properties"]["reason"][
        "description"] == BEFORE["upload_reason_description"]
    assert f"{{where}}에 {pii_phrase(default.block_types)}가 있습니다." == BEFORE["upload_400_message_template"]
    assert pii_phrase(PHONE_BLOCKED.block_types) == "주민·외국인등록·여권·운전면허·카드·계좌번호·연락처"
    assert pii_phrase(PHONE_BLOCKED.mask_types) == "급여"


def test_reason_check_blocks_phone_when_the_company_moves_it_to_block_types():
    assert check_reason(PHONE, DEFAULTS["input_pii_policy"]) == ("담당자 ●●●-●●●●-●●●● 확인", ["WARN:PII_IN_REASON"])
    with pytest.raises(ApiError) as e:
        check_reason(PHONE, PHONE_BLOCKED)
    assert e.value.http_status == 400 and "연락처" in e.value.message
    assert e.value.extra == {"issues": ["DATA:PII_IN_REASON:phone_number"]}


def test_feedback_and_qa_history_follow_the_setting():
    assert protect_texts({"comment": PHONE}, DEFAULTS["input_pii_policy"])[1] == ["WARN:PII_IN_REASON"]
    with pytest.raises(ApiError) as e:
        protect_texts({"comment": PHONE}, PHONE_BLOCKED)
    assert e.value.http_status == 400 and e.value.extra["issues"] == ["DATA:PII_IN_REASON:phone_number"]
    turns = [ConversationTurn(role="user", content=PHONE)]
    cfg = Config(database_url="x")
    assert sanitize_history(turns, cfg, pii_policy=PHONE_BLOCKED) == ()
    for policy, kept in ((DEFAULTS["input_pii_policy"], PHONE), (parse_setting("input_pii_policy", {"questions": "mask"}), "담당자 ●●●-●●●●-●●●● 확인"),
                         (PHONE_BLOCKED.model_copy(update={"questions": "off"}), PHONE)):
        assert [turn.content for turn in sanitize_history(turns, cfg, pii_policy=policy)] == [kept]


def test_request_reads_the_pinned_snapshot():
    snap = SimpleNamespace(input_pii_policy=PHONE_BLOCKED)
    req = SimpleNamespace(state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace(settings_snapshot=snap)))
    assert pii_policy(req) == PHONE_BLOCKED


def test_pipe_upload_blocks_phone_from_the_pipe_snapshot(app):  # noqa: F811
    app.state.settings_snapshot = settings_snapshot(departments=DEPTS, input_pii_policy=PHONE_BLOCKED)
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), reason=PHONE)
    assert res.status_code == 400, res.text
    assert res.json()["error"]["message"] == "업로드 사유에 주민·외국인등록·여권·운전면허·카드·계좌번호·연락처가 있습니다."
    assert res.json()["error"]["issues"] == ["DATA:PII_IN_REASON:phone_number"] and app.state.intake.jobs == {}


def test_added_items_are_written_only_when_they_are_not_the_default():
    """이 항목들을 모르는 옛 앱은 적힌 값을 거부하므로."""
    default = DEFAULTS["input_pii_policy"]
    assert (default.questions, default.feedback, default.documents) == ("off", "off", "review")
    assert set(default.model_dump(mode="json")) == {"block_types", "mask_types"}
    assert parse_setting("input_pii_policy", {"feedback": "protect", "documents": "review"}).model_dump(mode="json").keys() == {"block_types", "mask_types", "feedback"}

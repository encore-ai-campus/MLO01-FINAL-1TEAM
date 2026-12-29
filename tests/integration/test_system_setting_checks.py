"""system_setting 키마다 CHECK(증분 20261223_02 · 20261225_01 · 20261225_02 · 20261225_03 · 20261226_01 · 20261226_04 · 20261227_01 · 20261227_02 · 20261227_04 · 20261227_05 · 20261227_06 · 20261227_07 · 20261227_08 · 20261227_09 · 20261227_10 · 20261228_03 · 20261228_05 · 20261228_06 · 20261229_01 · 20261230_01 · 20261231_04 · 20261231_05 · 20261231_06 · 20261231_08 · 20261231_09 · 20261231_10 · 20261231_12 · 20261231_13)가 코드 검증과 같은 판정인지.

키마다 바른 예(기본값 포함)에서 자리 하나씩 바꾼 예를 자동으로 만들어(모든 자리에 다른 종류 넣기 · 칸 빼기 · 모르는 칸 · 목록
비우기 · 중복 · 허용 밖 값 · 긴 글자 · NUL · 코드가 아는 모든 허용 값 넣기) 코드 판정과 DB 판정(rag_app 으로 고쳐 넣기)을 견준다.
DB 는 한 연결 · 한 트랜잭션에서 PL/pgSQL 예외 블록(savepoint)으로 예마다 되돌림. 모델에 항목 · 허용 값을 더하고 CHECK 를
빠뜨리면 기본값 예 · 허용 값 넣기 예가 어긋나 실패한다(맨 아래 시험이 가짜 항목으로 확인).
active_packs 는 읽는 코드보다 DB 가 좁다(앱이 쓰는 꼴만): 코드는 받고 DB 는 막는 예는 `DB_STRICTER` 의
이름 붙인 경우만 되고, 그 밖에서 판정이 다르면 실패. 앱이 실제로 쓰는 꼴과 씨앗 행은 양쪽 모두 받아야 한다.
"""
import asyncio
import copy
import json
import random
import re
import sys
import time
import typing
from collections.abc import Callable, Iterator

from company_rules import COMPANIES
from integration_common import MIGRATIONS
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY
from pydantic import BaseModel, StrictBool, create_model
import pytest
from test_api_rate_limits import isolated_db

from rag_api.contracts.common import ApiError
from rag_api.settings.departments import sanitize_questions
from rag_api.settings.ojt import validate_ojt_questions
from rag_shared.cleanse import LABELS
from rag_shared.packs import active_packs_setting_value, parse_active_packs_setting
from rag_shared.policy.features import FEATURES
from rag_shared.policy_settings import DEFAULTS, KEYS, MOVED
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.policy_settings.request_limits import ORDERED, RequestLimitsPolicy

# 파이썬 str.strip() 이 지우는 모든 글자(전각 · 줄바꿈 없는 공백 · 탭 · 줄바꿈 …)와 지우지 않는 닮은 글자
STRIPPED = tuple(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace())
KEPT = ("\u200b", "\ufeff", "\u180e", "\u2060")

# 정책 키 밖 둘(코드 자리: packs.py parse_active_packs_setting · ojt.py 읽기 · 저장 검증)
OTHER_KEYS = ("active_packs", "public_ojt_questions")
UUID = "00000000-0000-4000-8000-0000000000aa"
MODEL = {"version": 1, "sha256": "ab" * 32}
# 옮긴 키의 옛 행도 읽는 원본이고, 섞여 도는 동안 앞 판의 앱이 고칠 수 있어 계속 견줌
MODELS = {**KEYS, **{moved.old_key: moved.model for moved in MOVED.values()}}
VALUES = {**DEFAULTS, "document_workflow_policy": DEFAULT_WORKFLOW_POLICY, "admin_features": AdminFeatures()}
# 모든 자리에 넣어 보는 값: null · 글자 · 빈 글자 · 정수 · 소수 · 음수 · 참/거짓 · 배열 · 객체
SCALARS = (None, "x", "", 0, 1.5, -1, True, False, [], {})
# 글자 자리 · 목록에 넣어 보는 이상한 글자: 앞뒤 공백(파이썬 strip 이 지우는 유니코드 공백 포함) · 33자 · NUL · NFC 아님 · '*'
ODD_STRINGS = (" x", "x ", "\u3000x", "x\u00a0", "x\u200b", "D" * 32, "D" * 33, "가" * 33, "a\x00b", "e\u0301", "*",
               "base", "benchmark", "it_service", UUID, UUID.upper(), "{" + UUID + "}", "urn:uuid:" + UUID, UUID.replace("-", ""),
               "{" + UUID, UUID + "}")


def _literals(tp, out: set[str]) -> None:
    """모델 타입 안의 Literal 값을 모두 모음(모델에 허용 값을 더하면 넣기 예도 늘어남)."""
    if typing.get_origin(tp) is typing.Literal:
        out.update(a for a in typing.get_args(tp) if isinstance(a, str))
        return
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        for field in tp.model_fields.values():
            _literals(field.annotation, out)
        return
    for arg in typing.get_args(tp):
        _literals(arg, out)


def _vocab() -> tuple[str, ...]:
    words: set[str] = set(LABELS) | {"open", "unknown_value"}
    for model in MODELS.values():
        _literals(model, words)
    return tuple(sorted(words))


VOCAB = _vocab()


def _wf(**changes) -> dict:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    for path, value in changes.items():
        node = raw
        *head, last = path.split("__")
        for part in head:
            node = node[part]
        node[last] = value
    return raw


def _limits(**changes) -> dict:
    return DEFAULTS["request_limits"].model_dump(mode="json") | changes


def _formats(**changes) -> dict:
    return DEFAULTS["upload_formats"].model_dump(mode="json") | changes


def _rule(**changes) -> dict:
    """칸을 다 적은 권한 규칙 하나."""
    return {"who": {"roles": ["EMPLOYEE"], "depts": ["HR"], "users": [UUID]}, "actions": ["browse", "extend"], "scope": ["FIN", "LGL"],
            "doc_types": ["ojt_guide"], "security_levels": ["C", "D"]} | changes


def _feature(**changes) -> dict:
    """칸을 다 적은 관리 화면의 규칙 하나."""
    return {"who": {"roles": ["EMPLOYEE"], "depts": ["HR"], "users": [UUID]}, "scope": ["FIN", "LGL"], "actions": ["review_feedback"]} | changes


def _work(*rules: dict, **changes) -> dict:
    """올리기 · 검수의 설정. 규칙 한 줄은 `_rule` 의 것."""
    return {"rules": [_rule(**{"actions": ["upload_new", "publish_new", "approve"]} | rule) for rule in rules],
            "deny": [{"who": {"roles": ["EMPLOYEE"], "users": [UUID]}, "actions": ["approve", "reject"], "when": "uploaded_by_me"}],
            "block_overwrite_pending_review": False} | changes


def _views(*rules: dict, hide=()) -> dict:
    """문서 보기의 설정. 규칙 한 줄은 칸을 다 적은 것에서 바꾼 것."""
    full = {"who": {"roles": ["EMPLOYEE"], "depts": ["HR"], "users": [UUID]}, "allowed_depts": ["ALL_EMP", "own_dept", "extra_depts", "LGL"], "doc_types": ["ojt_guide"]}
    return {"rules": [full | rule for rule in rules], "hide_answers_citing_levels": list(hide)}


def _anomaly(**changes) -> dict:
    return _changed("anomaly_rules", **changes)


def _tuning(**changes) -> dict:
    return _changed("search_tuning", **changes)


def _changed(key: str, **changes) -> dict:
    """기본값에서 `묶음__칸` 을 바꾼 것."""
    raw = DEFAULTS[key].model_dump(mode="json")
    for path, value in changes.items():
        *head, last = path.split("__")
        node = raw
        for part in head:
            node = node[part]
        node[last] = value
    return raw


def _sizes(**changes) -> dict:
    return {"chunking": DEFAULTS["index_profile"].chunking.model_dump() | changes}


def _random_anomaly(rnd: random.Random) -> dict:
    """여러 칸을 한꺼번에 바꾼 값. 자동 예는 한 자리씩만 바꿈. 열에 아홉은 바른 칸이라 모두 바른 값도 나옴."""
    def fill(node):
        if isinstance(node, dict):
            return {key: fill(child) for key, child in node.items()}
        if rnd.random() < 0.02:
            return rnd.choice((None, 0, -1, 10**6, "5", 1.5, [], ["A", "A"], True))
        if isinstance(node, bool):
            return rnd.random() < 0.5
        if isinstance(node, int):
            return rnd.randint(30, 365)
        return rnd.sample("ABCD", rnd.randint(0, 4))
    return fill(_anomaly())


def _roles(**changes) -> dict:
    """기본값에서 역할을 더하거나 바꾼 것."""
    return {"roles": DEFAULTS["roles"].model_dump(mode="json")["roles"] | changes}


def _evidence(**changes) -> dict:
    return DEFAULTS["answer_evidence"].model_dump(mode="json") | changes


def _covers(**changes) -> dict:
    return _evidence(coverage={"chunks": 10, "min": 0.4, "procedure": {"one": 0.25, "joined": 0.5}} | changes)


def _checks(*mins: tuple[str, object], **changes) -> dict:
    return _evidence(checks=[{"piece": f"{name}_documents", "min": least} for name, least in mins], **changes)


# 문구의 칸 → 그 칸에 정해진 이름. 앞의 것은 꼭 있어야 함
SENTENCES = {"insufficient": (), "cooperation_request": ("dept_name", "dept_owner"), "standard_template_header": ("title",), "scheduled_revision": ("effective_from",),
             "conflict_priority": ("title", "dept_name"), "conflict_ask_owner": ("dept_names",), "conflict_each_own": ("title", "dept_name", "other_title", "other_dept_name")}
NEEDED = {key: slots if key == "conflict_each_own" else slots[:1] for key, slots in SENTENCES.items()}  # 꼭 있어야 하는 이름
PARTS_OF_TEXT = ("{dept_name}", "{dept_owner}", "{title}", "{effective_from}", "{", "}", "{{", "}}", "{}", "{0}", "{title:>9}", "{title!r}", "{ title }", "dept_name", ":", "가", "문의", "a", " ",
                 "\n", "\t", "\r", "\x01", "\x1f", "\x7f", "\x85", "\u00a0", "\u2028", "\u2029", "\u200b", "\u3000", "\\", "|", "$", "<b>", "\U0001f600", "e\u0301")


def _random_texts(count: int) -> Iterator[dict]:
    """글 조각을 아무렇게나 이은 문구. 절반은 꼭 있어야 하는 이름을 넣어 받는 예도 많게."""
    rng = random.Random(20261227)
    for _ in range(count):
        key = rng.choice(tuple(SENTENCES))
        parts = rng.choices(PARTS_OF_TEXT, k=rng.randint(0, 5)) if rng.random() < 0.5 else rng.choices(("가", "문의", " ", "a", *(f"{{{s}}}" for s in SENTENCES[key])), k=rng.randint(1, 5))
        if NEEDED[key] and rng.random() < 0.7:
            for name in NEEDED[key]:
                parts.insert(rng.randint(0, len(parts)), f"{{{name}}}")
        yield {key: "".join(parts)}


def _limit_edges() -> Iterator[dict]:
    """항목마다 하한 · 하한 - 1 · 상한 · 상한 + 1(범위는 모델에서). 자동 예는 지금 값 언저리만 봄."""
    for name, field in RequestLimitsPolicy.model_fields.items():
        low = next(m.ge for m in field.metadata if getattr(m, "ge", None) is not None)
        high = next(m.le for m in field.metadata if getattr(m, "le", None) is not None)
        for edge in (low, low - 1, high, high + 1):
            yield _limits(**{name: edge})


# 키마다 바른 예: 기본값 · 빠져도 되는 칸을 뺀 꼴 · 가지를 다 타는 회사 값
BASES: dict[str, list] = {
    "document_workflow_policy": [
        _wf(),
        _wf(review__designated_reviewers=[
            {"user_id": UUID, "dept_codes": ["HR", "FIN"], "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": False},
            {"user_id": UUID, "dept_codes": ["*"], "doc_types": ["official_policy", "ojt_guide"], "can_approve": False,
             "can_reject": True}],
            review__roles={"EMPLOYEE": {"scope": "own_dept", "doc_types": ["ojt_guide"], "can_approve": False, "can_reject": True}},
            upload__roles__NEW_HIRE={"enabled": False}),
        {"upload": {"roles": {role: {"enabled": False} for role in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")}},
         "review": {"roles": {}}},
    ],
    "admin_features": [
        AdminFeatures().model_dump(mode="json"), {},
        {"audit_logs": {"roles": []}, "ontology": {}, "golden_export": {"roles": ["ADMIN", "DIVISION_HEAD"]},
         "feedback_review": {"roles": {"DEPT_MANAGER": {"scope": "own_dept"}, "EMPLOYEE": {"scope": "own_dept"}}}},
    ],
    "feedback_policy": [
        DEFAULTS["feedback_policy"].model_dump(mode="json"), {},
        {"transitions": {"open": ["in_review"], "in_review": ["resolved"]}, "final_states": ["resolved"],
         "golden_export_levels": ["C"]},
    ],
    "input_pii_policy": [
        DEFAULTS["input_pii_policy"].model_dump(mode="json"), {},
        {"block_types": [*DEFAULTS["input_pii_policy"].block_types, "phone_number"], "mask_types": ["salary"]},
        DEFAULTS["input_pii_policy"].model_dump(mode="json") | {"person_titles": ["매니저", "수석 매니저"]},
        {"questions": "off"}, {"questions": "mask", "person_titles": ["매니저"]},
        {"feedback": "off"}, {"documents": "review"}, {"feedback": "protect", "documents": "review", "questions": "mask"},
        {"document_score": 0.01, "hide_score": 0.05, "salary_check_score": 0.01, "salary_person_score": 0.3}, {"document_score": 0.4, "hide_score": 0.4, "salary_check_score": 0.3, "salary_person_score": 0.7},
    ],
    "ontology_policy": [
        DEFAULTS["ontology_policy"].model_dump(mode="json"), {},
        {"create_defaults": {"term_type": "policy", "security_level": "D"}, "change_requests": {"enabled": False, "roles": []}, "recommend_documents_max": 0, "recommend_overlap_min": 1},
    ],
    "retention_policy": [
        DEFAULTS["retention_policy"].model_dump(mode="json"),
        {"chunk_keep_versions": 1, "chunk_keep_years": 1, "audit_db_keep_quarters": 2, "job_result_keep_days": 7},
        {"chunk_keep_versions": 50, "chunk_keep_years": 10, "audit_db_keep_quarters": 20, "job_result_keep_days": 365},
    ],
    "request_limits": [_limits(), _limits(max_body_bytes=16384, upload_max_bytes=1, ojt_public_questions_min=0),
                       _limits(max_body_bytes=1048576, upload_max_bytes=20971520, audit_range_max_days=3652059)],
    "qa_history": [DEFAULTS["qa_history"].model_dump(mode="json"),
                   {"prompt_turns": 0, "include_assistant": False, "rewrite_mode": "off"}],
    "document_review_cycle": [
        DEFAULTS["document_review_cycle"].model_dump(mode="json"),
        {"default_months": 1, "rules": [], "expiry_notice_days": 1},  # `doc_types` · `include_packs` 가 생기기 전에 저장한 값
        {"default_months": 120, "expiry_notice_days": 365, "rules": [
            {"doc_types": ["official_policy", "ojt_guide"], "chapters": ["ch01", "정관"], "months": 120},
            {"doc_types": ["official_policy"], "chapters": [], "months": 1}]},
    ],
    "document_terms": [{"turn_on_after_grade_a": False}, {"turn_on_after_grade_a": True}],
    "law_sync": [DEFAULTS["law_sync"].model_dump(mode="json"),
                 {"enabled": False, "extra_law_ids": ["001872", "ADM-21828"], "excluded_law_ids": ["000001", "ADM-1"]}],
    "upload_formats": [_formats(), _formats(allowed=["md"]), _formats(allowed=["pdf", "md"], max_pages=600, timeout_seconds=300),
                       _formats(copy_ban_words=[]), _formats(copy_ban_words=["복사 금지", "COPY", "가" * 40])],
    "answer_record": [DEFAULTS["answer_record"].model_dump(mode="json"), {"mode": "off", "pending_hours": 1, "keep_days": 7},
                      {"mode": "feedback_only", "pending_hours": 168, "keep_days": 365}],
    "candidate_extraction": [DEFAULTS["candidate_extraction"].model_dump(mode="json"), {"enabled": False, "open_limit": 1, "docs_per_night": 1, "retry_days": 0},
                             {"enabled": True, "open_limit": 100000, "docs_per_night": 1000, "retry_days": 3650}],
    "dept_grants": [DEFAULTS["dept_grants"].model_dump(mode="json"), {"max_days": 1}, {"max_days": 3660}],
    "builder_limits": [_changed("builder_limits")],
    "auto_classify": [_changed("auto_classify"), _changed("auto_classify", min_confidence=1, sensitive_share=0, sensitive_depts=[], hold_words=[], rule_title_words=[], form_title_words=[], publish_clear=False)],
    "capture": [_changed("capture"), {"enabled": False, "max_bytes": 10_485_760, "code_prefixes": []}],
    "scan": [_changed("scan"), {"enabled": False, "max_pages": 1, "timeout_seconds": 3600}],
    "question_words": [_changed("question_words"), {"leave": ["안식월"], "money": ["복지포인트"], "case": ["워크숍 신청서"], "procedure": ["진행 절차"]}],
    "index_profile": [_changed("index_profile"), _sizes(target_min_chars=1, target_max_chars=2, tail_merge_max_chars=2, table_max_chars=2),
                      _sizes(table_max_chars=10_000, heading_extra_chars=10_000, tiny_chars=1)],
    "original_reconcile": [_changed("original_reconcile"), _changed("original_reconcile", close_removed=False, confirm_minutes=1440, max_removed=1000)],
    "document_permissions": [DEFAULTS["document_permissions"].model_dump(mode="json"), {"rules": [_rule()]},
                             {"rules": [{"who": {"roles": ["DEPT_MANAGER"]}, "actions": ["unpublish"], "scope": "own_dept"}]}],
    "upload_review_permissions": [_work({})],  # 모든 칸이 한 번씩. 기본값은 바꾸지 않은 채로 `MUST_ACCEPT` 에
    "document_view_permissions": [DEFAULTS["document_view_permissions"].model_dump(mode="json"), _views({}, hide=["B", "C"]),
                                  {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}],
    "roles": [DEFAULTS["roles"].model_dump(mode="json"), _roles(DIVISION_HEAD={"name": "본부장", "grade_a": ["own_dept", "ENG"], "can": ["change_a_access", "edit_permissions", "open_extra_a"]},
                                                                C_LEVEL={"name": "임원", "grade_a": "all"}, ADMIN={"name": "전산"})],
    "account_permissions": [DEFAULTS["account_permissions"].model_dump(mode="json"), {"rules": []},
                            {"rules": [{"who": {"roles": ["DIVISION_HEAD"], "depts": ["HR"], "users": [UUID]}, "roles": ["EMPLOYEE", "TEAM_LEAD"]}]},
                            {"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "roles": ["*"], "actions": ["set_end_date", "reactivate", "deactivate", "set_extra_depts", "grant_dept"]}]}],
    "feature_permissions": [DEFAULTS["feature_permissions"].model_dump(mode="json"), {"rules": []}, {"rules": [_feature()]}, {"rules": [_feature(scope="all", actions=["view_audit", "review_feedback"])]}],
    "anomaly_rules": [_anomaly(), _anomaly(keep_days=7, ingestion_stuck__enabled=False, mass_document_view__levels=[], mass_answer_view__enabled=False, mass_answer_view__levels=[])],
    "active_packs": [{"active_pack": "it_service", "active_packs": ["base", "it_service"]},
                     {"active_pack": "hr", "active_packs": ["hr", "base"]}],
    "pack_gate_mode": [{"enforce": False}, {"enforce": True}],
    "public_ojt_questions": [["첫 주 준비 사항을 알려주세요.", "계정 등록 절차는 어떻게 되나요?"], []],
    "answer_evidence": [_evidence(), _covers(), _checks(("official", 1), ("distinct", 2)), _checks(("distinct", 5))],
    "answer_texts": [DEFAULTS["answer_texts"].model_dump(mode="json")],
    "document_conflicts": [DEFAULTS["document_conflicts"].model_dump(mode="json"), {"priority": "ask_owner", "on_upload": "hold", "chunk_similarity_min": 1, "line_similarity_min": 0.01}],
    "search_tuning": [_tuning(), _tuning(expansion__mode="hierarchical", fusion__graph=0, fusion__expansion=0.01, fusion__related_documents=10, fusion__keyword=1)],
    "offboarding_purge": [DEFAULTS["offboarding_purge"].model_dump(mode="json"), {"enabled": False, "reasons": ["퇴사", "계약 끝"], "wait_days": 0, "min_digits": 7, "max_documents": 1}],
    "pack_gate": [DEFAULTS["pack_gate"].model_dump(mode="json"), {"recall_at_5": 1, "citation_precision": 0.5, "evaluation_days": 90}],
    "model_ranking": [{"champion": None, "shadow": None}, {"champion": MODEL, "shadow": None}, {"champion": MODEL, "shadow": {"version": 999_999_999, "sha256": "0" * 64}}],
    "model_gate": [DEFAULTS["model_gate"].model_dump(mode="json"), _changed("model_gate", not_refused_may_rise=3, may_drop__recall=0.02, may_drop__faithfulness=1, compute_ms_p95=50)],
    "training_data": [{"enabled": False}, {"enabled": True}],
}

# 회사가 적는 낱말의 목록(`auto_classify.Words`)
WORD_LISTS = (["가"], ["가나"], ["가" * 40], ["가" * 41], [" 가나"], ["가나\n"], ["가나", "가나"], ["가 나"], [1], "가나", [f"낱말{n}" for n in range(50)], [f"낱말{n}" for n in range(51)], None)
# 규칙에 적는 역할: 있는 이름, 회사가 만든 이름, 적지 못하는 이름, 꼴이 틀린 이름
ROLE_NAMES = ("ADMIN", "DIVISION_HEAD", "A2", "R" * 32, "COMPANY_ADMIN", "SYSTEM", "R" * 33, "R", "2A", "_A", "admin", "Admin", "DIVISION-HEAD", "ADMIN\n", " ADMIN", "본부장", "É2", "*", "")
# 서로 걸린 규칙(자동 예에도 들지만 이름을 대고 둠): 기본값 예 하나에서 바꾼 것
_PII = DEFAULTS["input_pii_policy"]
RELATED: dict[str, list] = {
    "document_workflow_policy": [
        _wf(upload__roles__EMPLOYEE__auto_publish_doc_types=["ojt_guide"]),            # 자동 게시 ⊆ 허용(되는 쪽)
        _wf(upload__roles__EMPLOYEE__auto_publish_doc_types=["official_policy"]),      # 허용 밖 자동 게시
        _wf(upload__roles__EMPLOYEE__auto_publish_security_levels=["A"]),
        _wf(upload__roles__EMPLOYEE__auto_publish_modes=["new"], upload__roles__EMPLOYEE__allowed_modes=["new_version"]),
        _wf(upload__roles__ADMIN__enabled=False),                                       # 끈 역할에 자동 게시
        _wf(upload__roles__EMPLOYEE__enabled=False),                                    # 끈 역할 · 자동 게시 없음(되는 쪽)
        _wf(review__roles__ADMIN__can_approve=False, review__roles__ADMIN__can_reject=False),
        _wf(review__roles__ADMIN__doc_types=[]),
        _wf(review__designated_reviewers=[{"user_id": UUID, "dept_codes": ["*", "HR"], "doc_types": ["ojt_guide"],
                                           "can_approve": True, "can_reject": True}]),
        _wf(review__designated_reviewers=[{"user_id": UUID, "dept_codes": [], "doc_types": ["ojt_guide"],
                                           "can_approve": True, "can_reject": True}]),
    ],
    "admin_features": [
        {"feedback_review": {"roles": {"DEPT_MANAGER": {"scope": "all"}, "C_LEVEL": {"scope": "all"}}}},
        *({"feedback_review": {"roles": {role: {"scope": "own_dept"}}}} for role in ROLE_NAMES), *({"golden_export": {"roles": [role]}} for role in ROLE_NAMES),
        {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"}}}},
        {"audit_logs": {"roles": ["DEPT_MANAGER"]}},
    ],
    "ontology_policy": [*({"change_requests": {"roles": [role]}} for role in ROLE_NAMES), *({"recommend_documents_max": n} for n in (0, 200, 201, -1, 20.0, None)),
                        *({"recommend_overlap_min": n} for n in (0, 0.0, 1e-9, 0.3, 1, 1.0, 1.0001, -0.1, "0.3", True, None))],
    "feedback_policy": [
        {"transitions": {"in_review": ["resolved"]}},                                    # open 에서 시작
        {"final_states": ["resolved", "dismissed", "in_review"]},                        # 끝 상태에서 나가는 전이
        {"transitions": {"open": ["in_review"]}},                                        # 표 밖 상태로 가는 전이
        {"transitions": {"open": ["resolved"]}, "final_states": ["resolved"]},
        {"golden_export_levels": []},
        {"golden_export_levels": ["B"]},
    ],
    "input_pii_policy": [
        {"block_types": list(_PII.block_types) + ["salary"]},                            # 막기 · 가리기 겹침
        {"block_types": list(_PII.block_types)[1:]},                                     # 지금 막는 종류를 뺌
        {"mask_types": ["phone_number"]},                                                 # 일곱 종류를 다 나누지 않음
        {"block_types": list(_PII.block_types) + ["salary"], "mask_types": ["phone_number"]},
        {"block_types": list(LABELS), "mask_types": []},
        *({"person_titles": v} for v in WORD_LISTS),
        *({"questions": v} for v in ("on", "", None, True, 1, ["mask"], {"mask": True}, "MASK", " mask")),
        *({"feedback": v} for v in ("mask", "on", "", None, True, 1, ["protect"], {"protect": True}, "PROTECT")),
        *({name: v} for name in ("document_score", "hide_score", "salary_check_score", "salary_person_score")
          for v in (0, 0.001, 0.02, 0.04, 0.05, 0.2, 0.3, 0.31, 0.35, 0.4, 0.41, 0.5, 0.7, 0.71, 1, -0.1, "0.3", "", None, True, [0.3], {})),
        *({"documents": v} for v in ("mask", "off", "", None, False, ["review"], {})),
    ],
    "request_limits": [
        *_limit_edges(),
        *(_limits(**{low: _limits()[high] + step}) for low, high in ORDERED for step in (0, 1)),  # 짝 규칙 9개의 되는 쪽 · 안 되는 쪽
        _limits(qa_question_max_chars=1000, qa_previous_query_max_chars=1000, qa_history_item_max_chars=1000),
        _limits(qa_question_max_chars=1000, qa_previous_query_max_chars=1000),
    ],
    "law_sync": [
        *({"enabled": True, "extra_law_ids": [], "excluded_law_ids": ids} for ids in (
            ["1872"], ["0018720"], ["ADM-"], ["ADM-021828"], ["ADM-0"], ["adm-21828"], ["21828"], ["LAW-API-001872"], ["001872\n"], [" 001872"],
            ["٠٠١٨٧٢"], ["ADM-" + "9" * 20], ["ADM-" + "9" * 21], ["001872", "001872"], ["001872", "001873"])),
        {"enabled": True, "extra_law_ids": ["001872"], "excluded_law_ids": ["001872"]},                    # 두 목록에 함께
        {"enabled": True, "extra_law_ids": ["001872"], "excluded_law_ids": ["ADM-21828", "001872"]},
        {"enabled": True, "extra_law_ids": ["001872"], "excluded_law_ids": ["ADM-1872"]},
    ],
    "upload_formats": [
        *(_formats(**change) for change in (
            {"allowed": ["docx", "hwpx", "pdf"]}, {"allowed": ["md"]}, {"allowed": ["md", "pdf"]}, {"review": []}, {"review": ["pdf"]},
            {"allowed": ["MD"]}, {"allowed": [["md"]]}, {"max_pages": 0}, {"max_pages": 1}, {"max_pages": 600}, {"max_pages": 601},
            {"timeout_seconds": 4}, {"timeout_seconds": 5}, {"timeout_seconds": 300}, {"timeout_seconds": 301},
            {"copy_ban_words": None}, {"copy_ban_words": "복사 금지"}, {"copy_ban_words": ["가"]}, {"copy_ban_words": ["가" * 41]}, {"copy_ban_words": [" 복사"]},
            {"copy_ban_words": ["복사", "복사"]}, {"copy_ban_words": [1]}, {"copy_ban_words": {}}, {"copy_words": []})),
    ],
    "answer_record": [DEFAULTS["answer_record"].model_dump(mode="json") | change for change in (
        {"pending_hours": 0}, {"pending_hours": 169}, {"keep_days": 6}, {"keep_days": 366}, {"mode": "ALL"}, {"mode": ["all"]})],
    "candidate_extraction": [DEFAULTS["candidate_extraction"].model_dump(mode="json") | change for change in (
        {"open_limit": 0}, {"open_limit": 100001}, {"docs_per_night": 0}, {"docs_per_night": 1001}, {"retry_days": -1}, {"retry_days": 3651}, {"open_limit": 500.0}, {"enabled": 1})],
    "dept_grants": [{"max_days": v} for v in (0, 1, 3660, 3661, 366.0, None, "366", True)],
    "builder_limits": [_changed("builder_limits", **{name: edge}) for name in DEFAULTS["builder_limits"].model_dump() for low, high in ((1, 200), (100, 200_000))
                       for edge in (low, low - 1, high, high + 1)],
    "auto_classify": [_changed("auto_classify", **change) for change in (
        *({"min_confidence": n} for n in (0.49, 0.5, 1, 1.01, "0.6", True, None)), *({"sensitive_share": n} for n in (-0.01, 0, 1, 1.01, "0", False)),
        *({"sensitive_depts": v} for v in (["HR", "HR"], ["*"], ["PUBLIC"], ["ALL_EMP"], ["own_dept"], ["HR "], [""], ["가" * 32], ["가" * 33], [1], "HR", None, [f"D{n}" for n in range(50)], [f"D{n}" for n in range(51)])),
        *({"hold_dept": v} for v in ("HR", "", "*", "PUBLIC", "ALL_EMP", "own_dept", "all", " HR", "가" * 33, ["COMMON"], None, 1)),
        *({name: v} for name in ("hold_words", "rule_title_words", "form_title_words") for v in WORD_LISTS),
        *({"publish_clear": v} for v in (True, False, "true", 1, None, [])), {"publish_formats": ["md"]})],
    "capture": [_changed("capture", **change) for change in (
        *({"max_bytes": n} for n in (0, 1, 10_485_760, 10_485_761, 5.0, "5", True)), {"enabled": 1}, {"enabled": None},
        *({"code_prefixes": v} for v in (["ERR-", "ERR-"], ["E"], ["E" * 20], ["E" * 21], ["ERR_", "HR-"], ["9ERR"], ["-"], ["ERR.*"], ["(E+)+"], ["ERR -"], [" ERR"], ["ERR-\n"], ["오류-"], ["ÉRR"], [""], [1], [["ERR-"]], "ERR-", None,
                                         [f"E{n}-" for n in range(20)], [f"E{n}-" for n in range(21)])))],
    "scan": [_changed("scan", **change) for change in (
        *({"max_pages": n} for n in (0, 1, 600, 601, 5.0, "5", True, None)), *({"timeout_seconds": n} for n in (9, 10, 3600, 3601, 60.5)), {"enabled": 1}, {"enabled": None}, {"review": False})],
    "question_words": [_changed("question_words", **{name: v}) for name in ("leave", "money", "case", "procedure") for v in WORD_LISTS],
    "index_profile": [{}, {"chunking": {}}, {"chunking": None}, {"chunking": [1]}, _changed("index_profile", generation=1), _sizes(more=1), _sizes(tiny_chars=0),
                      _sizes(tiny_chars=10_001), _sizes(tiny_chars=40.5), _sizes(tiny_chars="40"), _sizes(tiny_chars=True), _sizes(tiny_chars=None),
                      _sizes(target_min_chars=880), _sizes(target_max_chars=1051), _sizes(tail_merge_max_chars=1101), _sizes(table_max_chars=1049)],
    "original_reconcile": [_changed("original_reconcile", **change) for change in (
        *({"confirm_minutes": n} for n in (9, 10, 1440, 1441, 30.0)), *({"max_removed": n} for n in (0, 1, 1000, 1001, 5.0)), {"close_removed": 1}, {"close_removed": None})],
    "document_permissions": [
        {"rules": []}, {"rules": [_rule(), _rule()]},                                       # 똑같은 줄은 받음
        *({"rules": [_rule(), _rule(**change)]} for change in (
            {"scope": ["all"]}, {"scope": ["own_dept", "FIN"]}, {"scope": ["*"]}, {"scope": "FIN"}, {"scope": ["가" * 32]}, {"scope": ["가" * 33]},
            {"actions": ["approve"]}, {"actions": ["extend"]})),
        *({"rules": [_rule(who={"roles": ["ADMIN"]} | who)]} for who in (
            {"depts": ["*"]}, {"depts": ["*", "HR"]}, {"depts": ["own_dept"]}, {"users": ["*"]}, {"users": ["*", UUID]},
            {"users": [UUID.upper()]}, {"users": [UUID.replace("-", "")]}, {"users": [UUID + "\n"]}, *({"roles": [role]} for role in ROLE_NAMES))),
    ],
    "upload_review_permissions": [
        _work(), _work(deny=[]), _work({"scope": "own_dept"}, {"scope": "all"}),
        *(_work({"actions": actions}) for actions in (                                      # 바로 게시 · 종류 바꾸기에 올리기가 같은 줄에
            ["publish_new"], ["publish_version"], ["change_doc_type"], ["upload_new", "publish_version"], ["upload_version", "publish_new"],
            ["upload_new", "change_doc_type"], ["approve", "publish_new"], ["publish_new", "upload_new"], ["change_doc_type", "upload_version"])),
        _work({"formats": ["md"]}), *COMPANIES.values(),                                    # 형식은 규칙의 칸이 아님. 회사 예는 모두 받음
        _work({"actions": ["publish_new"]}, {"actions": ["upload_new"]}),                  # 다른 줄의 올리기는 세지 않음
        *(_work(deny=[{"who": {"roles": roles}, "actions": actions, "when": "uploaded_by_me"}]) for roles in (
            *([role] for role in ROLE_NAMES), ["COMPANY_ADMIN", "ADMIN"], ["ADMIN", "COMPANY_ADMIN"], ["COMPANY_ADMIN", "COMPANY_ADMIN"], ["ADMIN", "COMPANY_ADMIN", "COMPANY_ADMIN"], ["COMPANY_ADMIN", "SYSTEM"], ["COMPANY_ADMIN", 1], ["COMPANY_ADMIN", ["COMPANY_ADMIN"]], [], "COMPANY_ADMIN", {"COMPANY_ADMIN": 1}, None)
          for actions in (["publish_new"], ["publish_version", "approve"], ["publish_new", "publish_new"], ["upload_version"])),
        *(_work({"who": {"roles": [role]}}) for role in ROLE_NAMES),                       # 규칙에는 전사 관리자를 못 적음
        *(_work(deny=[deny]) for deny in (
            {"who": {"roles": ["ADMIN"]}, "actions": ["approve"]}, {"who": {"roles": ["ADMIN"]}, "actions": ["approve"], "when": "always"},
            {"who": {"roles": ["ADMIN"]}, "actions": ["upload_new"], "when": "uploaded_by_me"}, {"who": {"roles": ["ADMIN"]}, "actions": [], "when": "uploaded_by_me"})),
    ],
    "document_view_permissions": [
        _views(), _views({}, {}),                                                           # 규칙 0줄 · 똑같은 줄은 받음
        *(_views({}, {"allowed_depts": depts}) for depts in (
            ["own_dept"], ["extra_depts"], ["ALL_EMP"], ["own_dept", "own_dept"], ["own_dept", "all"], ["own_dept", "*"], ["own_dept", "PUBLIC"], ["PUBLIC"], ["*"], ["all"],
            "own_dept", "ALL_EMP", "FIN", ["가" * 32], ["own_dept", "가" * 33], ["own_dept", 1], [["own_dept"]])),
        *(_views({}, hide=levels) for levels in (["B"], ["C", "B"], ["A"], ["D"], ["B", "B"], ["b"])),
    ],
    "roles": [
        *(_roles(**{role: {"name": "새 역할"}}) for role in ROLE_NAMES),
        *(_roles(**{role: {"name": "바꾼 이름", "grade_a": depts}}) for role in ("COMPANY_ADMIN", "ADMIN", "DEPT_MANAGER", "NEW_HIRE", "DIVISION_HEAD") for depts in (
            "all", [], ["own_dept"], ["extra_depts"], ["extra_depts", "own_dept"], ["HR"], ["own_dept", "HR"], ["own_dept", "own_dept"], ["own_dept", "all"], ["*"], ["PUBLIC"], ["HR", "ALL_EMP"], "HR",
            ["own_dept", "가" * 32], ["own_dept", "가" * 33], ["own_dept", 1], [["own_dept"]])),
        *(_roles(**{role: {"name": "바꾼 이름", "can": can}}) for role in ("COMPANY_ADMIN", "ADMIN", "EMPLOYEE", "DIVISION_HEAD") for can in (
            [], ["review_a"], ["change_a_access"], ["edit_permissions", "change_a_access"], ["change_a_access", "change_a_access"], ["open_extra_a"], ["approve"], "review_a")),
        *(_roles(HEAD={"name": name}) for name in ("사원", "사원 ", "가" * 50, "가" * 51, "A", "a\x00b")),
    ],
    "account_permissions": [
        *({"rules": [{"who": {"roles": ["ADMIN"]}, "roles": roles}]} for roles in (["*"], ["*", "EMPLOYEE"], [], "*", ["EMPLOYEE", "EMPLOYEE"], ["EMPLOYEE", 1], *([role] for role in ROLE_NAMES))),
        *({"rules": [{"who": {"roles": [role]}, "roles": ["*"]}]} for role in ROLE_NAMES),
        {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"]}] * 2},
        *({"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": actions}]} for actions in (
            ["change_role"], ["reactivate", "change_role", "set_end_date"], [], None, "change_role", ["*"], ["change_role", "change_role"], ["deactivate"], ["grant_dept", "set_extra_depts"], ["signup"], ["change_role", 1], [["change_role"]])),
    ],
    "feature_permissions": [
        {"rules": [_feature(), _feature()]},
        *({"rules": [_feature(scope=scope, actions=actions)]} for scope in ("all", "own_dept", ["FIN"], ["*"], ["all"], ["own_dept", "FIN"], "FIN", [], ["가" * 33])
          for actions in (*([name] for name in FEATURES), ["review_feedback", "edit_dept_questions"], ["edit_dept_questions", "view_audit"], ["review_knowledge", "manage_departments"], ["browse"])),
        *({"rules": [_feature(who={"roles": [role]})]} for role in ROLE_NAMES),
    ],
    "answer_evidence": [
        *(_evidence(evidence_chunks=n) for n in (0, 1, 5, 6)),
        *(_evidence(**{name: value}) for name in ("similarity_min", "followup_min") for value in (0, 0.0, 1e-9, 1e-300, 1, 1.0, 1.0001, -0.1, "0.2")),
        *(_covers(**change) for change in ({"chunks": 1}, {"chunks": 20}, {"chunks": 21}, {"chunks": 0}, {"min": 0}, {"min": 1}, {"min": 1.5}, {"procedure": None}, {"procedure": {}},
                                           {"procedure": {"one": 0.2}}, {"procedure": {"one": 0, "joined": 0.5}}, {"procedure": {"one": 1, "joined": 1.1}})),
        *(_checks(("official", a), ("distinct", b), evidence_chunks=n) for n in (1, 2, 3, 5) for a in (0, 1, 3, 5, 6) for b in (1, 2, 3, 5, 6)),
        *(_checks(*mins) for mins in ((("official", 1),), (("distinct", 2),), (("distinct", 2), ("distinct", 3)), (("official", 1), ("official", 1)), (("official", 2.0),), (("official", None),), (("other", 1),))),
        _evidence(checks=["official_documents"]), _evidence(checks=[{"piece": "official_documents"}]), _evidence(checks=[{"min": 1}]), _evidence(checks={}),
    ],
    "answer_texts": [
        {}, {"personal_guides": {}}, {"legal_disclaimer": {}}, {"legal_disclaimer": {"depts": []}}, {"legal_disclaimer": {"depts": ["FIN"]}}, {"legal_disclaimer": {"depts": ["HR", "HR"]}},
        *({"legal_disclaimer": {"depts": depts}} for depts in (["*"], ["all"], ["own_dept"], "HR", None, [1], ["가" * 32], ["가" * 33])),
        *({key: "가" * n + "".join(f"{{{s}}}" for s in slots)} for key, slots in SENTENCES.items() for n in (1, 499, 500, 501)),
        *({key: "가" * (500 - len(slots[0]) - 2) + f"{{{slots[0]}}}"} for key, slots in SENTENCES.items() if slots),
        *({"conflict_each_own": "".join(f"{{{s}}}" for s in SENTENCES["conflict_each_own"] if s != left)} for left in SENTENCES["conflict_each_own"]),
        *({key: f"{{{name}}}"} for key in SENTENCES for name in ("dept_names", "dept_name", "dept_owner", "title", "effective_from")),
        *({"personal_guides": {name: "포털"}} for name in ("payroll", "default", "vacation")),
        *_random_texts(6000),
    ],
    "anomaly_rules": [_anomaly(**{path: edge}) for path, low, high in (
        ("keep_days", 7, 365), *((f"ingestion_stuck__seconds__{name}", 30, 86400) for name in ("markdown", "converted", "batch")), ("restore_stuck__seconds", 30, 86400),
        *((f"{name}__{item}", 1, top) for name in ("grade_a_probe", "mass_document_view", "mass_answer_view", "feedback_spike") for item, top in (("minutes", 10080), ("count", 100000))))
        for edge in (low, low - 1, high, high + 1)]
        + [_anomaly(**{f"{name}__enabled": on, f"{name}__levels": levels, **extra}) for on in (True, False) for levels in ([], ["C"]) for name, extra in (  # 켠 규칙에 셀 것이 있는지
            ("mass_answer_view", {}), ("mass_document_view", {"mass_document_view__other_depts": False}), ("mass_document_view", {"mass_document_view__other_depts": True}))]
        + [_random_anomaly(random.Random(seed)) for seed in range(300)],
    "search_tuning": [_tuning(**{path: edge}) for path, low, high in (
        ("candidates__keyword", 5, 100), ("candidates__vector", 5, 100), ("candidates__results", 10, 100), ("fusion__rrf_k", 1, 1000), ("expansion__concepts", 1, 20), ("expansion__tokens", 1, 20),
        ("graph__seed_documents", 1, 10), ("graph__hops", 1, 5), ("display__snippet_chars", 50, 1000), ("display__snippets_per_document", 1, 5), ("display__references", 0, 20),
        ("display__related_laws", 0, 10), ("display__hidden_notices", 0, 10), ("min_ms", 300, 1000)) for edge in (low, low - 1, high, high + 1)]
        + [_tuning(**{f"fusion__{name}": weight}) for name in ("keyword", "vector", "graph", "expansion", "related_documents") for weight in (0, 0.0, 0.009, 0.01, 0.0100001, 10, 10.0, 10.01, -0.01)]
        + [_tuning(expansion__mode=mode) for mode in ("off", "flat", "hierarchical", "FLAT", "", "on", True)],
    "offboarding_purge": [_changed("offboarding_purge", **{name: v}) for name, low, high in (("wait_days", 0, 365), ("min_digits", 7, 20), ("max_documents", 1, 100000))
                          for v in (low, high, low - 1, high + 1, float(low), None)]
        + [_changed("offboarding_purge", reasons=v) for v in ([], ["a", "a"], ["*"], ["*", "a"], [" a"], ["a\n"], ["가" * 100], ["가" * 101], [1])],
    "document_conflicts": [_changed("document_conflicts", **{name: v}) for name in ("chunk_similarity_min", "line_similarity_min") for v in (0, 5e-324, 1, 1.0001, -0.1, "0.3")]
        + [_changed("document_conflicts", priority=v) for v in ("department", "company_wide", "ask_owner", "each_own", "document", None)],
    "pack_gate": [_changed("pack_gate", **{name: v}) for name in ("recall_at_5", "citation_precision") for v in (0, 5e-324, 0.01, 1, 1.0, 1.0001, -0.1)]
        + [_changed("pack_gate", evaluation_days=v) for v in (0, 1, 90, 91)] + [_changed("pack_gate", law_mix_count=1)],
    "model_ranking": [{"champion": MODEL | change, "shadow": None} for change in ({"version": 0}, {"version": 1.0}, {"version": 999_999_999}, {"version": 1_000_000_000}, {"version": "1"}, {"sha256": "AB" * 32},
                                                                                {"sha256": "ab" * 31}, {"sha256": "ab" * 32 + "\n"}, {"slot": "ranking"})] + [{"champion": None, "shadow": None, "on_failure": "rule"}],
    "model_gate": [_changed("model_gate", **{f"may_drop__{name}": v}) for name in ("recall", "answer_points", "faithfulness") for v in (0, 5e-324, 0.5, 1, 1.0, 1.0001, -0.1)]
        + [_changed("model_gate", not_refused_may_rise=v) for v in (0, 100, 101, -1)] + [_changed("model_gate", compute_ms_p95=v) for v in (0, 1, 50, 51, 10.0)] + [_changed("model_gate", leaks=1)],
    "active_packs": [
        {"active_pack": "hr", "active_packs": ["base", "it_service"]},
        {"active_pack": "hr", "active_packs": ["hr"]},
        {"active_pack": "hr", "active_packs": ["base", "hr", "benchmark"]},
        {"active_pack": "base", "active_packs": ["base"]},
    ],
}


def _children(node) -> Iterator[tuple[object, object]]:
    if isinstance(node, dict):
        yield from node.items()
    elif isinstance(node, list):
        yield from enumerate(node)


def _variants(node) -> Iterator[object]:
    """이 자리 하나를 바꾼 값들."""
    yield from SCALARS
    if isinstance(node, dict):
        yield {**node, "zz_unknown": 1}
        for key in node:
            yield {k: v for k, v in node.items() if k != key}                           # 칸 빼기
            for word in VOCAB:
                if word not in node:
                    yield {**{k: v for k, v in node.items() if k != key}, word: node[key]}  # 칸 이름 바꾸기
                    yield {**node, word: node[key]}                                      # 같은 값으로 칸 더하기
    elif isinstance(node, list):
        if node:
            yield node + node[:1]                                                         # 같은 값 두 번
            yield node[1:]
        for word in (*VOCAB, *ODD_STRINGS):
            yield node + [word]
    elif isinstance(node, str):
        yield from (*VOCAB, *ODD_STRINGS)
    elif isinstance(node, int) and not isinstance(node, bool):
        yield from (node - 1, node + 1, float(node), str(node), node * 1000)


def mutations(value) -> Iterator[object]:
    """`value` 의 모든 자리(뿌리 포함)에서 하나씩 바꾼 값."""
    yield value
    stack = [((), value)]
    while stack:
        path, node = stack.pop()
        for variant in _variants(node):
            yield _replace(value, path, variant)
        stack.extend((path + (k,), child) for k, child in _children(node))


def _replace(value, path, new):
    if not path:
        return copy.deepcopy(new)
    out = copy.deepcopy(value)
    node = out
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = copy.deepcopy(new)
    return out


def _seeds() -> dict[str, list]:
    """증분 20261209_03 의 씨앗 행 셋(그 SQL 에서 읽음)."""
    sql = (MIGRATIONS / "20261209_03_settings.sql").read_text(encoding="utf-8")
    rows = re.findall(r"\('(\w+)', '((?:[^']|'')*)'::jsonb\)", sql)
    assert {key for key, _ in rows} == {*OTHER_KEYS, "pack_gate_mode"}
    return {key: [json.loads(raw.replace("''", "'"))] for key, raw in rows}


# 앱이 실제로 쓰는 꼴(팩 전환 · 공개 질문 저장 · 정책 기본값)과 씨앗 행: 코드 · DB 모두 받아야 함
MUST_ACCEPT: dict[str, list] = {key: list(values) for key, values in _seeds().items()}
MUST_ACCEPT["active_packs"] += [active_packs_setting_value(pack) for pack in ("it_service", "hr", "finance_ops", "인사 팩")]
MUST_ACCEPT["public_ojt_questions"] += [
    validate_ojt_questions(raw, min_items=0, max_items=5, max_chars=500)
    for raw in (["  첫 주 준비는?\u3000", "e\u0301 질문", "\t계정은?\n", "첫 주 준비는?"], [])]
MUST_ACCEPT["pack_gate_mode"] += [{"enforce": True}, {"enforce": False}]
for _key in MODELS:
    # 저장 API 는 모델 덤프를 넣으므로 바른 예마다의 덤프도 받아야 함(기본값에 안 나오는 중첩 모델의 새 항목을 잡음)
    MUST_ACCEPT[_key] = [VALUES[_key].model_dump(mode="json"),
                         *(MODELS[_key].model_validate_json(json.dumps(b)).model_dump(mode="json") for b in BASES[_key])]
MUST_ACCEPT["upload_review_permissions"] += COMPANIES.values()

# 앞뒤 공백 판정: strip() 이 지우는 글자 하나하나와 지우지 않는 닮은 글자를 앞 · 뒤에 붙임
WHITESPACE: dict[str, list] = {
    "public_ojt_questions": [[q] for c in (*STRIPPED, *KEPT) for q in (c + "질문", "질문" + c, "질" + c + "문")],
    "document_review_cycle": [
        {"default_months": 6, "expiry_notice_days": 30, "rules": [{"doc_types": ["ojt_guide"], "chapters": [chapter], "months": 6}]}
        for c in (*STRIPPED, *KEPT) for chapter in (c + "ch01", "ch01" + c, "ch" + c + "01")],
    "document_permissions": [{"rules": [_rule(scope=[code])]} for c in (*STRIPPED, *KEPT) for code in (c + "HR", "HR" + c)],
    "feature_permissions": [{"rules": [_feature(scope=[code])]} for c in (*STRIPPED, *KEPT) for code in (c + "HR", "HR" + c)],
    "document_view_permissions": [_views({"allowed_depts": ["own_dept", code]}) for c in (*STRIPPED, *KEPT) for code in (c + "HR", "HR" + c)],
    "answer_texts": [*({"insufficient": text} for c in (*STRIPPED, *KEPT) for text in (c + "없음", "없음" + c, "없" + c + "음")),
                     *({"insufficient": f"없{chr(n)}음"} for n in (*range(1, 0x20), *range(0x7e, 0xa2), 0x2027, 0x2028, 0x2029, 0x202a)),
                     *({"legal_disclaimer": {"depts": [code]}} for c in (*STRIPPED, *KEPT) for code in (c + "HR", "HR" + c))],
    "roles": [_roles(HEAD=role) for c in (*STRIPPED, *KEPT) for role in ({"name": c + "본부장"}, {"name": "본부장" + c}, {"name": "본부장", "grade_a": ["own_dept", c + "HR"]}, {"name": "본부장", "grade_a": ["HR" + c]})],
    "upload_review_permissions": [_work({"scope": [code]}) for c in (*STRIPPED, *KEPT) for code in (c + "HR", "HR" + c)],
    "active_packs": [{"active_pack": p, "active_packs": ["base", p]} for c in (*STRIPPED, *KEPT) for p in (c + "hr", "hr" + c)],
}

# 코드(읽기)는 받지만 DB 는 막는 경우(active_packs 는 앱이 쓰는 꼴만 받음). 이 밖에서 다르면 실패
DB_STRICTER: dict[str, dict[str, Callable[[object], bool]]] = {
    "active_packs": {
        "모르는 항목": lambda v: bool(set(v) - {"active_pack", "active_packs"}),
        "목록 중복": lambda v: len(v["active_packs"]) != len(set(v["active_packs"])),
    },
}


def examples(key: str) -> list[str]:
    seen: dict[str, None] = {}
    for base in BASES[key]:
        for value in mutations(base):
            seen.setdefault(json.dumps(value, ensure_ascii=False), None)
    for value in (*RELATED.get(key, ()), *MUST_ACCEPT.get(key, ()), *WHITESPACE.get(key, ())):
        seen.setdefault(json.dumps(value, ensure_ascii=False), None)
    return list(seen)


def _stricter(key: str, normalized: str) -> str | None:
    """코드는 받고 DB 는 막은 예가 이름 붙인 경우면 그 이름."""
    value = json.loads(normalized)
    return next((name for name, hit in DB_STRICTER.get(key, {}).items() if hit(value)), None)


def _accepts(check: Callable[[str], object], text: str) -> bool:
    try:
        check(text)
    except (ValueError, ApiError):
        return False
    return True


def _ojt(text: str) -> None:
    # 읽기(sanitize_questions)가 빈 목록으로 대체하지 않고, 저장 검증(개수 · 길이 상한은 request_limits 설정 값이라 빼고)을
    # 거친 저장 꼴과 같아야 받음
    value = json.loads(text)
    if not isinstance(value, list) or list(sanitize_questions(text)) != value:
        raise ValueError("public_ojt_questions is not a list of strings")
    if validate_ojt_questions(value, min_items=0, max_items=len(value), max_chars=10**9) != value:
        raise ValueError("public_ojt_questions is not in the stored form")


CODE: dict[str, Callable[[str], object]] = {
    **{key: model.model_validate_json for key, model in MODELS.items()},
    "active_packs": parse_active_packs_setting,
    "public_ojt_questions": _ojt,
}

# 예마다 rag_app 으로 넣고(행이 있으면 고침) 되돌림. (SQLSTATE 또는 '', DB 가 읽는 JSON 글)
TRY_SQL = """
CREATE FUNCTION pg_temp.try_settings(p_key text, p_values text[]) RETURNS TABLE (state text, normalized text)
LANGUAGE plpgsql AS $f$
DECLARE
    v text;
BEGIN
    FOREACH v IN ARRAY p_values LOOP
        normalized := NULL;
        BEGIN
            normalized := v::jsonb::text;
            INSERT INTO public.system_setting (setting_key, setting_value) VALUES (p_key, v::jsonb)
            ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value;
            state := '';
            RAISE EXCEPTION USING ERRCODE = 'P0099';
        EXCEPTION WHEN SQLSTATE 'P0099' THEN
            NULL;
        WHEN OTHERS THEN
            state := SQLSTATE;
        END;
        RETURN NEXT;
    END LOOP;
END;
$f$;
"""
def _judge(key: str, must: bool, row, check: Callable[[str], object]) -> tuple[str | None, bool]:
    """예 하나의 (어긋나면 'wrong' · 따로 세는 예면 그 이름 · 같으면 None, 코드 판정). DB 거부는 CHECK 위반(23514)이어야 함.
    넣을 수 없는 예는 SQLSTATE 가 아니라 JSONB 로 바꾸지 못했는지로 가름(CHECK 안의 형 변환도 22P02 를 냄)."""
    unstorable = row["normalized"] is None
    code_ok = not unstorable and _accepts(check, row["normalized"])
    db_ok = row["state"] == ""
    if must:
        return (None if code_ok and db_ok else "wrong"), code_ok
    if unstorable:
        return f"{key}:unstorable", code_ok
    if code_ok and row["state"] == "23514" and (name := _stricter(key, row["normalized"])):
        return f"{key}:stricter:{name}", code_ok
    return (None if code_ok == db_ok and (db_ok or row["state"] == "23514") else "wrong"), code_ok


async def compare(conn, code: dict[str, Callable[[str], object]], keys, *, part: slice = slice(None)) -> tuple[dict[str, int], list[tuple]]:
    """키마다 예 수와 어긋난 예(키, 예, 코드 판정, DB SQLSTATE). 한 트랜잭션 안에서 하고 모두 되돌림.
    `counts` 의 `<키>:unstorable` 은 JSONB 가 못 담는 예(NUL), `<키>:stricter:<이름>` 은 DB_STRICTER 로 넘긴 예."""
    counts, wrong = {}, []
    tr = conn.transaction()
    await tr.start()
    try:
        await conn.execute(TRY_SQL)
        await conn.execute("SET LOCAL ROLE rag_app")  # 정책 API 와 같은 계정 · 같은 넣기(행이 있으면 고침)
        for key in keys:
            texts = examples(key)[part]
            rows = await conn.fetch("SELECT state, normalized FROM pg_temp.try_settings($1, $2)", key, texts)
            counts[key] = len(texts)
            must = {json.dumps(v, ensure_ascii=False) for v in MUST_ACCEPT.get(key, ())}
            for text, row in zip(texts, rows, strict=True):
                tag, code_ok = _judge(key, text in must, row, code[key])
                if tag == "wrong":
                    wrong.append((key, text, code_ok, row["state"]))
                elif tag:
                    counts[tag] = counts.get(tag, 0) + 1
    finally:
        await tr.rollback()
    return counts, wrong


@pytest.fixture(scope="module")
def on_db():
    """DB 하나를 키마다 나눈 시험이 함께 씀(예마다 되돌리므로 섞이지 않음). `on_db(async fn(db))`."""
    with asyncio.Runner() as runner:
        opened = isolated_db()
        db = runner.run(opened.__aenter__())
        yield lambda fn: runner.run(fn(db))
        runner.run(opened.__aexit__(None, None, None))


def test_every_setting_key_has_its_own_check(on_db):
    names = {r["conname"] for r in on_db(lambda db: db.owner.fetch(
        "SELECT conname FROM pg_constraint WHERE conrelid = 'public.system_setting'::regclass AND contype = 'c'"))}
    assert {f"chk_system_setting_{key}" for key in CODE} <= names, "등록부 키마다 CHECK 하나"


# 예가 많은 키는 나눠 셈: 시험 하나가 오래 걸리지 않고, 어느 몫이 어긋났는지 보임
PARTS = {"document_workflow_policy": 6}


@pytest.mark.parametrize("key, part", [(key, part) for key in CODE for part in range(PARTS.get(key, 1))])
def test_the_db_judges_like_the_code(on_db, key, part, capsys):
    started = time.monotonic()
    counts, wrong = on_db(lambda db: compare(db.owner, CODE, (key,), part=slice(part, None, PARTS.get(key, 1))))
    seconds = time.monotonic() - started
    with capsys.disabled():
        print(f"\n[setting checks] {seconds:.1f}s {counts}")
    assert not wrong, "\n".join(f"{key}: code={'accept' if ok else 'reject'} db={state or 'accept'} {text}"
                                for key, text, ok, state in wrong[:40])
    # DB 가 더 좁은 경우마다 실제로 막은 예가 있어야 함(DB 가 다시 느슨해지면 실패)
    assert not [name for name in DB_STRICTER.get(key, ()) if not counts.get(f"{key}:stricter:{name}")]
    assert seconds < 30


def test_a_model_item_without_its_check_makes_the_comparison_fail():
    """가짜 항목(기본값 있는 참/거짓)을 더한 모델로 견주면 기본값 예가 어긋남: CHECK 를 빠뜨린 항목을 이 시험이 잡는다."""
    fake = create_model("FakeOntologyPolicy", __base__=OntologyPolicy, fake_item=(StrictBool, True))
    bases = BASES["ontology_policy"]

    async def run():
        async with isolated_db() as db:
            BASES["ontology_policy"] = [fake().model_dump(mode="json"), *bases]
            try:
                return await compare(db.owner, {"ontology_policy": fake.model_validate_json}, ("ontology_policy",))
            finally:
                BASES["ontology_policy"] = bases

    _, wrong = asyncio.run(run())
    assert any('"fake_item"' in text and ok and state == "23514" for _, text, ok, state in wrong)


def test_the_random_sentences_are_accepted_and_refused_often_enough():
    """무작위 글이 한쪽으로 쏠리면 견줌이 뜻이 없음."""
    accepted = sum(_accepts(CODE["answer_texts"], json.dumps(value)) for value in _random_texts(6000))
    assert 1500 < accepted < 4500

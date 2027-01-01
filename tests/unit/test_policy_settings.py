"""정책 키 등록부 · 키별 모델(정책 설정화 계획 0.1 · 1.1 · 1.2): 기본값 = 지금 동작, 바꾼 값 받기, ① 을 넓히는 값 거부."""
import pytest
from pydantic import ValidationError

from rag_shared.cleanse import LABELS, PII_BLOCK
from rag_shared.policy_settings import DEFAULTS, KEYS, parse_setting


def test_registry_lists_optional_keys_with_defaults():
    assert list(KEYS) == ["upload_review_permissions", "feedback_policy", "input_pii_policy",
                          "ontology_policy", "retention_policy", "request_limits", "qa_history", "document_review_cycle", "document_terms",
                          "law_sync", "upload_formats", "answer_record", "document_permissions", "document_view_permissions", "roles", "account_permissions", "feature_permissions", "answer_evidence", "answer_texts", "anomaly_rules", "search_tuning", "pack_gate", "pack_gate_mode", "model_ranking", "model_gate", "training_data", "offboarding_purge", "candidate_extraction", "dept_grants", "document_conflicts", "builder_limits", "original_reconcile", "auto_classify", "capture", "scan", "question_words", "index_profile"]
    assert set(DEFAULTS) == set(KEYS)
    for key, model in KEYS.items():
        assert isinstance(DEFAULTS[key], model)
        assert parse_setting(key, DEFAULTS[key].model_dump(mode="json")) == DEFAULTS[key]


# 메인기획 조각 규격(경계 계약 5.3 의 표)
SIZES = {"target_min_chars": 280, "target_max_chars": 880, "short_unit_chars": 220, "orphan_tail_chars": 150, "tail_merge_max_chars": 1050, "table_max_chars": 1100,
         "heading_extra_chars": 250, "tiny_chars": 40, "body_min_tokens": 250, "law_lead_max_chars": 120, "law_lead_min_chars": 12, "lead_repeat_max_chars": 40,
         "lead_repeat_prefix_chars": 15}


@pytest.mark.parametrize("changes, accepted", [
    ({"target_max_chars": 1050}, True), ({"target_max_chars": 1051}, False), ({"target_min_chars": 879}, True), ({"target_min_chars": 880}, False),
    ({"tail_merge_max_chars": 1100}, True), ({"tail_merge_max_chars": 1101}, False), ({"tiny_chars": 0}, False), ({"embed_max_tokens": 1024}, False),
])
def test_index_profile_keeps_the_sizes_in_order(changes, accepted):
    try:
        parse_setting("index_profile", {"chunking": SIZES | changes})
    except ValueError:
        assert not accepted
    else:
        assert accepted


def test_defaults_match_current_behavior():
    assert DEFAULTS["feature_permissions"].model_dump(mode="json", exclude_defaults=True) == {"rules": [
        {"who": {"roles": ["ADMIN"]}, "scope": "all",
         "actions": ["view_audit", "edit_dictionary", "review_feedback", "export_golden", "manage_packs", "edit_dept_questions", "edit_public_questions", "edit_settings", "view_uploads", "review_knowledge", "manage_departments"]},
        {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": ["review_feedback", "edit_dept_questions", "review_knowledge"]}]}
    feedback = DEFAULTS["feedback_policy"]
    assert feedback.transitions == {"open": ("in_review", "resolved", "dismissed"), "in_review": ("resolved", "dismissed")}
    assert feedback.final_states == ("resolved", "dismissed") and feedback.golden_export_levels == ("C", "D")
    pii = DEFAULTS["input_pii_policy"]
    assert set(pii.block_types) == PII_BLOCK and set(pii.mask_types) == {"phone_number", "salary"}
    assert DEFAULTS["pack_gate_mode"].enforce is False  # 26차 41줄
    onto = DEFAULTS["ontology_policy"]
    assert (onto.create_defaults.term_type, onto.create_defaults.security_level) == ("jargon", "C")
    assert onto.change_requests.enabled is True and onto.change_requests.roles == ("DEPT_MANAGER",)
    assert DEFAULTS["retention_policy"].model_dump() == {"chunk_keep_versions": 5, "chunk_keep_years": 3,
                                                         "audit_db_keep_quarters": 4, "job_result_keep_days": 90}
    assert DEFAULTS["document_review_cycle"].model_dump(mode="json") == CYCLE
    assert DEFAULTS["document_terms"].turn_on_after_grade_a is False
    assert DEFAULTS["offboarding_purge"].model_dump(mode="json") == {"enabled": True, "reasons": ["access_end_date_expired", "resigned"], "wait_days": 30,
                                                                     "min_digits": 8, "max_documents": 20}  # 25차 39줄, 16차 248줄, 수 셋은 원문 없음
    assert DEFAULTS["law_sync"].model_dump(mode="json") == {"enabled": True, "extra_law_ids": [], "excluded_law_ids": []}
    assert DEFAULTS["upload_formats"].model_dump(mode="json") == FORMATS
    assert DEFAULTS["answer_record"].model_dump(mode="json") == {"mode": "all", "pending_hours": 24, "keep_days": 90}
    assert DEFAULTS["answer_evidence"].model_dump(mode="json") == EVIDENCE  # 02 아키텍처 v2.0 28줄, QA 기준서 27줄
    assert DEFAULTS["search_tuning"].model_dump(mode="json") == TUNING
    assert DEFAULTS["pack_gate"].model_dump(mode="json") == {"recall_at_5": 0.85, "citation_precision": 0.90, "evaluation_days": 14}  # 26차 26 · 28줄
    assert DEFAULTS["document_conflicts"].model_dump(mode="json") == {"priority": "department", "on_upload": "notify", "chunk_similarity_min": 0.35,
                                                                      "line_similarity_min": 0.30}  # 우선순위는 서비스 기획서 v2.0 65줄, 두 하한은 잰 값
    assert (onto.recommend_documents_max, onto.recommend_overlap_min) == (20, 0.3)  # 하한은 시연 문서로 잰 값
    assert DEFAULTS["candidate_extraction"].model_dump(mode="json") == {"enabled": True, "open_limit": 500, "docs_per_night": 50, "retry_days": 90}  # 500 은 04 ERD v2.5 464줄, 나머지는 원문 없음
    assert DEFAULTS["dept_grants"].model_dump(mode="json") == {"max_days": 366}  # 끝날이 꼭 있는 것은 23차 120줄, 상한의 수는 원문 없음
    assert DEFAULTS["builder_limits"].model_dump(mode="json") == {
        "instructions_max_chars": 1000, "sources_max_items": 10, "sections_max_items": 50, "heading_max_chars": 200, "section_text_max_chars": 4000,
        "evidence_max_chars": 12000, "markdown_max_chars": 20000}  # builder.md 5.3
    assert DEFAULTS["original_reconcile"].model_dump(mode="json") == {"close_removed": True, "confirm_minutes": 30, "max_removed": 5}  # 내리기는 16차 172줄, 수는 원문 없음
    assert DEFAULTS["auto_classify"].model_dump(mode="json") == {  # 0.60 · HR · FIN · 바로 게시는 04 ERD v2.1 64 · 65줄, 나머지는 원문 없음
        "min_confidence": 0.6, "sensitive_depts": ["HR", "FIN"], "sensitive_share": 0.2, "publish_clear": True, "hold_dept": "COMMON",
        "hold_words": ["정리해고", "기밀", "대외비", "비공개"], "rule_title_words": ["규정", "규칙", "세칙", "내규", "지침"], "form_title_words": ["양식", "서식", "신청서"]}
    assert DEFAULTS["capture"].model_dump(mode="json") == {"enabled": True, "max_bytes": 5_242_880, "code_prefixes": ["ERR-"]}  # 앞글자는 05 시나리오 115줄, 크기는 원문 없음
    assert DEFAULTS["scan"].model_dump(mode="json") == {"enabled": True, "max_pages": 100, "timeout_seconds": 600}  # 원문 없음
    assert DEFAULTS["question_words"].model_dump(mode="json") == {"leave": [], "money": [], "case": [], "procedure": []}  # 회사가 더하기만 함
    assert DEFAULTS["index_profile"].model_dump(mode="json") == {"chunking": SIZES}
    # 규칙의 칸이 늘면 여기서 실패함: 뒤 단계의 칸은 그 단계의 키의 하위 모델에만 더함(옛 앱이 저장된 값을 못 읽음)
    every = {"doc_types": ["official_policy", "standard_template", "ojt_guide", "benchmark_reference"], "security_levels": ["A", "B", "C", "D"]}
    states = ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify"]
    assert DEFAULTS["document_permissions"].model_dump(mode="json") == {"rules": [
        {"who": {"roles": ["ADMIN"], "depts": ["*"], "users": ["*"]}, "scope": "all", **every,
         "actions": [*states, "set_discoverable", "rollback", "reactivate", "update_acl", "change_owner"]},
        {"who": {"roles": ["DEPT_MANAGER"], "depts": ["*"], "users": ["*"]}, "scope": "own_dept", **every, "actions": states}]}



TUNING = {
    "candidates": {"keyword": 30, "vector": 30, "results": 15},  # ERD v2.1 584 · 598 · 610줄
    "fusion": {"rrf_k": 60, "keyword": 1.0, "vector": 1.0, "graph": 1.0, "expansion": 0.4, "related_documents": 0.25},
    "expansion": {"mode": "flat", "concepts": 5, "tokens": 20}, "graph": {"seed_documents": 3, "hops": 5},  # 켬과 5 는 검색 비교 설계 26줄, 통합설계 37 · 135줄
    "display": {"snippet_chars": 200, "snippets_per_document": 2, "references": 5, "related_laws": 3, "hidden_notices": 3}, "min_ms": 500}
EVIDENCE = {"evidence_chunks": 5, "similarity_min": 0.21, "followup_min": 0.25, "coverage": {"chunks": 10, "min": 0.40, "procedure": None}, "checks": []}
OFFICIAL, DISTINCT = ({"piece": name, "min": 2} for name in ("official_documents", "distinct_documents"))


@pytest.mark.parametrize("change", [{"evidence_chunks": 1}, {"similarity_min": 1}, {"followup_min": 1e-9}, {"coverage": {"chunks": 20, "min": 1.0}},
                                    {"coverage": {"chunks": 1, "min": 0.4, "procedure": {"one": 0.25, "joined": 1}}},
                                    {"checks": [DISTINCT, OFFICIAL | {"min": 1}]}, {"checks": [DISTINCT, OFFICIAL], "evidence_chunks": 2}, {"checks": [OFFICIAL | {"min": 5}]}])
def test_answer_evidence_accepts_the_ends(change):
    parse_setting("answer_evidence", EVIDENCE | change)


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in EVIDENCE.items() if k != name} for name in EVIDENCE), EVIDENCE | {"typo": 1},
    *(EVIDENCE | {"evidence_chunks": v} for v in (0, 6, 5.0, "5", True, None)),
    *(EVIDENCE | {name: v} for name in ("similarity_min", "followup_min") for v in (0, -0.1, 1.01, "0.2", True, None)),  # 0 이면 그 조건을 끈 것과 같음
    *(EVIDENCE | {"coverage": EVIDENCE["coverage"] | c} for c in ({"chunks": 0}, {"chunks": 21}, {"min": 0}, {"min": 1.1}, {"procedure": {}}, {"procedure": {"one": 0.2}},
                                                                 {"procedure": {"one": 0, "joined": 0.5}}, {"typo": 1})),
    *(EVIDENCE | {"checks": c} for c in ([DISTINCT, DISTINCT], [OFFICIAL, OFFICIAL | {"min": 1}], [DISTINCT | {"min": 1}], [OFFICIAL | {"min": 0}], [OFFICIAL | {"min": 6}], [{"piece": "distinct_documents"}],
                                         [DISTINCT | {"min": 2.0}], [DISTINCT | {"piece": "coverage"}], [DISTINCT | {"typo": 1}], ["distinct_documents"], None, {})),
    EVIDENCE | {"checks": [DISTINCT | {"min": 3}], "evidence_chunks": 2},  # 넘기는 조각보다 많은 문서: 늘 답하지 않게 됨
    EVIDENCE | {"coverage": None}, EVIDENCE | {"coverage": {"chunks": 10}}])
def test_answer_evidence_refuses_values_that_turn_a_condition_off(raw):
    with pytest.raises(ValidationError):
        parse_setting("answer_evidence", raw)


FORMATS = {"allowed": ["md", "docx", "hwpx", "pdf"], "max_pages": 300, "timeout_seconds": 60}


@pytest.mark.parametrize("change", [{"allowed": ["md"]}, {"allowed": ["pdf", "md"]}, {"max_pages": 1, "timeout_seconds": 5},
                                    {"max_pages": 600, "timeout_seconds": 300}])
def test_upload_formats_accepts_the_ends_and_markdown_only(change):
    assert parse_setting("upload_formats", FORMATS | change).model_dump(mode="json") == FORMATS | change


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in FORMATS.items() if k != name} for name in FORMATS), FORMATS | {"typo": 1},
    FORMATS | {"allowed": ["docx", "hwpx", "pdf"]}, FORMATS | {"allowed": []}, FORMATS | {"allowed": ["md", "md"]},
    FORMATS | {"allowed": ["md", "hwp"]}, FORMATS | {"review": []}, FORMATS | {"review": ["pdf"]},
    *(FORMATS | {"max_pages": v} for v in (0, 601, "300", 300.0)), *(FORMATS | {"timeout_seconds": v} for v in (4, 301, True))])
def test_upload_formats_rejects_what_the_db_check_rejects(raw):
    with pytest.raises(ValidationError):
        parse_setting("upload_formats", raw)


RULE = {"doc_types": ["official_policy"], "chapters": ["ch01"], "months": 12}
OLD_CYCLE = {"default_months": 6, "rules": [RULE], "expiry_notice_days": 30}  # `doc_types` · `include_packs` 칸이 생기기 전에 저장한 값
CYCLE = {"doc_types": ["official_policy", "ojt_guide", "standard_template"], "include_packs": False, **OLD_CYCLE}


def test_a_review_cycle_saved_before_the_document_types_and_packs_reads_as_the_default():
    assert parse_setting("document_review_cycle", OLD_CYCLE) == parse_setting("document_review_cycle", CYCLE) == DEFAULTS["document_review_cycle"]


@pytest.mark.parametrize("change", [
    {"default_months": 1, "expiry_notice_days": 1, "rules": []}, {"default_months": 120, "expiry_notice_days": 365},
    {"include_packs": True}, {"rules": [RULE | {"chapters": []}, RULE | {"doc_types": ["ojt_guide", "benchmark_reference"], "months": 1}]}])
def test_review_cycle_accepts_the_ends_and_a_rule_for_a_whole_document_type(change):
    assert parse_setting("document_review_cycle", CYCLE | change).model_dump(mode="json") == CYCLE | change


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in CYCLE.items() if k != name} for name in OLD_CYCLE),  # 빠진 칸을 기본으로 채우지 않음
    *(CYCLE | {"doc_types": v} for v in ([], None, ["law"], "ojt_guide", ["ojt_guide", "ojt_guide"])),
    *(CYCLE | {"include_packs": v} for v in (None, 1, "true")),
    *(CYCLE | {"rules": [{k: v for k, v in RULE.items() if k != name}]} for name in RULE),
    CYCLE | {"typo": 1}, CYCLE | {"rules": [RULE | {"typo": 1}]}, CYCLE | {"rules": RULE}, CYCLE | {"rules": None},
    *(CYCLE | {"default_months": v} for v in (0, 121, 6.0, "6", True, None)),
    *(CYCLE | {"expiry_notice_days": v} for v in (0, 366)),
    *(CYCLE | {"rules": [RULE | {"months": v}]} for v in (0, 121)),
    *(CYCLE | {"rules": [RULE | {"doc_types": v}]} for v in ([], ["law"], ["ojt_guide", "ojt_guide"])),
    *(CYCLE | {"rules": [RULE | {"chapters": v}]} for v in ([""], [" ch01"], ["ch01\u3000"], ["ch01", "ch01"], [1])),
])
def test_review_cycle_rejects_what_the_db_check_rejects(raw):
    with pytest.raises(ValidationError):
        parse_setting("document_review_cycle", raw)


RETENTION = {"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}
RETENTION_RANGES = {"chunk_keep_versions": (1, 50), "chunk_keep_years": (1, 10), "audit_db_keep_quarters": (2, 20),
                    "job_result_keep_days": (7, 365)}


@pytest.mark.parametrize("field", RETENTION_RANGES)
def test_retention_accepts_both_ends_and_rejects_one_step_outside(field):
    lo, hi = RETENTION_RANGES[field]
    for value in (lo, hi):
        assert getattr(parse_setting("retention_policy", {**RETENTION, field: value}), field) == value
    for value in (lo - 1, hi + 1):
        with pytest.raises(ValidationError):
            parse_setting("retention_policy", {**RETENTION, field: value})


@pytest.mark.parametrize("raw", [
    '{"chunk_keep_versions": 5.0, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_versions": true, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_versions": "5", "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_versions": null, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_versions": 1e1, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90}',
    '{"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": 4, "job_result_keep_days": 90, "x": 1}',
    '[5, 3, 4, 90]',
    '{}',
])
def test_retention_rejects_what_the_db_function_rejects_and_missing_fields(raw):
    """DB 함수가 그날 정리를 멈추는 꼴(정수 아님 · 빠진 칸)은 저장도 읽기도 거부. 빠진 칸을 기본으로 채우지 않음."""
    with pytest.raises(ValidationError):
        parse_setting("retention_policy", raw)


def test_retention_stores_plain_integers_for_every_field():
    """저장되는 JSON(model_dump)은 네 칸 모두 JSON 정수: DB 함수의 `^[0-9]+$` 검사를 통과하는 꼴."""
    stored = parse_setting("retention_policy", {**RETENTION, "chunk_keep_versions": 7}).model_dump(mode="json")
    assert stored == {**RETENTION, "chunk_keep_versions": 7} and all(type(v) is int for v in stored.values())


@pytest.mark.parametrize("key, value", [
    ("feature_permissions", {"rules": []}),
    ("feature_permissions", {"rules": [{"who": {"roles": ["AUDITOR"]}, "scope": "all", "actions": ["view_audit"]}, {"who": {"roles": ["EMPLOYEE"]}, "scope": ["FIN", "PUR"], "actions": ["review_feedback"]}]}),
    ("feedback_policy", {"transitions": {"open": ["resolved"]}, "final_states": ["resolved"], "golden_export_levels": ["D"]}),
    ("input_pii_policy", {"block_types": [*sorted(PII_BLOCK), "phone_number"], "mask_types": ["salary"]}),
    ("ontology_policy", {"create_defaults": {"term_type": "policy", "security_level": "D"},
                         "change_requests": {"enabled": False, "roles": []}}),
    ("retention_policy", {"chunk_keep_versions": 10, "chunk_keep_years": 1, "audit_db_keep_quarters": 8, "job_result_keep_days": 30}),
])
def test_changed_values_are_accepted(key, value):
    assert parse_setting(key, value) != DEFAULTS[key]


@pytest.mark.parametrize("key, value", [
    ("account_permissions", {}),
    ("account_permissions", {"rules": [{"who": {"roles": ["COMPANY_ADMIN"]}, "roles": ["*"]}]}),
    ("account_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["COMPANY_ADMIN"]}]}),
    ("account_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": []}]}),
    ("account_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["*", "EMPLOYEE"]}]}),
    ("account_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "roles": ["EMPLOYEE", "EMPLOYEE"]}]}),
    # 부서가 없는 일은 `all` 만, 전사 관리자는 적지 않음
    ("feature_permissions", {"rules": [{"who": {"roles": ["AUDITOR"]}, "scope": "own_dept", "actions": ["view_audit"]}]}),
    ("feature_permissions", {"rules": [{"who": {"roles": ["COMPANY_ADMIN"]}, "scope": "all", "actions": ["view_audit"]}]}),
    ("feature_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "scope": "all", "actions": ["view_audit", "view_audit"]}]}),
    ("feature_permissions", {"rules": [{"who": {"roles": ["ADMIN"]}, "scope": ["*"], "actions": ["review_feedback"]}]}),
    ("feature_permissions", {"rules": [], "unknown": {}}),
    ("ontology_policy", {"change_requests": {"roles": ["COMPANY_ADMIN"]}}),
    # 1.1 C8 · C9
    ("feedback_policy", {"transitions": {"in_review": ["resolved"]}}),
    ("feedback_policy", {"transitions": {"open": ["resolved"], "resolved": ["open"]}}),
    ("feedback_policy", {"transitions": {"open": ["in_review"]}, "final_states": ["resolved"]}),
    ("feedback_policy", {"transitions": {"open": ["closed"]}}),
    ("feedback_policy", {"golden_export_levels": ["B", "C"]}),
    ("feedback_policy", {"golden_export_levels": []}),
    # 1.1 C5 · D2
    ("input_pii_policy", {"block_types": sorted(PII_BLOCK - {"card_number"}), "mask_types": ["card_number", "phone_number", "salary"]}),
    ("input_pii_policy", {"mask_types": ["phone_number"]}),
    ("input_pii_policy", {"mask_types": ["phone_number", "salary", "account_number"]}),
    ("input_pii_policy", {"mask_types": ["phone_number", "salary", "email"]}),
    # 1.1 C11
    ("ontology_policy", {"create_defaults": {"term_type": "slang"}}),
    ("ontology_policy", {"create_defaults": {"security_level": "B"}}),
    ("ontology_policy", {"change_requests": {"enabled": "yes"}}),
    *(("ontology_policy", {"recommend_overlap_min": n}) for n in (0, 1.01, "0.3", True, None)),
])
def test_values_that_widen_or_break_the_rules_are_rejected(key, value):
    with pytest.raises(ValidationError):
        parse_setting(key, value)


def test_parse_accepts_db_json_text_and_rejects_unknown_key():
    assert parse_setting("ontology_policy", '{"create_defaults": {"term_type": "form"}}').create_defaults.term_type == "form"
    with pytest.raises(KeyError):
        parse_setting("active_packs", {})
    assert set(LABELS) == set(DEFAULTS["input_pii_policy"].block_types) | set(DEFAULTS["input_pii_policy"].mask_types)


LAWS = {"enabled": False, "extra_law_ids": ["001872", "ADM-21828"], "excluded_law_ids": ["000001"]}


def test_law_sync_accepts_law_and_rule_numbers():
    assert parse_setting("law_sync", LAWS).model_dump(mode="json") == LAWS


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in LAWS.items() if k != name} for name in LAWS), LAWS | {"typo": 1}, LAWS | {"enabled": "true"},
    *(LAWS | {"extra_law_ids": v} for v in (["1872"], ["ADM-021828"], ["001872\n"], [1872], "001872", None, ["001873", "001873"], ["000001"]))])
def test_law_sync_rejects_what_the_db_check_rejects(raw):
    with pytest.raises(ValidationError):
        parse_setting("law_sync", raw)


ANOMALY = {
    "keep_days": 90,
    "ingestion_stuck": {"enabled": True, "seconds": {"markdown": 300, "converted": 360, "batch": 1800}},
    "restore_stuck": {"enabled": True, "seconds": 300},
    "grade_a_probe": {"enabled": True, "minutes": 5, "count": 5},
    "mass_document_view": {"enabled": True, "minutes": 10, "count": 30, "levels": ["A", "B"], "other_depts": True},
    "mass_answer_view": {"enabled": True, "minutes": 10, "count": 30, "levels": ["A", "B"]},
    "feedback_spike": {"enabled": True, "minutes": 1440, "count": 10}}


def test_anomaly_rules_default_and_ends():
    """v0.4 510 ~ 515줄, 보관은 25차 76줄."""
    assert DEFAULTS["anomaly_rules"].model_dump(mode="json") == ANOMALY
    for change in ({"keep_days": 7}, {"keep_days": 365}, {"restore_stuck": {"enabled": False, "seconds": 86400}}, {"restore_stuck": {"enabled": True, "seconds": 30}},
                   {"mass_answer_view": ANOMALY["mass_answer_view"] | {"levels": [], "enabled": False}}, {"mass_document_view": ANOMALY["mass_document_view"] | {"levels": []}},
                   {"mass_document_view": ANOMALY["mass_document_view"] | {"levels": [], "other_depts": False, "enabled": False}}):
        assert parse_setting("anomaly_rules", ANOMALY | change).model_dump(mode="json") == ANOMALY | change


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in ANOMALY.items() if k != name} for name in ANOMALY), ANOMALY | {"typo": 1}, ANOMALY | {"keep_days": 6}, ANOMALY | {"keep_days": 366},
    *(ANOMALY | {"restore_stuck": {"enabled": True, "seconds": v}} for v in (29, 86401, "300")), *(ANOMALY | {"grade_a_probe": {"enabled": True, "count": 5, "minutes": v}} for v in (0, 10081)),
    ANOMALY | {"feedback_spike": {"enabled": True, "minutes": 5, "count": 100001}}, ANOMALY | {"mass_answer_view": ANOMALY["mass_answer_view"] | {"levels": ["B", "B"]}},
    ANOMALY | {"mass_answer_view": ANOMALY["mass_document_view"]}, ANOMALY | {"mass_answer_view": ANOMALY["mass_answer_view"] | {"levels": []}},  # 켰는데 셀 것이 없음
    ANOMALY | {"mass_document_view": ANOMALY["mass_document_view"] | {"levels": [], "other_depts": False}}])
def test_anomaly_rules_rejects_what_the_db_check_rejects(raw):
    with pytest.raises(ValidationError):
        parse_setting("anomaly_rules", raw)


RECORD = {"mode": "feedback_only", "pending_hours": 24, "keep_days": 90}


@pytest.mark.parametrize("change", [{"mode": "off"}, {"pending_hours": 1, "keep_days": 7}, {"pending_hours": 168, "keep_days": 365}])
def test_answer_record_accepts_the_ends(change):
    assert parse_setting("answer_record", RECORD | change).model_dump(mode="json") == RECORD | change


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in RECORD.items() if k != name} for name in RECORD), RECORD | {"typo": 1}, RECORD | {"mode": "some"}, RECORD | {"mode": None},
    *(RECORD | {"pending_hours": v} for v in (0, 169, "24", 24.0, True)), *(RECORD | {"keep_days": v} for v in (6, 366, None))])
def test_answer_record_rejects_what_the_db_check_rejects(raw):
    with pytest.raises(ValidationError):
        parse_setting("answer_record", raw)

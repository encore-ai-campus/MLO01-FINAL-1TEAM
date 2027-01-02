"""`system_setting` 정책 키 등록부(정책 설정화 계획 0.1 · 0.2). APP · PIPE 가 같은 모델로 저장 때 · 읽을 때 검증한다.

모든 키는 선택 키: 행이 없으면 `DEFAULTS`(= 회사가 안 바꿨을 때의 지금 동작). 키 사이 검증 의존은 없다.
이름과 모양을 바꾼 키(`MOVED`)는 새 행이 생기기 전까지 옛 행을 바꿔 읽는다. 옛 이름은 읽기만 하고 조회 · 저장에는 나오지 않는다.
누가 무엇을 할 수 있는지 정하는 설정의 이름은 `_permissions` 로 끝낸다: 앞 판으로 되돌렸을 때 그 판이 모르는 권한 설정을 이름만 보고 알아채 시작을 멈춘다(`reject_unknown_permissions`).
"""
import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from pydantic import BaseModel

from rag_shared.auth_context import AuthContext, pin_settings_snapshot
from rag_shared.policy.document_view import Reader, reader
from rag_shared.policy.features import Features, features
from rag_shared.policy_settings.account_permissions import DEFAULT_ACCOUNT_PERMISSIONS, AccountPermissions
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.anomaly_rules import DEFAULT_ANOMALY_RULES, AnomalyRules
from rag_shared.policy_settings.answer_evidence import DEFAULT_ANSWER_EVIDENCE, AnswerEvidence
from rag_shared.policy_settings.answer_record import DEFAULT_ANSWER_RECORD, AnswerRecordPolicy
from rag_shared.policy_settings.answer_texts import DEFAULT_ANSWER_TEXTS, AnswerTexts
from rag_shared.policy_settings.auto_classify import DEFAULT_AUTO_CLASSIFY, AutoClassifyPolicy
from rag_shared.policy_settings.builder_limits import DEFAULT_BUILDER_LIMITS, BuilderLimits
from rag_shared.policy_settings.candidate_extraction import DEFAULT_CANDIDATE_EXTRACTION, CandidateExtractionPolicy
from rag_shared.policy_settings.capture import DEFAULT_CAPTURE, CapturePolicy
from rag_shared.policy_settings.dept_grants import DEFAULT_DEPT_GRANTS, DeptGrantsPolicy
from rag_shared.policy_settings.document_conflicts import DEFAULT_DOCUMENT_CONFLICTS, DocumentConflicts
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS, DocumentPermissions
from rag_shared.policy_settings.document_review_cycle import DEFAULT_REVIEW_CYCLE, DocumentReviewCycle
from rag_shared.policy_settings.document_terms import DEFAULT_DOCUMENT_TERMS, DocumentTermsPolicy
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
from rag_shared.policy_settings.document_workflow_policy import DocumentWorkflowPolicy
from rag_shared.policy_settings.feature_permissions import DEFAULT_FEATURE_PERMISSIONS, FeaturePermissions, from_admin_features
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.index_profile import DEFAULT_INDEX_PROFILE, IndexProfile
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.law_sync import DEFAULT_LAW_SYNC, LawSyncPolicy
from rag_shared.policy_settings.model_gate import DEFAULT_MODEL_GATE, ModelGate
from rag_shared.policy_settings.model_slot import NO_MODEL, ModelChoice
from rag_shared.policy_settings.offboarding_purge import DEFAULT_OFFBOARDING_PURGE, OffboardingPurge
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.policy_settings.original_reconcile import DEFAULT_ORIGINAL_RECONCILE, OriginalReconcilePolicy
from rag_shared.policy_settings.pack_gate import DEFAULT_PACK_GATE, DEFAULT_PACK_GATE_MODE, PackGate, PackGateMode
from rag_shared.policy_settings.qa_history import DEFAULT_QA_HISTORY, QaHistoryPolicy
from rag_shared.policy_settings.question_words import DEFAULT_QUESTION_WORDS, QuestionWords
from rag_shared.policy_settings.request_limits import DEFAULT_REQUEST_LIMITS, RequestLimitsPolicy
from rag_shared.policy_settings.retention_policy import DEFAULT_RETENTION_POLICY, RetentionPolicy
from rag_shared.policy_settings.roles import DEFAULT_ROLES, RolesPolicy
from rag_shared.policy_settings.scan import DEFAULT_SCAN, ScanPolicy
from rag_shared.policy_settings.search_tuning import DEFAULT_SEARCH_TUNING, SearchTuning
from rag_shared.policy_settings.training_data import DEFAULT_TRAINING_DATA, TrainingData
from rag_shared.policy_settings.upload_formats import DEFAULT_UPLOAD_FORMATS, UploadFormatsPolicy
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, UploadReviewPermissions, from_workflow_policy

log = logging.getLogger(__name__)
# 옛 환경 변수 → 옮겨 간 자리. 있으면 기동 거부: 회사가 좁힌 파일이 조용히 무시돼 기본값으로 넓어지지 않게(계획 0.3)
RETIRED_ENV = {
    "RAG_DOCUMENT_WORKFLOW_POLICY_FILE": "DB system_setting('upload_review_permissions')",
    "QA_HISTORY_PROMPT_TURNS": "DB system_setting('qa_history') 의 prompt_turns",
    "QA_HISTORY_INCLUDE_ASSISTANT": "DB system_setting('qa_history') 의 include_assistant",
    "QA_REWRITE_MODE": "DB system_setting('qa_history') 의 rewrite_mode",
    "VERIFY_INTERVAL_MONTHS": "DB system_setting('document_review_cycle') 의 default_months",
    "VERIFY_LONG_INTERVAL_MONTHS": "DB system_setting('document_review_cycle') 의 rules",
    "VERIFY_LONG_INTERVAL_CHAPTERS": "DB system_setting('document_review_cycle') 의 rules",
    "EXPIRY_NOTICE_DAYS": "DB system_setting('document_review_cycle') 의 expiry_notice_days",
    **{name.upper(): f"DB system_setting('request_limits') 의 {name}" for name in RequestLimitsPolicy.model_fields
       if name != "document_query_max_chars"},  # 환경 변수였던 적이 없는 한도
    **dict.fromkeys(("DOC_ID_MAX_CHARS", "DOC_VERSION_MAX_CHARS", "CHUNK_ID_MAX_CHARS", "DEPT_CODE_MAX_CHARS",
                     "SEARCH_DOC_TYPES_MAX_ITEMS", "SEARCH_CURSOR_MAX_CHARS"), "코드의 형식 상수(회사가 바꾸는 값이 아님)"),
    "INSUFFICIENT_COVERAGE_MIN": "DB system_setting('answer_evidence') 의 coverage.min",
    "INSUFFICIENT_COSINE_MIN": "DB system_setting('answer_evidence') 의 similarity_min",
    "INSUFFICIENT_COVERAGE_CHUNKS": "DB system_setting('answer_evidence') 의 coverage.chunks",
    "QA_EVIDENCE_CHUNKS": "DB system_setting('answer_evidence') 의 evidence_chunks",
    "R3_MODE": "DB system_setting('answer_evidence') 의 coverage.procedure(evidence_set 이면 coverage.chunks 를 evidence_chunks 와 같게 두고 이 칸을 적음)",
    "R3_EVIDENCE_UNION_MIN": "DB system_setting('answer_evidence') 의 coverage.procedure.joined",
    "R3_EVIDENCE_SINGLE_MIN": "DB system_setting('answer_evidence') 의 두 자리 followup_min 과 coverage.procedure.one",
    "GRAPH_PATH_ACL_ENABLED": "코드의 고정 규칙(흐름도는 못 보는 문서 너머로 이어 가지 않음, 회사가 끄는 값이 아님)",
    **{name: f"DB system_setting('search_tuning') 의 {part}" for name, part in {
        "KEYWORD_TOP_K": "candidates.keyword",
        "VECTOR_TOP_K": "candidates.vector",
        "RESULT_TOP_N": "candidates.results",
        "RRF_K": "fusion.rrf_k",
        "RRF_WEIGHT_KEYWORD": "fusion.keyword",
        "RRF_WEIGHT_VECTOR": "fusion.vector",
        "RRF_WEIGHT_GRAPH": "fusion.graph",
        "RRF_WEIGHT_EXPANSION": "fusion.expansion",
        "RRF_WEIGHT_RELATED_DOCS": "fusion.related_documents",
        "ONTOLOGY_EXPANSION_ENABLED": "expansion.mode(false 는 off)",
        "ONTOLOGY_EXPANSION_MODE": "expansion.mode",
        "ONTOLOGY_EXPANSION_MAX_TOKENS": "expansion.tokens",
        "ONTOLOGY_EXPANSION_LIMIT": "expansion.concepts",
        "GRAPH_SEED_DOCS": "graph.seed_documents",
        "GRAPH_MAX_HOPS": "graph.hops",
        "SNIPPET_CHARS": "display.snippet_chars",
        "SNIPPETS_PER_DOC": "display.snippets_per_document",
        "REFERENCE_TEMPLATES_MAX": "display.references",
        "DISCOVER_HINT_LIMIT": "display.hidden_notices",
        "SEARCH_MIN_MS": "min_ms",
    }.items()},
    "PACK_GATE_RECALL5_MIN": "DB system_setting('pack_gate') 의 recall_at_5",
    "PACK_GATE_CITATION_PRECISION_MIN": "DB system_setting('pack_gate') 의 citation_precision",
    "PACK_GATE_EVAL_MAX_AGE_DAYS": "DB system_setting('pack_gate') 의 evaluation_days",
    **dict.fromkeys(("PROXIMITY_BOOST_ENABLED", "RERANK_ENABLED"), "없앤 기능(켤 수 없던 자리라 옮길 값이 없음, 지우기만 하면 됨)"),
}

KEYS: dict[str, type[BaseModel]] = {
    "upload_review_permissions": UploadReviewPermissions,
    "feedback_policy": FeedbackPolicy,
    "input_pii_policy": InputPiiPolicy,
    "ontology_policy": OntologyPolicy,
    "retention_policy": RetentionPolicy,
    "request_limits": RequestLimitsPolicy,
    "qa_history": QaHistoryPolicy,
    "document_review_cycle": DocumentReviewCycle,
    "document_terms": DocumentTermsPolicy,
    "law_sync": LawSyncPolicy,
    "upload_formats": UploadFormatsPolicy,
    "answer_record": AnswerRecordPolicy,
    "document_permissions": DocumentPermissions,
    "document_view_permissions": DocumentViewPermissions,
    "roles": RolesPolicy,
    "account_permissions": AccountPermissions,
    "feature_permissions": FeaturePermissions,
    "answer_evidence": AnswerEvidence,
    "answer_texts": AnswerTexts,
    "anomaly_rules": AnomalyRules,
    "search_tuning": SearchTuning,
    "pack_gate": PackGate,
    "pack_gate_mode": PackGateMode,
    "model_ranking": ModelChoice,
    "model_gate": ModelGate,
    "training_data": TrainingData,
    "offboarding_purge": OffboardingPurge,
    "candidate_extraction": CandidateExtractionPolicy,
    "dept_grants": DeptGrantsPolicy,
    "document_conflicts": DocumentConflicts,
    "builder_limits": BuilderLimits,
    "original_reconcile": OriginalReconcilePolicy,
    "auto_classify": AutoClassifyPolicy,
    "capture": CapturePolicy,
    "scan": ScanPolicy,
    "question_words": QuestionWords,
    "index_profile": IndexProfile,
}
# PIPE 앱 스냅샷도 읽는 키(나머지는 APP 만). retention_policy · document_review_cycle · law_sync · offboarding_purge · candidate_extraction · original_reconcile · auto_classify · index_profile 은 PIPE 의 작업이 돌 때마다 DB 에서 바로 읽고(`read_policy`), document_conflicts · scan 은 워커가 작업마다, document_terms 는 DB 트리거가, answer_record 의 기간과 anomaly_rules 는 DB 함수가 읽음
PIPE_KEYS = ("upload_review_permissions", "input_pii_policy", "request_limits", "upload_formats", "document_view_permissions", "document_permissions", "roles", "feature_permissions", "builder_limits")
DEFAULTS: dict[str, BaseModel] = {
    "upload_review_permissions": DEFAULT_UPLOAD_REVIEW_PERMISSIONS,
    "feedback_policy": FeedbackPolicy(),
    "input_pii_policy": InputPiiPolicy(),
    "ontology_policy": OntologyPolicy(),
    "retention_policy": DEFAULT_RETENTION_POLICY,
    "request_limits": DEFAULT_REQUEST_LIMITS,
    "qa_history": DEFAULT_QA_HISTORY,
    "document_review_cycle": DEFAULT_REVIEW_CYCLE,
    "document_terms": DEFAULT_DOCUMENT_TERMS,
    "law_sync": DEFAULT_LAW_SYNC,
    "upload_formats": DEFAULT_UPLOAD_FORMATS,
    "answer_record": DEFAULT_ANSWER_RECORD,
    "document_permissions": DEFAULT_DOCUMENT_PERMISSIONS,
    "document_view_permissions": DEFAULT_DOCUMENT_VIEW_PERMISSIONS,
    "roles": DEFAULT_ROLES,
    "account_permissions": DEFAULT_ACCOUNT_PERMISSIONS,
    "feature_permissions": DEFAULT_FEATURE_PERMISSIONS,
    "answer_evidence": DEFAULT_ANSWER_EVIDENCE,
    "answer_texts": DEFAULT_ANSWER_TEXTS,
    "anomaly_rules": DEFAULT_ANOMALY_RULES,
    "search_tuning": DEFAULT_SEARCH_TUNING,
    "pack_gate": DEFAULT_PACK_GATE,
    "pack_gate_mode": DEFAULT_PACK_GATE_MODE,
    "model_ranking": NO_MODEL,
    "model_gate": DEFAULT_MODEL_GATE,
    "training_data": DEFAULT_TRAINING_DATA,
    "offboarding_purge": DEFAULT_OFFBOARDING_PURGE,
    "candidate_extraction": DEFAULT_CANDIDATE_EXTRACTION,
    "dept_grants": DEFAULT_DEPT_GRANTS,
    "document_conflicts": DEFAULT_DOCUMENT_CONFLICTS,
    "builder_limits": DEFAULT_BUILDER_LIMITS,
    "original_reconcile": DEFAULT_ORIGINAL_RECONCILE,
    "auto_classify": DEFAULT_AUTO_CLASSIFY,
    "capture": DEFAULT_CAPTURE,
    "scan": DEFAULT_SCAN,
    "question_words": DEFAULT_QUESTION_WORDS,
    "index_profile": DEFAULT_INDEX_PROFILE,
}


class Moved(NamedTuple):
    old_key: str
    model: type[BaseModel]
    convert: Callable[[Any], BaseModel]


MOVED = {  # 새 키 → 옛 모습
    "upload_review_permissions": Moved("document_workflow_policy", DocumentWorkflowPolicy, from_workflow_policy),
    "feature_permissions": Moved("admin_features", AdminFeatures, from_admin_features),
}
MOVED_TO = {moved.old_key: key for key, moved in MOVED.items()}
STORED_SQL = "SELECT setting_key, setting_value::text AS val, version FROM system_setting WHERE setting_key = ANY($1::text[])"


def stored_keys(keys: Iterable[str]) -> list[str]:
    """이 키들을 읽을 때 찾을 행의 이름: 옮긴 키는 옛 이름도."""
    return [name for key in keys for name in ((key, MOVED[key].old_key) if key in MOVED else (key,))]


def stored_row(key: str, rows: Mapping[str, Any]) -> str | None:
    """이 키의 값이 든 행의 이름: 새 행이 있으면 새 행(옛 행은 검사도 하지 않음), 없으면 옛 행, 둘 다 없으면 None(기본값)."""
    if key in rows:
        return key
    return MOVED[key].old_key if key in MOVED and MOVED[key].old_key in rows else None


def parse_stored(key: str, name: str, raw: str) -> BaseModel:
    """`stored_row` 가 고른 행의 값. 틀린 값은 `ValueError`(pydantic)."""
    if name == key:
        return parse_setting(key, raw)
    return MOVED[key].convert(MOVED[key].model.model_validate_json(raw))


def parse_setting(key: str, raw_json) -> BaseModel:
    """키 하나의 값을 그 모델로 검증. `raw_json` 은 DB 의 JSON 글 또는 요청 본문의 값(같은 JSON 규칙으로 검증).
    모르는 키는 `KeyError`, 틀린 값은 `pydantic.ValidationError`(입력값은 오류 글에 넣지 않음)."""
    text = raw_json if isinstance(raw_json, (str, bytes)) else json.dumps(raw_json, ensure_ascii=False)
    return KEYS[key].model_validate_json(text)


def request_policy(request, key: str) -> BaseModel:
    """요청에 고정한 설정 스냅샷의 정책 키 값(APP · PIPE 공용, `upload_review_policy` 꼴 — 한 요청 안에서는 한 판).
    스냅샷 없는 앱은 lifespan 을 건너뛴 시험뿐이라 기본값(APP · PIPE 는 스냅샷을 못 읽으면 뜨지 않음)."""
    snap = pin_settings_snapshot(request)
    return getattr(snap, key) if snap is not None else DEFAULTS[key]


def view_policy(request) -> DocumentViewPermissions:
    """요청에 고정한 스냅샷의 문서 보기 규칙."""
    return request_policy(request, "document_view_permissions")


def role_policy(request) -> RolesPolicy:
    """요청에 고정한 스냅샷의 역할."""
    return request_policy(request, "roles")


def request_reader(request, ctx: AuthContext) -> Reader:
    """이 요청의 요청자와 그 사람이 볼 수 있는 범위(APP · PIPE 공용)."""
    return reader(ctx, view_policy(request), role_policy(request))


def request_features(request, ctx: AuthContext) -> Features:
    """요청에 고정한 `feature_permissions` 에서 이 사람이 하는 관리 화면의 일(APP · PIPE 공용). 경로의 문과 화면의 목록(`ui/context`)이 같이 씀."""
    return features(request_reader(request, ctx), request_policy(request, "feature_permissions").rules)


async def read_policy(conn, key: str) -> BaseModel:
    """스냅샷 없이 도는 작업이 DB 에서 바로 읽음. 행이 없으면 기본값, 틀린 값은 `ValueError`(pydantic).
    옮긴 키의 두 행은 한 문장으로 읽음: 사이에 첫 저장이 끼어도 섞이지 않게."""
    rows = {r["setting_key"]: r["val"] for r in await conn.fetch(STORED_SQL, stored_keys([key]))}
    name = stored_row(key, rows)
    return DEFAULTS[key] if name is None else parse_stored(key, name, rows[name])


async def read_features(conn, ctx: AuthContext) -> Features:
    """`request_features` 와 같은 판정을 요청에 고정한 값이 아니라 DB 의 지금 값으로."""
    who = reader(ctx, await read_policy(conn, "document_view_permissions"), await read_policy(conn, "roles"))
    return features(who, (await read_policy(conn, "feature_permissions")).rules)


def read_policies(rows: Mapping[str, tuple[str, int]], keys: Iterable[str], current=None) -> dict[str, BaseModel]:
    """스냅샷의 정책 키들을 키마다 따로 검증(계획 0.2). `rows` 는 키 → (JSON 글, 판), 없는 키는 기본값.
    `current` 가 없으면(기동) 틀린 키 이름을 대고 멈추고, 있으면(실행 중 갱신) 그 키만 이전 값을 두고 기술 진단 한 줄."""
    return {key: _read_one(key, rows, current) for key in keys}


def _read_one(key: str, rows: Mapping[str, tuple[str, int]], current) -> BaseModel:
    name = stored_row(key, rows)
    if name is None:
        return DEFAULTS[key]
    raw, version = rows[name]
    try:
        return parse_stored(key, name, raw)
    except ValueError as e:
        if current is None:
            raise RuntimeError(f"system_setting('{name}') 값이 이 판의 검증을 통과하지 못했습니다(판 {version})") from e
    log.warning("정책 설정 키 갱신 실패, 그 키만 이전 값 유지: %s(판 %d)", name, version,
                extra={"event": "settings.refresh_failed", "key": name, "version": version})
    return getattr(current, key)


def used_versions(rows: Mapping[str, tuple[str, int]], keys: Iterable[str], policies: Mapping[str, BaseModel],
                  current=None) -> dict[str, int]:
    """키마다 지금 쓰는 판(APP · PIPE 공용). 행이 없으면(옛 행을 바꿔 읽어도) 0, 실행 중 검증 실패로 이전 값을 두면(`read_policies`) 이전 판.
    저장 응답 · PIPE 동기화가 이 판으로 반영 여부를 견줌."""
    return {key: _used_version(key, rows, policies, current) for key in keys}


def _used_version(key: str, rows, policies, current) -> int:
    if key not in rows:
        return 0
    if current is not None and policies[key] is getattr(current, key):  # 검증 실패 → read_policies 가 이전 값을 둠
        return current.policy_versions[key]
    return rows[key][1]


async def reject_unknown_permissions(conn) -> None:
    """이 판이 모르는 권한 설정이 DB 에 있으면 기동을 멈춤(APP · 접수 앱 · 워커): 그대로 뜨면 회사가 더 새 판에서 좁혀 둔 권한이 기본값대로 다시 열림. 값은 보지 않음."""
    rows = await conn.fetch(r"SELECT setting_key FROM system_setting WHERE setting_key LIKE '%\_permissions' AND setting_key <> ALL($1::text[]) ORDER BY setting_key", stored_keys(KEYS))
    if not rows:
        return
    found = ", ".join(row["setting_key"] for row in rows)
    log.error("설정 %s 이(가) DB 에 있지만 이 판은 그 권한을 읽지 못해 시작하지 않음: 그 설정을 읽는 더 새 판을 올릴 것", found,
              extra={"event": "settings.unknown_permissions", "key": found})
    raise RuntimeError(f"system_setting({found}) 을 읽지 못하는 판입니다. 더 새 판을 올려 주세요")


def reject_retired_env() -> None:
    """옛 환경 변수가 있으면 옮겨 간 자리를 알리고 기동을 멈춤(APP · PIPE 앱 · 워커 공용)."""
    for name, moved_to in RETIRED_ENV.items():
        if name in os.environ:
            raise RuntimeError(f"{name} 는 더 이상 쓰지 않습니다: {moved_to} 로 옮김. 환경 변수를 지우고 그 설정으로 옮겨 주세요")

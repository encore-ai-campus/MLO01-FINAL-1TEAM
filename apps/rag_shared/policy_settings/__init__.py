"""`system_setting` 정책 키 등록부(정책 설정화 계획 0.1 · 0.2). APP · PIPE 가 같은 모델로 저장 때 · 읽을 때 검증한다.

모든 키는 선택 키: 행이 없으면 `DEFAULTS`(= 회사가 안 바꿨을 때의 지금 동작). 키 사이 검증 의존은 없다.
"""
import json
import logging
import os
from collections.abc import Iterable, Mapping

from pydantic import BaseModel

from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.answer_record import DEFAULT_ANSWER_RECORD, AnswerRecordPolicy
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS, DocumentPermissions
from rag_shared.policy_settings.document_review_cycle import DEFAULT_REVIEW_CYCLE, DocumentReviewCycle
from rag_shared.policy_settings.document_terms import DEFAULT_DOCUMENT_TERMS, DocumentTermsPolicy
from rag_shared.policy_settings.document_workflow_policy import DEFAULT_WORKFLOW_POLICY, DocumentWorkflowPolicy
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.law_sync import DEFAULT_LAW_SYNC, LawSyncPolicy
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.policy_settings.qa_history import DEFAULT_QA_HISTORY, QaHistoryPolicy
from rag_shared.policy_settings.request_limits import DEFAULT_REQUEST_LIMITS, RequestLimitsPolicy
from rag_shared.policy_settings.retention_policy import DEFAULT_RETENTION_POLICY, RetentionPolicy
from rag_shared.policy_settings.upload_formats import DEFAULT_UPLOAD_FORMATS, UploadFormatsPolicy

log = logging.getLogger(__name__)
# 옛 환경 변수 → 옮겨 간 자리. 있으면 기동 거부: 회사가 좁힌 파일이 조용히 무시돼 기본값으로 넓어지지 않게(계획 0.3)
RETIRED_ENV = {
    "RAG_DOCUMENT_WORKFLOW_POLICY_FILE": "DB system_setting('document_workflow_policy')",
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
}

KEYS: dict[str, type[BaseModel]] = {
    "document_workflow_policy": DocumentWorkflowPolicy,
    "admin_features": AdminFeatures,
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
}
# PIPE 앱 스냅샷도 읽는 키(나머지는 APP 만). retention_policy · document_review_cycle · law_sync 는 PIPE 의 작업이 돌 때마다 DB 에서 바로 읽고(`read_policy`), document_terms 는 DB 트리거가, answer_record 의 기간은 DB 함수가 읽음
PIPE_KEYS = ("document_workflow_policy", "input_pii_policy", "request_limits", "upload_formats")
DEFAULTS: dict[str, BaseModel] = {
    "document_workflow_policy": DEFAULT_WORKFLOW_POLICY,
    "admin_features": AdminFeatures(),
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
}


POLICY_SQL = "SELECT setting_value::text FROM system_setting WHERE setting_key = $1"


def parse_setting(key: str, raw_json) -> BaseModel:
    """키 하나의 값을 그 모델로 검증. `raw_json` 은 DB 의 JSON 글 또는 요청 본문의 값(같은 JSON 규칙으로 검증).
    모르는 키는 `KeyError`, 틀린 값은 `pydantic.ValidationError`(입력값은 오류 글에 넣지 않음)."""
    text = raw_json if isinstance(raw_json, (str, bytes)) else json.dumps(raw_json, ensure_ascii=False)
    return KEYS[key].model_validate_json(text)


def request_policy(request, key: str) -> BaseModel:
    """요청에 고정한 설정 스냅샷의 정책 키 값(APP · PIPE 공용, `request_workflow_policy` 꼴 — 한 요청 안에서는 한 판).
    스냅샷 없는 앱은 lifespan 을 건너뛴 시험뿐이라 기본값(APP · PIPE 는 스냅샷을 못 읽으면 뜨지 않음)."""
    snap = pin_settings_snapshot(request)
    return getattr(snap, key) if snap is not None else DEFAULTS[key]


async def read_policy(conn, key: str) -> BaseModel:
    """스냅샷 없이 도는 작업이 DB 에서 바로 읽음. 행이 없으면 기본값, 틀린 값은 `ValueError`(pydantic)."""
    raw = await conn.fetchval(POLICY_SQL, key)
    return DEFAULTS[key] if raw is None else parse_setting(key, raw)


def read_policies(rows: Mapping[str, tuple[str, int]], keys: Iterable[str], current=None) -> dict[str, BaseModel]:
    """스냅샷의 정책 키들을 키마다 따로 검증(계획 0.2). `rows` 는 키 → (JSON 글, 판), 없는 키는 기본값.
    `current` 가 없으면(기동) 틀린 키 이름을 대고 멈추고, 있으면(실행 중 갱신) 그 키만 이전 값을 두고 기술 진단 한 줄."""
    return {key: _read_one(key, rows[key], current) if key in rows else DEFAULTS[key] for key in keys}


def _read_one(key: str, row: tuple[str, int], current) -> BaseModel:
    raw, version = row
    try:
        return parse_setting(key, raw)
    except ValueError as e:
        if current is None:
            raise RuntimeError(f"system_setting('{key}') 값이 이 판의 검증을 통과하지 못했습니다(판 {version})") from e
    log.warning("정책 설정 키 갱신 실패, 그 키만 이전 값 유지: %s(판 %d)", key, version,
                extra={"event": "settings.refresh_failed", "key": key, "version": version})
    return getattr(current, key)


def used_versions(rows: Mapping[str, tuple[str, int]], keys: Iterable[str], policies: Mapping[str, BaseModel],
                  current=None) -> dict[str, int]:
    """키마다 지금 쓰는 판(APP · PIPE 공용). 행이 없으면 0, 실행 중 검증 실패로 이전 값을 두면(`read_policies`) 이전 판.
    저장 응답 · PIPE 동기화가 이 판으로 반영 여부를 견줌."""
    return {key: _used_version(key, rows, policies, current) for key in keys}


def _used_version(key: str, rows, policies, current) -> int:
    if key not in rows:
        return 0
    if current is not None and policies[key] is getattr(current, key):  # 검증 실패 → read_policies 가 이전 값을 둠
        return current.policy_versions[key]
    return rows[key][1]


def reject_retired_env() -> None:
    """옛 환경 변수가 있으면 옮겨 간 자리를 알리고 기동을 멈춤(APP · PIPE 앱 · 워커 공용)."""
    for name, moved_to in RETIRED_ENV.items():
        if name in os.environ:
            raise RuntimeError(f"{name} 는 더 이상 쓰지 않습니다: {moved_to} 로 옮김. 환경 변수를 지우고 그 설정으로 옮겨 주세요")

"""`system_setting` 정책 키 등록부(정책 설정화 계획 0.1 · 0.2). APP · PIPE 가 같은 모델로 저장 때 · 읽을 때 검증한다.

모든 키는 선택 키: 행이 없으면 `DEFAULTS`(= 회사가 안 바꿨을 때의 지금 동작). 키 사이 검증 의존은 없다.
"""
import json
import os

from pydantic import BaseModel

from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY, DocumentWorkflowPolicy

# 옛 환경 변수 → 옮겨 간 자리. 있으면 기동 거부: 회사가 좁힌 파일이 조용히 무시돼 기본값으로 넓어지지 않게(계획 0.3)
RETIRED_ENV = {"RAG_DOCUMENT_WORKFLOW_POLICY_FILE": "DB system_setting('document_workflow_policy')"}

KEYS: dict[str, type[BaseModel]] = {
    "document_workflow_policy": DocumentWorkflowPolicy,
    "admin_features": AdminFeatures,
    "feedback_policy": FeedbackPolicy,
    "input_pii_policy": InputPiiPolicy,
    "ontology_policy": OntologyPolicy,
}
DEFAULTS: dict[str, BaseModel] = {
    "document_workflow_policy": DEFAULT_WORKFLOW_POLICY,
    "admin_features": AdminFeatures(),
    "feedback_policy": FeedbackPolicy(),
    "input_pii_policy": InputPiiPolicy(),
    "ontology_policy": OntologyPolicy(),
}


def parse_setting(key: str, raw_json) -> BaseModel:
    """키 하나의 값을 그 모델로 검증. `raw_json` 은 DB 의 JSON 글 또는 요청 본문의 값(같은 JSON 규칙으로 검증).
    모르는 키는 `KeyError`, 틀린 값은 `pydantic.ValidationError`(입력값은 오류 글에 넣지 않음)."""
    text = raw_json if isinstance(raw_json, (str, bytes)) else json.dumps(raw_json, ensure_ascii=False)
    return KEYS[key].model_validate_json(text)


def reject_retired_env() -> None:
    """옛 환경 변수가 있으면 옮겨 간 자리를 알리고 기동을 멈춤(APP · PIPE 앱 · 워커 공용)."""
    for name, moved_to in RETIRED_ENV.items():
        if name in os.environ:
            raise RuntimeError(f"{name} 는 더 이상 쓰지 않습니다: {moved_to} 로 옮김. 환경 변수를 지우고 그 설정으로 옮겨 주세요")

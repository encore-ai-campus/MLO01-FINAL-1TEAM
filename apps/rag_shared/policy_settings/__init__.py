"""`system_setting` 정책 키 등록부(정책 설정화 계획 0.1 · 0.2). APP · PIPE 가 같은 모델로 저장 때 · 읽을 때 검증한다.

모든 키는 선택 키: 행이 없으면 `DEFAULTS`(= 회사가 안 바꿨을 때의 지금 동작). 키 사이 검증 의존은 없다.
"""
import json

from pydantic import BaseModel

from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.workflow_policy import DEFAULT_POLICY_PATH, DocumentWorkflowPolicy, read_workflow_policy

KEYS: dict[str, type[BaseModel]] = {
    "document_workflow_policy": DocumentWorkflowPolicy,
    "admin_features": AdminFeatures,
    "feedback_policy": FeedbackPolicy,
    "input_pii_policy": InputPiiPolicy,
    "ontology_policy": OntologyPolicy,
}
DEFAULTS: dict[str, BaseModel] = {
    "document_workflow_policy": read_workflow_policy(DEFAULT_POLICY_PATH),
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

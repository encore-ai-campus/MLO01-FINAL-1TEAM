"""APP 불변 설정 스냅샷(`system_setting` 3키 + 정책 5키 + `department` 4열) 및 요청 고정(settings.md §1)."""
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from fastapi import Request

from rag_api.settings import departments
from rag_api.settings.departments import QADepartments, sanitize_questions
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.packs import parse_active_packs_setting
from rag_shared.policy_settings import DEFAULTS, KEYS, read_policies
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.workflow_policy import DocumentWorkflowPolicy

APP_POLICY_KEYS = tuple(KEYS)  # APP 은 등록부 다섯 키 모두

APP_FINGERPRINT_SQL = """
SELECT md5(
    coalesce((SELECT string_agg(jsonb_build_array(setting_key, version, setting_value)::text, ';' ORDER BY setting_key)
              FROM system_setting
              WHERE setting_key IN ('active_packs', 'public_ojt_questions', 'pack_gate_mode', 'document_workflow_policy',
                                    'admin_features', 'feedback_policy', 'input_pii_policy', 'ontology_policy')), '')
    || '|' ||
    coalesce((SELECT string_agg(jsonb_build_array(dept_code, default_name, pack_labels_json, ojt_questions_json, is_active)::text,
                                ';' ORDER BY dept_code)
              FROM department), '')
)
"""

APP_SETTINGS_SQL = """
SELECT setting_key, setting_value::text AS val, version
FROM system_setting
WHERE setting_key IN ('active_packs', 'public_ojt_questions', 'pack_gate_mode', 'document_workflow_policy',
                      'admin_features', 'feedback_policy', 'input_pii_policy', 'ontology_policy')
"""


@dataclass(frozen=True)
class AppSettingsSnapshot:
    active_pack: str
    active_packs_version: int
    public_ojt_questions: tuple[str, ...]
    public_ojt_version: int
    pack_gate_enforce: bool
    pack_gate_version: int
    departments: Mapping[str, str]
    qa_departments: QADepartments
    fingerprint: str
    # 정책 키(선택, 계획 0.1). 기본값 = 키가 없을 때의 값이라 손으로 만든 스냅샷도 지금 동작 그대로
    document_workflow_policy: DocumentWorkflowPolicy = DEFAULTS["document_workflow_policy"]
    admin_features: AdminFeatures = DEFAULTS["admin_features"]
    feedback_policy: FeedbackPolicy = DEFAULTS["feedback_policy"]
    input_pii_policy: InputPiiPolicy = DEFAULTS["input_pii_policy"]
    ontology_policy: OntologyPolicy = DEFAULTS["ontology_policy"]


def parse_gate_enforce(raw: object) -> bool:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    if isinstance(raw, Mapping) and isinstance(raw.get("enforce"), bool):
        return raw["enforce"]
    return False


async def load_app_snapshot(conn, *, current: AppSettingsSnapshot | None = None) -> AppSettingsSnapshot:
    """DB `system_setting` · `department` 에서 APP 불변 스냅샷을 읽습니다. 변경이 없으면 `current` 를 돌려줍니다.

    `system_setting('active_packs')` 키가 없거나 잘못됐으면 예외를 올려 기동·갱신을 실패시킵니다(조용한 폴백 금지).
    정책 키는 키마다 검증: 기동(`current` 없음) 때 틀리면 멈추고, 갱신 때 틀리면 그 키만 `current` 값 유지(`read_policies`).
    """
    if current is not None and await conn.fetchval(APP_FINGERPRINT_SQL) == current.fingerprint:
        return current
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        fp = await conn.fetchval(APP_FINGERPRINT_SQL) or ""
        rows = await conn.fetch(APP_SETTINGS_SQL)
        by_key = {r["setting_key"]: (r["val"], int(r["version"])) for r in rows}
        if "active_packs" not in by_key:
            raise RuntimeError("system_setting('active_packs') 키가 없습니다")
        pack = parse_active_packs_setting(by_key["active_packs"][0])
        pack_ver = by_key["active_packs"][1]
        pub_raw, pub_ver = by_key.get("public_ojt_questions", ("[]", 0))
        gate_raw, gate_ver = by_key.get("pack_gate_mode", ('{"enforce": false}', 0))
        policies = read_policies(by_key, APP_POLICY_KEYS, current)
        dept_names, qa_depts = await departments.load(conn, pack)
    return AppSettingsSnapshot(
        active_pack=pack,
        active_packs_version=pack_ver,
        public_ojt_questions=sanitize_questions(pub_raw),
        public_ojt_version=pub_ver,
        pack_gate_enforce=parse_gate_enforce(gate_raw),
        pack_gate_version=gate_ver,
        departments=MappingProxyType(dept_names),
        qa_departments=qa_depts,
        fingerprint=fp,
        **policies,
    )


def apply_app_snapshot(
    app,
    snapshot: AppSettingsSnapshot,
    *,
    on_pack_change: Callable[[str], None] | None = None,
) -> bool:
    """`app.state.settings_snapshot` 단일 참조를 원자 교체합니다. 바뀌었으면 True."""
    prev = getattr(app.state, "settings_snapshot", None)
    if prev is snapshot:
        return False
    app.state.settings_snapshot = snapshot
    if prev is not None and prev.active_pack != snapshot.active_pack and on_pack_change is not None:
        on_pack_change(snapshot.active_pack)
    return True


def request_departments(request: Request) -> Mapping[str, str] | None:
    snap = pin_settings_snapshot(request)
    return snap.departments if snap is not None else getattr(request.app.state, "departments", None)


def request_qa_departments(request: Request) -> QADepartments | None:
    snap = pin_settings_snapshot(request)
    return snap.qa_departments if snap is not None else getattr(request.app.state, "qa_departments", None)

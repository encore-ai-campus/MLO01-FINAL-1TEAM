"""PIPE 불변 설정 스냅샷(`system_setting` 의 `active_packs` · 정책 2키 + `department(dept_code, is_active)`).

`rag_pipeline` 계정은 `public.department` 에 `dept_code` · `is_active` 열 `SELECT` 권한만 보유하므로
APP 의 `departments.load()` 와 분리된 전용 조회를 씁니다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from fastapi import Request

from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.packs import parse_active_packs_setting
from rag_shared.policy_settings import DEFAULTS, PIPE_KEYS, read_policies
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.workflow_policy import DocumentWorkflowPolicy

PIPE_FINGERPRINT_SQL = """
SELECT md5(
    coalesce((SELECT string_agg(jsonb_build_array(setting_key, version, setting_value)::text, ';' ORDER BY setting_key)
              FROM system_setting
              WHERE setting_key IN ('active_packs', 'document_workflow_policy', 'input_pii_policy')), '')
    || '|' ||
    coalesce((SELECT string_agg(jsonb_build_array(dept_code, is_active)::text, ';' ORDER BY dept_code)
              FROM department), '')
)
"""

PIPE_SETTINGS_SQL = """
SELECT setting_key, setting_value::text AS val, version
FROM system_setting
WHERE setting_key IN ('active_packs', 'document_workflow_policy', 'input_pii_policy')
"""

PIPE_DEPARTMENTS_SQL = "SELECT dept_code, is_active FROM department"


@dataclass(frozen=True)
class PipeSettingsSnapshot:
    active_pack: str
    active_packs_version: int
    departments: Mapping[str, bool]
    fingerprint: str
    # 정책 키마다 지금 쓰는 판(행 없음 0, 실행 중 검증 실패로 이전 값을 두면 이전 판). APP 이 반영 여부를 견줌
    policy_versions: Mapping[str, int]
    # PIPE 가 읽는 정책 키(선택, 계획 0.1). 기본값 = 키가 없을 때의 값
    document_workflow_policy: DocumentWorkflowPolicy = DEFAULTS["document_workflow_policy"]
    input_pii_policy: InputPiiPolicy = DEFAULTS["input_pii_policy"]


async def load_pipe_snapshot(conn, *, current: PipeSettingsSnapshot | None = None) -> PipeSettingsSnapshot:
    """`rag_pipeline` 최소 권한으로 활성 팩 · 부서 활성 맵 스냅샷을 읽습니다."""
    if current is not None and await conn.fetchval(PIPE_FINGERPRINT_SQL) == current.fingerprint:
        return current
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        fp = await conn.fetchval(PIPE_FINGERPRINT_SQL) or ""
        rows = await conn.fetch(PIPE_SETTINGS_SQL)
        by_key = {r["setting_key"]: (r["val"], int(r["version"])) for r in rows}
        if "active_packs" not in by_key:
            raise RuntimeError("system_setting('active_packs') 키가 없습니다")
        pack = parse_active_packs_setting(by_key["active_packs"][0])
        version = by_key["active_packs"][1]
        policies = read_policies(by_key, PIPE_KEYS, current)
        dept_rows = await conn.fetch(PIPE_DEPARTMENTS_SQL)
    return PipeSettingsSnapshot(
        active_pack=pack,
        active_packs_version=version,
        departments=MappingProxyType({r["dept_code"]: bool(r["is_active"]) for r in dept_rows}),
        fingerprint=fp,
        policy_versions=MappingProxyType({key: _used_version(key, by_key, policies, current) for key in PIPE_KEYS}),
        **policies,
    )


def _used_version(key: str, by_key, policies, current: PipeSettingsSnapshot | None) -> int:
    if key not in by_key:
        return 0
    if current is not None and policies[key] is getattr(current, key):  # 검증 실패 → read_policies 가 이전 값을 둠
        return current.policy_versions[key]
    return by_key[key][1]


def request_pipe_departments(request: Request) -> Mapping[str, bool] | None:
    snap = pin_settings_snapshot(request)
    return snap.departments if snap is not None else getattr(request.app.state, "departments", None)

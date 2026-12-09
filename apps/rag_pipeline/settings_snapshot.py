"""PIPE 불변 설정 스냅샷(`system_setting('active_packs')` + `department(dept_code, is_active)`).

`rag_pipeline` 계정은 `public.department` 에 `dept_code` · `is_active` 열 `SELECT` 권한만 보유하므로
APP 의 `departments.load()` 와 분리된 전용 조회를 씁니다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from fastapi import Request

from rag_shared.packs import parse_active_packs_setting

PIPE_FINGERPRINT_SQL = """
SELECT md5(
    coalesce((SELECT jsonb_build_array(setting_key, version, setting_value)::text
              FROM system_setting WHERE setting_key = 'active_packs'), '')
    || '|' ||
    coalesce((SELECT string_agg(jsonb_build_array(dept_code, is_active)::text, ';' ORDER BY dept_code)
              FROM department), '')
)
"""

PIPE_ACTIVE_PACKS_SQL = """
SELECT setting_value::text AS val, version
FROM system_setting
WHERE setting_key = 'active_packs'
"""

PIPE_DEPARTMENTS_SQL = "SELECT dept_code, is_active FROM department"


@dataclass(frozen=True)
class PipeSettingsSnapshot:
    active_pack: str
    active_packs_version: int
    departments: Mapping[str, bool]
    fingerprint: str


async def load_pipe_snapshot(conn, *, current: PipeSettingsSnapshot | None = None) -> PipeSettingsSnapshot:
    """`rag_pipeline` 최소 권한으로 활성 팩 · 부서 활성 맵 스냅샷을 읽습니다."""
    if current is not None and await conn.fetchval(PIPE_FINGERPRINT_SQL) == current.fingerprint:
        return current
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        fp = await conn.fetchval(PIPE_FINGERPRINT_SQL) or ""
        row = await conn.fetchrow(PIPE_ACTIVE_PACKS_SQL)
        if row is None:
            raise RuntimeError("system_setting('active_packs') 키가 없습니다")
        pack = parse_active_packs_setting(row["val"])
        version = int(row["version"])
        dept_rows = await conn.fetch(PIPE_DEPARTMENTS_SQL)
    return PipeSettingsSnapshot(
        active_pack=pack,
        active_packs_version=version,
        departments=MappingProxyType({r["dept_code"]: bool(r["is_active"]) for r in dept_rows}),
        fingerprint=fp,
    )


def pin_pipe_snapshot(request: Request) -> PipeSettingsSnapshot | None:
    """요청 진입 시점의 PIPE 설정 스냅샷을 `request.state` 에 고정합니다."""
    if hasattr(request.state, "settings_snapshot"):
        return request.state.settings_snapshot
    snap = getattr(request.app.state, "settings_snapshot", None)
    if snap is not None:
        request.state.settings_snapshot = snap
        request.state.active_pack = snap.active_pack
    return snap


def request_pipe_departments(request: Request) -> Mapping[str, bool] | None:
    snap = pin_pipe_snapshot(request)
    if snap is not None:
        return snap.departments
    return getattr(request.app.state, "departments", None)

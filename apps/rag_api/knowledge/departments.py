"""부서와 임시 조직(TF)의 목록 · 만들기 · 고치기 · 끄기(시나리오 v2.5 150줄, 서비스 기획서 v2.0 136줄: 끄면 새 배정만 막고 기존 문서는 그대로).

바꾼 값은 APP 과 PIPE 가 재시작 없이 다시 읽음. 목적이나 핵심 용어를 바꾸면 같은 트랜잭션에서 추천(`recommend`)을 다시 만듦.
"""
import json
from typing import NamedTuple

import asyncpg

from rag_api.documents.admin.common import _conflict
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.department_contracts import (Department, DepartmentCreateRequest, DepartmentListResponse, DepartmentResponse,
                                                    DepartmentUpdateRequest)
from rag_api.knowledge.recommend import recommend
from rag_api.settings.departments import pack_label
from rag_api.settings.ontology_admin import _concepts
from rag_api.shared.column_update import changed
from rag_shared.concept_input import invalid
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import view_sql
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.source_check import COMMON_DEPT, WHOLE
from rag_shared.sql import Sql, render

DEPARTMENTS_SQL = """
SELECT t.dept_code, t.default_name, t.pack_labels_json::text AS labels, t.layer_group, t.ad_group_name, t.mission_profile, t.focus_concept_ids, t.is_active,
       (SELECT count(*) FROM user_account u WHERE u.status = 'active' AND (u.dept_code = t.dept_code OR t.dept_code = ANY(u.extra_depts))) AS people,
       (SELECT count(*) FROM document d WHERE d.dept_owner = t.dept_code AND d.current_version_id IS NOT NULL AND {seen}) AS owned_documents
FROM department t WHERE {wanted}
ORDER BY t.dept_code
"""
_INSERT_SQL = """
INSERT INTO department (dept_code, default_name, layer_group, ad_group_name, mission_profile, focus_concept_ids) VALUES ($1, $2, $3, $4, $5, $6)
"""
_LOCK_SQL = """
SELECT default_name, pack_labels_json::text AS labels, ad_group_name, mission_profile, focus_concept_ids, is_active FROM department WHERE dept_code = $1 FOR UPDATE
"""
_AUTO_CLASSIFY_LOCK_SQL = "SELECT 1 FROM system_setting WHERE setting_key = 'auto_classify' FOR SHARE"
_UPDATE_SQL = """
UPDATE department SET default_name = $2, pack_labels_json = $3::jsonb, ad_group_name = $4, mission_profile = $5, focus_concept_ids = $6, is_active = $7 WHERE dept_code = $1
"""
_EDITED = ("default_name", "pack_labels", "ad_group_name", "mission_profile", "focus_concept_ids", "is_active")
_RECOMMENDED_BY = {"mission_profile", "focus_concept_ids", "is_active"}


class DeptSettings(NamedTuple):
    active_pack: str
    ontology: OntologyPolicy  # 추천의 수와 하한
    hold_dept: str  # `auto_classify.hold_dept`: 옮겨 오다 보류한 문서를 두는 부서


async def _seen_concepts(conn, keeper: Keeper, ids: list[str]) -> set[str]:
    """이 가운데 요청자가 볼 수 있는 쓰는 중인 용어."""
    rows = await _concepts(conn, keeper.who, Sql(" AND c.concept_id = ANY($?::text[]) AND c.status = 'approved' AND c.is_active", (ids,))) if ids else []
    return {row["concept_id"] for row in rows}


async def _departments(conn, keeper: Keeper, settings: DeptSettings, wanted: Sql = Sql("TRUE")) -> list[dict]:
    sql, args = render(DEPARTMENTS_SQL, seen=view_sql(keeper.who.view), wanted=wanted)
    rows = [dict(row) for row in await conn.fetch(sql, *args)]
    seen = await _seen_concepts(conn, keeper, sorted({concept for row in rows for concept in row["focus_concept_ids"]}))
    return [{**row, "dept_name": pack_label(row["labels"], settings.active_pack) or row["default_name"], "pack_labels": json.loads(row["labels"]),
             "focus_concept_ids": [concept for concept in row["focus_concept_ids"] if concept in seen]} for row in rows]


async def _response(conn, keeper: Keeper, settings: DeptSettings, dept_code: str) -> DepartmentResponse:
    [row] = await _departments(conn, keeper, settings, Sql("t.dept_code = $?", (dept_code,)))
    return DepartmentResponse(**row, trace_id=keeper.trace_id)


async def list_departments(keeper: Keeper, settings: DeptSettings) -> DepartmentListResponse:
    async with keeper.pool.acquire() as conn:
        return DepartmentListResponse(departments=[Department(**row) for row in await _departments(conn, keeper, settings)], trace_id=keeper.trace_id)


def _checked(keeper: Keeper, sent: dict) -> tuple[dict, list[str]]:
    """사람이 적은 글의 개인정보 두 단계."""
    sent, warned = dict(sent), []
    for field in ("default_name", "mission_profile"):
        if field in sent:
            sent[field], found = keeper.checked(sent[field], field)
            warned += found
    if "pack_labels" in sent:
        labels = {pack: keeper.checked(name, "pack_labels") for pack, name in sent["pack_labels"].items()}
        sent["pack_labels"] = {pack: name for pack, (name, _) in labels.items()}
        warned += [warning for _, found in labels.values() for warning in found]
    return sent, list(dict.fromkeys(warned))


async def _focus(conn, keeper: Keeper, asked: list[str], stored: list[str]) -> list[str]:
    """볼 수 없는 용어는 없는 용어와 같은 422. 이미 든 볼 수 없는 것은 앞에 그대로 둠."""
    seen = await _seen_concepts(conn, keeper, [*asked, *stored])
    if any(concept not in seen for concept in asked):
        raise invalid("focus_concept_ids", "쓰는 중인 용어의 ID 만 넣을 수 있습니다.")
    return list(dict.fromkeys([*(concept for concept in stored if concept not in seen), *asked]))


async def create_department(keeper: Keeper, body: DepartmentCreateRequest, settings: DeptSettings) -> DepartmentResponse:
    if body.dept_code in WHOLE:  # 그런 부서가 생기면 문서의 열람 부서의 뜻이 바뀜
        raise invalid("dept_code", "부서 코드로 쓸 수 없는 이름입니다.")
    sent, warnings = _checked(keeper, body.model_dump(exclude={"dept_code"}))
    async with keeper.writing() as conn:
        sent["focus_concept_ids"] = await _focus(conn, keeper, sent["focus_concept_ids"], [])
        try:
            await conn.execute(_INSERT_SQL, body.dept_code, *(sent[name] for name in ("default_name", "layer_group", "ad_group_name", "mission_profile", "focus_concept_ids")))
        except asyncpg.UniqueViolationError:
            raise _conflict("DEPT_EXISTS", "이미 있는 부서 코드입니다(끈 부서 포함).") from None
        await keeper.record(conn, "dept_update", {"dept_code": body.dept_code, "op": "create", "before": None, "after": sent})
        await recommend(conn, body.dept_code, settings.ontology)
        made = await _response(conn, keeper, settings, body.dept_code)
    return made.model_copy(update={"warnings": warnings})


def _check_closable(dept_code: str, hold_dept: str) -> None:
    if dept_code == COMMON_DEPT:
        raise _conflict("COMMON_DEPT", "전사 공통은 끌 수 없습니다.")
    if dept_code == hold_dept:  # 끄면 이관이 멈춤
        raise _conflict("HOLD_DEPT", "옮겨 오다 보류한 문서를 두는 부서입니다. 설정(auto_classify)에서 다른 부서로 바꾼 뒤에 끄세요.")


async def _apply(conn, keeper: Keeper, dept_code: str, sent: dict) -> set[str]:
    """부서의 행을 잠그고 바뀐 칸만 고침. 그 칸의 이름."""
    row = await conn.fetchrow(_LOCK_SQL, dept_code)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "부서를 찾을 수 없습니다.")
    current = {**dict(row), "pack_labels": json.loads(row["labels"])}
    if "focus_concept_ids" in sent:
        sent = sent | {"focus_concept_ids": await _focus(conn, keeper, sent["focus_concept_ids"], current["focus_concept_ids"])}
    if changes := changed(current, sent):
        after = {**current, **changes}
        await conn.execute(_UPDATE_SQL, dept_code, *(json.dumps(after[name], ensure_ascii=False) if name == "pack_labels" else after[name] for name in _EDITED))
        await keeper.record(conn, "dept_update", {"dept_code": dept_code, "op": "update", "before": {name: current[name] for name in changes}, "after": changes})
    return set(changes)


async def update_department(keeper: Keeper, dept_code: str, body: DepartmentUpdateRequest, settings: DeptSettings) -> DepartmentResponse:
    sent, warnings = _checked(keeper, body.model_dump(exclude_unset=True))
    async with keeper.writing() as conn:
        if sent.get("is_active") is False:
            await conn.execute(_AUTO_CLASSIFY_LOCK_SQL)
            _check_closable(dept_code, (await read_policy(conn, "auto_classify")).hold_dept)
        if await _apply(conn, keeper, dept_code, sent) & _RECOMMENDED_BY:
            await recommend(conn, dept_code, settings.ontology)
        made = await _response(conn, keeper, settings, dept_code)
    return made.model_copy(update={"warnings": warnings})

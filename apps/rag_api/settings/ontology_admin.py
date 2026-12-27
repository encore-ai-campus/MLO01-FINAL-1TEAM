"""용어 사전 관리: 목록 · 추가 · 수정 · 회수(ontology_concepts.md 3 · 4절, 9경로 계획 C절).

- 숨김: 관리 목록에서 못 보는 문서도 지나가는 사람(`passes_unseen(Gate.RECORD)`)에게는 못 보는 A급 문서만(22차 회신 82줄), 그 밖의 사람에게는
  볼 수 없는 문서와 볼 수 없는 개념 모두(서비스 기획서 v2.0 47줄, B급 용어의 권한 = B급 문서의 권한).
  출처가 그런 문서인 개념은 없는 개념처럼(목록에 없음, 수정 · 회수 404), 관련 문서 ID 에서도 그런 문서는 뺌. 바꾼 뒤의 열람 값도 볼 수 있어야 저장됨.
- 쓰기는 사전 잠금(워커 게시 · 팩 설치와 같은 잠금) → 출처 문서 행 `FOR SHARE` → 개념 행 `FOR UPDATE` → 바꾼 열만 UPDATE →
  같은 트랜잭션에서 `dict_update` 감사.
  감사를 못 쓰면 함께 되돌림(500). 내용 열 UPDATE 권한이 아직 서버 DB 에 없으면 그 UPDATE 만 503(`column_update`).
- 사전 반영은 서버의 5초 지문 재적재(`settings/ontology.py`)가 함. 청크 재태깅은 하지 않음(명세 1절 대체 경로).
"""
from collections.abc import Collection
from dataclasses import dataclass, field
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.ontology import (
    Concept,
    ConceptListQuery,
    ConceptListResponse,
    ConceptResponse,
    ConceptRevokeRequest,
    ConceptUpdateRequest,
)
from rag_api.documents.admin.common import _conflict, _escape_like, _validate_grade_depts
from rag_api.settings import departments as dept_store
from rag_api.shared.column_update import RowUpdate, update_changed
from rag_api.shared.reasons import check_reason, normalize_reason
from rag_shared import audit
from rag_shared.concept_access import concept_in_view, concept_view_sql
from rag_shared.concept_input import ConceptCreateRequest, ConceptLevel, cleaned, invalid
from rag_shared.dictionary_lock import lock_dictionary
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, Viewer, passes_unseen, view_sql
from rag_shared.policy.protection import Gate
from rag_shared.source_check import COMMON_DEPT, WHOLE, added_depts
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.sql import Sql, render
from rag_shared.term_overlap import find_overlap

# {visible} = 이 화면에서 볼 수 있는 문서(`docs_sql`), {open} = 열 수도 있는 문서. 문서는 ID · 등급 · 허용 부서만 읽음.
# 출처 문서의 등급 · 부서 · 종류(source_*, 사전 후보의 열람 범위용, `Concept` 응답에 없음)는 개념과 같은 문장에서 읽음(사이에 바뀐 값이 섞이지 않게)
ADMIN_CONCEPTS_SQL = """
SELECT c.concept_id, c.canonical_term, c.synonyms, c.description, c.term_type,
       coalesce(c.dept_owner, {common}) AS dept_owner, c.related_doc_ids AS stored_related_doc_ids,
       ARRAY(SELECT r.doc_id FROM unnest(c.related_doc_ids) WITH ORDINALITY AS r(doc_id, n)
             WHERE NOT EXISTS (SELECT 1 FROM document d WHERE d.doc_id = r.doc_id AND NOT {visible}) ORDER BY r.n) AS related_doc_ids,
       ARRAY(SELECT r.doc_id FROM unnest(c.related_doc_ids) WITH ORDINALITY AS r(doc_id, n)
             WHERE EXISTS (SELECT 1 FROM document d WHERE d.doc_id = r.doc_id AND {visible} AND NOT {open}) ORDER BY r.n) AS restricted_doc_ids,
       c.knowledge_pack, c.security_level, c.allowed_depts, c.status, c.is_active, c.source_type, c.source_doc_id, c.dict_version,
       s.security_level AS source_security_level, s.allowed_depts AS source_allowed_depts, s.doc_type AS source_doc_type
FROM ontology_concept c
LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE NOT EXISTS (SELECT 1 FROM document d WHERE d.doc_id = c.source_doc_id AND NOT {visible}){filters}
ORDER BY c.concept_id{lock}
"""
RELATED_DOCS_SQL = "SELECT d.doc_id FROM document d WHERE d.doc_id = ANY({doc_ids}::text[]) AND {visible}"
# 개념 행보다 먼저 잡는 출처 문서 행 잠금(값은 읽지 않음). 출처 ID 는 바뀌지 않음(추가 때만 씀)
SOURCE_LOCK_SQL = ("SELECT 1 FROM document WHERE doc_id = (SELECT source_doc_id FROM ontology_concept WHERE concept_id = $1)"
                   " FOR SHARE OF document")
# 추가할 개념의 사전 판: 승인 · 활성 개념에 가장 많이 쓰인 값, 같으면 사전 순 뒤(명세 4절)
DICT_VERSION_SQL = """
SELECT dict_version FROM ontology_concept WHERE status = 'approved' AND is_active
GROUP BY dict_version ORDER BY count(*) DESC, dict_version DESC LIMIT 1
"""
WHOLE_DEPTS = {level: [dept] for dept, level in WHOLE.items()}  # 서버가 채우는 열람 값(명세 3.2 3번, 등급 짝 계약 값)
ACL_FIELDS = ("security_level", "allowed_depts")
SOURCE_FIELDS = ("source_type", "source_doc_id")  # 추가 때만 받는 출처(후보 승인)
TERM_FIELDS = {"canonical_term", "synonyms", *ACL_FIELDS}
EDITABLE = ("canonical_term", "synonyms", "description", "term_type", "dept_owner", "related_doc_ids", "knowledge_pack",
            *ACL_FIELDS)
NEW_CONCEPT = {"stored_related_doc_ids": [], "related_doc_ids": [], "allowed_depts": None}  # 추가의 "지금 값"


@dataclass(frozen=True)
class Edit:
    """쓰기 요청 묶음. `policy` · `pii_block` 은 요청에 고정한 스냅샷의 `ontology_policy` · `input_pii_policy.block_types`,
    `limits` 는 `request_limits`, `view` 는
    `document_view_permissions`."""
    pool: object
    who: Reader
    trace_id: str
    ip: str | None
    policy: OntologyPolicy
    pii_block: tuple[str, ...]
    limits: RequestLimitsPolicy
    view: DocumentViewPermissions
    audit: dict = field(default_factory=dict)  # dict_update 에 더할 키(후보 승인의 task_id · origin)

    @property
    def ctx(self) -> AuthContext:
        return self.who.ctx


def screen_view(who: Reader) -> Viewer:
    """사전 화면에서 볼 수 있는 범위. 관리 목록을 지나가는 사람에게는 못 보는 A급만 가림."""
    return who.view.any_dept() if passes_unseen(Gate.RECORD, who) else who.view


def docs_sql(who: Reader) -> Sql:
    """사전 화면에서 볼 수 있는 문서 `d`."""
    return view_sql(screen_view(who), "d")


async def _concepts(conn, who: Reader, filters: Sql, *, lock: bool = False) -> list[dict]:
    """사전 화면(편집 · 변경 요청)에서 이 사람이 볼 수 있는 개념."""
    seen = concept_view_sql(screen_view(who), Sql("c.security_level"), Sql("c.allowed_depts"), Sql("s.doc_type"))
    sql, args = render(ADMIN_CONCEPTS_SQL, common=COMMON_DEPT, visible=docs_sql(who), open=view_sql(who.view), filters=Sql(" AND ") + seen + filters,
                       lock=Sql(" FOR UPDATE OF c" if lock else ""))
    return [dict(r) for r in await conn.fetch(sql, *args)]


async def _concept(conn, who: Reader, concept_id: str, *, lock: bool = False) -> dict:
    rows = await _concepts(conn, who, Sql(" AND c.concept_id = $?", (concept_id,)), lock=lock)
    if not rows:
        raise ApiError(404, "NOT_FOUND", "개념을 찾을 수 없습니다.")
    return rows[0]


async def list_concepts(pool, query: ConceptListQuery, who: Reader, trace_id: str) -> ConceptListResponse:
    filters = Sql("")
    if query.status is not None:
        filters += Sql(" AND c.status = $?", (query.status,))
    if query.knowledge_pack is not None:
        filters += Sql(" AND c.knowledge_pack = $?", (query.knowledge_pack,))
    if query.q is not None:
        pattern = f"%{_escape_like(normalize_reason(query.q))}%"
        filters += Sql(" AND (c.canonical_term ILIKE $? OR EXISTS (SELECT 1 FROM unnest(c.synonyms) s WHERE s ILIKE $?))",
                       (pattern, pattern))
    async with pool.acquire() as conn:
        rows = await _concepts(conn, who, filters)
    return ConceptListResponse(concepts=[Concept(**r) for r in rows], trace_id=trace_id)


def _pii(field: str, text: str | None, block: Collection[str]) -> tuple[str | None, list[str]]:
    """관리자 사유와 같은 개인정보 두 단계(치명 400, 연락처 등은 가림 + 경고). 감사 `before` · `after` 에 남기 때문.
    `block` 은 요청에 고정한 스냅샷의 `input_pii_policy.block_types`."""
    try:
        return check_reason(text, block)
    except ApiError as e:
        e.extra["field"] = field
        raise


def _acl(level: str, depts: list[str] | None, sent: set[str]) -> list[str]:
    """등급과 열람 값의 짝(명세 3.2 3번). 열람 값을 보내지 않으면 C · D 는 서버가 채우고 B 는 지금 값(없으면 422)."""
    if "allowed_depts" not in sent and level in WHOLE_DEPTS:
        depts = WHOLE_DEPTS[level]
    bad, deduped = _validate_grade_depts(level, depts)
    if bad is not None:
        raise invalid(bad, "보안 등급과 열람 부서 짝이 맞지 않습니다.")
    return deduped


async def _check_depts(conn, current: dict, row: dict, had: Collection[str] = ()) -> None:
    """새로 더하는 부서만 켜져 있는지 봄(문서의 열람 부서와 같음). `had` 는 지금 값 말고도 이미 열려 있는 부서."""
    owner = [row["dept_owner"]] if row["dept_owner"] != current.get("dept_owner") else []
    depts = added_depts(row["allowed_depts"] or (), (*(current["allowed_depts"] or ()), *had))
    active = await dept_store.active_codes(conn, [*owner, *depts]) if owner or depts else set()
    if any(d not in active for d in owner):
        raise invalid("dept_owner", "있는 부서 코드가 아닙니다.")
    if any(d not in active for d in depts):
        raise invalid("allowed_depts", "있는 부서 코드만 넣을 수 있습니다.")


async def _related(conn, who: Reader, requested: list[str], kept: list[str]) -> list[str]:
    """요청한 관련 문서가 모두 있고 요청자가 볼 수 있어야 함(못 보는 문서는 없는 문서와 같은 422). 못 보는 저장값은 앞에 그대로 둠."""
    sql, args = render(RELATED_DOCS_SQL, doc_ids=requested, visible=docs_sql(who))
    visible = {r["doc_id"] for r in await conn.fetch(sql, *args)} if requested else set()
    if any(doc_id not in visible for doc_id in requested):
        raise invalid("related_doc_ids", "있는 문서 ID 만 넣을 수 있습니다.")
    return [*kept, *requested]


def _check_seen(who: Reader, row: dict) -> None:
    """바꾼 뒤의 열람 값을 볼 수 있는지. 출처 문서를 따르는 값(후보 승인)은 저장한 뒤 다시 읽을 때 봄."""
    if row.get("source_doc_id") is None and not concept_in_view(screen_view(who), row["security_level"], row["allowed_depts"], None):
        raise invalid("allowed_depts", "볼 수 있는 부서의 개념만 저장할 수 있습니다.")


async def _overlapping(conn, who: Reader, row: dict) -> None:
    if (found := await find_overlap(conn, row)) is None:
        return
    seen = await _concepts(conn, who, Sql(" AND c.concept_id = $?", (found.concept_id,)))
    raise _conflict("TERM_CONFLICT", "같은 열람 범위의 다른 개념과 표기가 겹칩니다.", term=found.term, **({"concept_id": found.concept_id} if seen else {}))


async def _resolve(conn, who: Reader, current: dict, sent: dict, had: Collection[str] = ()) -> dict:
    """지금 값(추가는 기본값)에 보낸 값을 얹어 저장할 내용 열을 만들고 DB 가 필요한 검사를 함(명세 3.2 3 · 4번 · 충돌). `had` 는 지금 값 말고도 이미 열려 있는 부서."""
    names = set(sent)
    row = {**current, "related_doc_ids": current["stored_related_doc_ids"], **sent}
    if names & set(ACL_FIELDS):
        row["allowed_depts"] = _acl(row["security_level"], row["allowed_depts"], names)
        _check_seen(who, row)
    if names & {"canonical_term", "synonyms"}:
        row["synonyms"] = [s for s in row["synonyms"] if s != row["canonical_term"]]
    await _check_depts(conn, current, row, had)
    if "related_doc_ids" in names:
        hidden = [d for d in current["stored_related_doc_ids"] if d not in current["related_doc_ids"]]
        row["related_doc_ids"] = await _related(conn, who, row["related_doc_ids"], hidden)
    if names & TERM_FIELDS:
        await _overlapping(conn, who, row)
    return row


async def _record(conn, edit: Edit, detail: dict) -> UUID:
    """`dict_update` 한 줄: concept_id · op · before · after(바뀐 필드만, 추가는 before null) · 회수 reason + trace_id(명세 4절)."""
    return await audit.record(conn, "dict_update", edit.ctx.user_id, None, detail | edit.audit | {"trace_id": edit.trace_id},
                              edit.ip)


def create_fields(edit: Edit, body: ConceptCreateRequest) -> dict:
    """추가할 필드: 보낸 값을 정리하고(보내지 않은 allowed_depts 만 빠짐, C · D 는 서버가 채움) 보내지 않은 용어 종류 · 등급은
    모델 기본값(기동 때 굳음) 대신 요청 때 설정 ontology_policy.create_defaults(C11)."""
    sent = cleaned(body.model_dump(exclude_none=True), edit.limits)
    return sent | {name: value for name, value in edit.policy.create_defaults.model_dump().items() if name not in body.model_fields_set}


async def insert_concept(conn, edit: Edit, sent: dict, had: Collection[str] = ()) -> dict:
    """호출한 쪽 트랜잭션 안의 추가. `sent` 에 `source_type` · `source_doc_id` 가 있으면 그 값(후보 승인), 없으면 manual. `had` 는 출처 문서가 이미 열려 있는 부서."""
    await lock_dictionary(conn, shared=False)
    row = await _resolve(conn, edit.who, NEW_CONCEPT, sent, had)  # 번호 겹침보다 먼저: 틀린 값으로 못 보는 용어의 번호를 물어보지 못하게
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM ontology_concept WHERE concept_id = $1)", sent["concept_id"]):
        raise _conflict("CONCEPT_EXISTS", "이미 있는 개념 ID 입니다(회수한 개념 포함).")
    stored = {name: row[name] for name in ("concept_id", *EDITABLE)}
    stored |= {"status": "approved", "is_active": True, "source_type": "manual"}
    stored |= {name: sent[name] for name in SOURCE_FIELDS if name in sent}
    if version := await conn.fetchval(DICT_VERSION_SQL):  # 사전이 비었으면 DB 기본값
        stored["dict_version"] = version
    columns = ", ".join(stored)  # 이름은 코드가 정한 열 이름뿐
    await conn.execute(f"INSERT INTO ontology_concept ({columns}) VALUES ({', '.join(f'${i}' for i in range(1, len(stored) + 1))})",
                       *stored.values())
    await _record(conn, edit, {"concept_id": stored["concept_id"], "op": "create", "before": None, "after": stored})
    return await _concept(conn, edit.who, stored["concept_id"])


async def create_concept(edit: Edit, body: ConceptCreateRequest) -> ConceptResponse:
    sent = create_fields(edit, body)
    sent["description"], warnings = _pii("description", sent["description"], edit.pii_block)
    async with edit.pool.acquire() as conn, conn.transaction():
        concept = await insert_concept(conn, edit, sent)
    return ConceptResponse(**concept, warnings=warnings, trace_id=edit.trace_id)


def _row_update(concept_id: str, trace_id: str) -> RowUpdate:
    return RowUpdate("ontology_concept", Sql("concept_id = $?", (concept_id,)), "용어 사전", trace_id)


async def locked_live(conn, edit: Edit, concept_id: str) -> dict:
    """사전 잠금 → 출처 문서 행 `FOR SHARE` → 개념 행 `FOR UPDATE`(숨긴 개념 404, 회수한 개념 409). 문서 등급 변경(문서 행 →
    트리거로 개념 행)과 같은 순서라 교착이 없고, 커밋하지 않은 등급 변경이 있으면 끝나기를 기다린 뒤 개념 · 출처를 같은 새 값으로
    봄(팩 설치 · 후보 추가의 출처 잠금과 같은 순서). 같은 트랜잭션에서 다시 불러도 됨(잠금이 겹침)."""
    await lock_dictionary(conn, shared=False)
    await conn.execute(SOURCE_LOCK_SQL, concept_id)
    current = await _concept(conn, edit.who, concept_id, lock=True)
    if current["status"] == "revoked":
        raise _conflict("CONCEPT_REVOKED", "회수한 개념입니다.")
    return current


def stored_values(current: dict) -> dict:
    """개념 행의 저장값(관련 문서는 못 보는 ID 까지). 감사 `before` 와 후보의 요청 때 값이 이 꼴."""
    return {**current, "related_doc_ids": current["stored_related_doc_ids"]}


async def apply_update(conn, edit: Edit, concept_id: str, sent: dict) -> dict:
    """호출한 쪽 트랜잭션 안의 수정."""
    current = await locked_live(conn, edit, concept_id)
    if current["source_doc_id"] is not None and (acl_sent := [f for f in ACL_FIELDS if f in sent]):
        raise invalid(acl_sent[0], "출처 문서가 있는 개념의 열람 값은 출처 문서를 따릅니다.")
    stored = stored_values(current)
    row = await _resolve(conn, edit.who, current, sent)
    changes = await update_changed(conn, _row_update(concept_id, edit.trace_id), stored, {n: row[n] for n in EDITABLE})
    if changes:
        before = {name: stored[name] for name in changes}
        await _record(conn, edit, {"concept_id": concept_id, "op": "update", "before": before, "after": changes})
    return await _concept(conn, edit.who, concept_id)


async def update_concept(edit: Edit, concept_id: str, body: ConceptUpdateRequest) -> ConceptResponse:
    sent = cleaned(body.model_dump(exclude_unset=True), edit.limits)
    warnings = []
    if "description" in sent:
        sent["description"], warnings = _pii("description", sent["description"], edit.pii_block)
    async with edit.pool.acquire() as conn, conn.transaction():
        concept = await apply_update(conn, edit, concept_id, sent)
    return ConceptResponse(**concept, warnings=warnings, trace_id=edit.trace_id)


async def apply_revoke(conn, edit: Edit, concept_id: str, reason: str | None) -> dict:
    """호출한 쪽 트랜잭션 안의 회수."""
    current = await locked_live(conn, edit, concept_id)
    # 회수해도 is_active 는 true 그대로(v2.4 에 끄는 트리거 · rag_app 열 권한 없음, 계획 C-a). 쓰는 곳은 status 로 걸러 즉시 빠짐
    await update_changed(conn, _row_update(concept_id, edit.trace_id), current, {"status": "revoked"})
    await _record(conn, edit, {"concept_id": concept_id, "op": "revoke", "before": {"status": current["status"]},
                               "after": {"status": "revoked"}, "reason": reason})
    return await _concept(conn, edit.who, concept_id)


async def revoke_concept(edit: Edit, concept_id: str, body: ConceptRevokeRequest) -> ConceptResponse:
    reason, warnings = _pii("reason", body.reason, edit.pii_block)
    async with edit.pool.acquire() as conn, conn.transaction():
        concept = await apply_revoke(conn, edit, concept_id, reason)
    return ConceptResponse(**concept, warnings=warnings, trace_id=edit.trace_id)

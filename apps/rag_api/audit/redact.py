"""감사 로그 조회 · CSV 내려받기에서 열람 불가 주인의 내용 글 가리기(12-31 사용자, #237 검토 4).

저장된 `auth_audit_log.detail_json` 은 바꾸지 않고 읽을 때만 가립니다.
- `dict_update`: 개념을 볼 수 없으면(지금 범위 + 출처 문서 + 상세의 앞뒤 범위) `before` · `after` 의 내용 칸과 `reason` 을 `None`.
- 문서 자유 입력 사유(`doc_reject` 등): 문서(와 판이 있으면 판 머리말, 앞뒤 열람 값이 있으면 그것까지)를 볼 수 없으면 `reason` 을 `None`.
- 주인이 지워졌거나 찾을 수 없으면 가림. 전사 관리자(`who.view.everything`)는 DB 조회 없이 원문 유지.
"""
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from rag_shared.concept_access import concept_in_view, concept_view_sql
from rag_shared.policy.document_view import Reader, can_view, can_view_doc_and_version, view_sql
from rag_shared.sql import render
from rag_shared.version_header import HEAD_CHARS

CONCEPT_TEXT_KEYS = frozenset({"canonical_term", "synonyms", "description", "related_doc_ids"})
DOC_REASON_ACTIONS = frozenset({
    "doc_reject", "doc_approve", "doc_abandon", "doc_unpublish", "doc_extend", "doc_expire",
    "doc_rollback", "doc_reactivate", "doc_acl_update", "doc_acl_rollback",
    "doc_upload", "builder_publish",
})
RELATION_ACTIONS = frozenset({"relation_update", "review_revoke"})
_CONCEPT_SQL = """
SELECT c.security_level, c.allowed_depts, s.doc_type AS source_doc_type
FROM ontology_concept c
LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE c.concept_id = {concept_id}
  AND (c.source_doc_id IS NULL OR EXISTS (SELECT 1 FROM document d WHERE d.doc_id = c.source_doc_id AND {where}))
  AND {concept_where}
"""
_DOC_SQL = "SELECT d.doc_id, d.security_level, d.allowed_depts, d.doc_type FROM document d WHERE d.doc_id = {doc_id} AND {where}"
_VER_SQL = """
SELECT left(v.raw_markdown, {head}) AS head
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id = {version_id} AND v.doc_id = {doc_id} AND {where}
"""


def _parse_uuid(raw: Any) -> UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _concept_snap_visible(who: Reader, snap: Any, doc_type: str | None) -> bool:
    if not isinstance(snap, Mapping):
        return True
    level, depts = snap.get("security_level"), snap.get("allowed_depts")
    if not isinstance(level, str) or not isinstance(depts, list):
        return True
    return concept_in_view(who.view, level, depts, doc_type)


def _doc_snap_visible(who: Reader, doc: Mapping[str, Any], snap: Any) -> bool:
    if not isinstance(snap, Mapping):
        return True
    patch = {k: snap[k] for k in ("security_level", "allowed_depts", "doc_type") if k in snap}
    if not patch:
        return True
    return can_view(who.view, {**doc, **patch})


def _mask_dict_update(detail: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail)
    for side in ("before", "after"):
        if isinstance(out.get(side), Mapping):
            out[side] = {k: (None if k in CONCEPT_TEXT_KEYS else v) for k, v in out[side].items()}
    if "reason" in out:
        out["reason"] = None
    return out


def _mask_relation(detail: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail)
    for side in ("before", "after"):
        if isinstance(out.get(side), Mapping) and "clauses" in out[side]:
            out[side] = {**out[side], "clauses": None}
    if "reason" in out:
        out["reason"] = None
    return out


class AuditRedactor:
    """한 트랜잭션 안에서 주인(개념 · 문서 · 판) 조회를 캐시해 목록 · CSV 가 같은 규칙으로 상세를 가림."""

    def __init__(self, conn, who: Reader) -> None:
        self._conn = conn
        self._who = who
        self._concepts: dict[str, dict[str, Any] | None] = {}
        self._docs: dict[str, dict[str, Any] | None] = {}
        self._heads: dict[tuple[str, UUID], str | None] = {}

    async def redact(self, action: str, detail: dict[str, Any]) -> dict[str, Any]:
        if self._who.view.everything:
            return detail
        if action == "dict_update":
            return detail if await self._can_see_concept(detail) else _mask_dict_update(detail)
        if action == "dept_update":
            return await self._redact_dept_update(detail)
        if action in RELATION_ACTIONS:
            return detail if await self._can_see_relation(detail) else _mask_relation(detail)
        if action in DOC_REASON_ACTIONS and detail.get("reason") is not None:
            return detail if await self._can_see_doc(detail) else {**detail, "reason": None}
        return detail

    async def _concept(self, concept_id: str) -> dict[str, Any] | None:
        if concept_id not in self._concepts:
            sql, args = render(
                _CONCEPT_SQL, concept_id=concept_id, where=view_sql(self._who.view, "d"),
                concept_where=concept_view_sql(self._who.view, "c.security_level", "c.allowed_depts", "s.doc_type"),
            )
            row = await self._conn.fetchrow(sql, *args)
            self._concepts[concept_id] = None if row is None else dict(row)
        return self._concepts[concept_id]

    async def _doc(self, doc_id: str) -> dict[str, Any] | None:
        if doc_id not in self._docs:
            sql, args = render(_DOC_SQL, doc_id=doc_id, where=view_sql(self._who.view, "d"))
            row = await self._conn.fetchrow(sql, *args)
            self._docs[doc_id] = None if row is None else dict(row)
        return self._docs[doc_id]

    async def _head(self, doc_id: str, vid: UUID) -> str | None:
        key = (doc_id, vid)
        if key not in self._heads:
            sql, args = render(_VER_SQL, version_id=vid, doc_id=doc_id, head=HEAD_CHARS, where=view_sql(self._who.view, "d"))
            self._heads[key] = await self._conn.fetchval(sql, *args)
        return self._heads[key]

    async def _can_see_concept(self, detail: Mapping[str, Any]) -> bool:
        cid = detail.get("concept_id")
        if not isinstance(cid, str):
            return False
        row = await self._concept(cid)
        if row is None:
            return False
        return all(_concept_snap_visible(self._who, detail.get(side), row["source_doc_type"]) for side in ("before", "after"))

    async def _visible_concepts(self, cids: list[Any]) -> list[str]:
        kept: list[str] = []
        for cid in cids:
            if isinstance(cid, str) and await self._concept(cid) is not None:
                kept.append(cid)
        return kept

    async def _redact_dept_update(self, detail: dict[str, Any]) -> dict[str, Any]:
        out = dict(detail)
        for side in ("before", "after"):
            snap = out.get(side)
            if isinstance(snap, Mapping) and isinstance(snap.get("focus_concept_ids"), list):
                out[side] = {**snap, "focus_concept_ids": await self._visible_concepts(snap["focus_concept_ids"])}
        return out

    async def _can_see_sources(self, detail: Mapping[str, Any]) -> bool:
        sources = detail.get("source_doc_ids")
        if sources is None:
            return True
        if not isinstance(sources, list):
            return False
        for sid in sources:
            if not isinstance(sid, str) or await self._doc(sid) is None:
                return False
        return True

    async def _can_see_relation(self, detail: Mapping[str, Any]) -> bool:
        doc_id = detail.get("doc_id")
        if not isinstance(doc_id, str) or await self._doc(doc_id) is None:
            return False
        other = detail.get("other_doc_id")
        if other is None:
            return True
        return isinstance(other, str) and await self._doc(other) is not None

    async def _can_see_doc(self, detail: Mapping[str, Any]) -> bool:
        doc_id = detail.get("doc_id")
        if not isinstance(doc_id, str):
            return False
        doc = await self._doc(doc_id)
        if doc is None:
            return False
        if not all(_doc_snap_visible(self._who, doc, detail.get(side)) for side in ("before", "after")):
            return False
        if not await self._can_see_sources(detail):
            return False
        if "version_id" in detail and detail["version_id"] is not None:
            vid = _parse_uuid(detail["version_id"])
            if vid is None:
                return False
            return can_view_doc_and_version(self._who.view, doc, await self._head(doc_id, vid))
        return True

"""야간 사전 후보: 뽑을 문서와 있는 용어를 읽고, 가려낸 후보를 `review_task` 에 넣음(계정 `rag_pipeline`).

등급 · 열람 부서 · 소관 부서 · 출처는 모두 여기서 문서의 지금 값으로 채움. 용어가 다른 부서로 새지 않게 하는 규칙 둘:
- LLM 에게 알리는 용어는 그 문서를 보는 사람이 모두 볼 수 있는 것만(`_covers`).
- 있는 용어에 말을 보태는 것은 용어를 보는 사람이 모두 문서도 볼 때만(`may_add_words`): 재무팀 문서의 말이 전사 용어에 붙지 않게.
"""
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import uuid4

from rag_pipeline.candidate_answer import Dropped, Found, explained, surface, surfaces, written
from rag_shared.cleanse import Bars, Finding, cleanse, hide, hide_pii, without_format_characters
from rag_shared.concept_candidates import (
    CONCEPT_TASK,
    TASK_TYPES,
    CandidatePayload,
    CandidateScope,
    candidate_key,
    dept_key,
    may_add_words,
    request_scope,
    still_for_the_same_people,
)
from rag_shared.concept_input import ConceptCreateRequest, cleaned
from rag_shared.current_version import current_predicate
from rag_shared.errors import ApiError
from rag_shared.person_names import Staff, people
from rag_shared.policy import approval_scope_fits
from rag_shared.policy.document_view import read_level
from rag_shared.policy.protection import department_only, derivable
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.salary import pay_scores
from rag_shared.sql import render
from rag_shared.term_overlap import term_key
from rag_shared.version_header import body_of, header_or_empty

TARGET_TYPE = "concept"
TARGET_CHARS = 118  # `target_id VARCHAR(128)` 에서 덧붙이는 ` #` 와 여덟 자를 뺀 자리
# 회사가 올린 현행 판. 새로 만들어진 판이 먼저
WAITING_SQL = """
SELECT v.version_id::text AS version_id, d.security_level, d.knowledge_pack
FROM document d JOIN document_version v ON v.doc_id = d.doc_id AND {current}
WHERE v.source_intake_id IS NOT NULL AND {derivable} AND v.version_id <> ALL({done}::uuid[])
ORDER BY v.created_at DESC, v.version_id
"""
DOC_SQL = """
SELECT d.doc_id, d.title, d.doc_type, d.dept_owner, d.knowledge_pack, d.security_level, d.allowed_depts, v.raw_markdown
FROM document d JOIN document_version v ON v.doc_id = d.doc_id AND {current}
WHERE v.version_id = {version}::uuid AND {derivable}
"""
# 회수한 용어도 읽음: 사람이 쓰지 않기로 한 말을 밤마다 다시 내지 않게
CONCEPTS_SQL = """
SELECT c.concept_id, c.canonical_term, c.synonyms, c.description, c.status, c.knowledge_pack, c.security_level, c.allowed_depts, c.source_doc_id,
       s.security_level AS source_security_level, s.allowed_depts AS source_allowed_depts, s.doc_type AS source_doc_type
FROM ontology_concept c LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE c.status = 'revoked' OR (c.status = 'approved' AND c.is_active) ORDER BY c.concept_id
"""
# 미결 작업 500건(04 ERD v2.5 464줄). 사람이 낸 용어 요청은 세지 않음(경계 계약 1.3)
OPEN_SQL = "SELECT count(*) FROM review_task WHERE status = 'pending' AND target_type <> 'concept_request'"
LOCK_DOC_SQL = "SELECT FROM document WHERE doc_id = $1 FOR SHARE"
REJECTED_SQL = """
SELECT payload_json::text FROM review_task
WHERE status = 'rejected' AND task_type = $1 AND (target_id = $2 OR starts_with(target_id, $2 || ' #')) AND decided_at > now() - make_interval(days => $3)
"""
# 같은 대상으로 대기 중인 LLM 후보와 그 출처 문서의 지금 열람 값(A급이거나 현행 판이 없으면 비어 있음)
PENDING_SQL = """
SELECT t.target_id, t.payload_json::text, d.security_level, d.allowed_depts, d.doc_type
FROM review_task t LEFT JOIN document d ON d.doc_id = t.payload_json ->> 'source_doc_id' AND d.current_version_id IS NOT NULL AND {derivable}
WHERE t.status = 'pending' AND t.target_type = {target_type} AND t.task_type = {task_type} AND (t.target_id = {target} OR starts_with(t.target_id, {target} || ' #'))
"""
INSERT_SQL = """
INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, payload_json) VALUES ($1, $2, $3, $4, $5::jsonb)
ON CONFLICT (task_type, target_type, target_id) WHERE status = 'pending' DO NOTHING RETURNING task_id
"""


@dataclass(frozen=True)
class Basis:
    """후보를 뽑은 바탕: 문서와, 그 문서를 보는 사람이 모두 볼 수 있는 용어(회수한 것 포함). 보내기 앞 · 넣기 앞에 다시 읽어 견줌."""
    version_id: str
    doc: Mapping[str, Any]
    concepts: tuple[Mapping[str, Any], ...]
    body: str  # 개인정보를 가린 본문(경계 계약 2.7): 저장된 글은 검수자가 두기로 한 번호와 급여가 그대로임

    def known(self) -> list[Mapping[str, Any]]:
        """LLM 에게 알릴 만한 용어. 글에 나오는 것부터."""
        text = term_key(self.body)
        usable = [c for c in self.concepts if c["status"] == "approved" and c["source_doc_type"] in (None, self.doc["doc_type"])]
        return sorted(usable, key=lambda c: not any(term_key(t) in text for t in _terms(c)))


@dataclass(frozen=True)
class Candidate:
    task_type: str
    target_id: str
    payload: dict[str, Any]


def _terms(concept: Mapping[str, Any]) -> tuple[str, ...]:
    return (concept["canonical_term"], *concept["synonyms"])


def _covers(concept: Mapping[str, Any], doc: Mapping[str, Any]) -> bool:
    """문서를 보는 사람이 모두 용어의 열람 범위에도 드는지(판의 범위를 견주는 것과 같은 규칙)."""
    return derivable(concept["security_level"]) and approval_scope_fits(doc, concept)


async def waiting(conn, today: date, done: Iterable[str]) -> list[Mapping[str, Any]]:
    sql, args = render(WAITING_SQL, current=current_predicate(today), derivable=derivable_sql("d"), done=list(done))
    return await conn.fetch(sql, *args)


def _mask_document(title: str, body: str, bars: Bars, staff: Staff | None) -> tuple[str, str]:
    """번호와 문맥 · 직원 명부 기반 급여까지 가려 LLM 에 보낼 (제목, 본문)을 돌려줌."""
    title = cleanse(without_format_characters(title))
    title, body = hide_pii(title, bars)[0], hide_pii(body, bars)[0]
    in_title, in_body = pay_scores(title, body, people(bars.titles), staff)
    title = hide(title, [Finding("salary", one.start, one.end, one.score) for one in in_title if one.score >= bars.pay])
    body = hide(body, [Finding("salary", one.start, one.end, one.score) for one in in_body if one.score >= bars.pay])
    return title, body


async def read_basis(conn, today: date, version_id: str, rules: "Rules") -> Basis | None:
    """뽑을 수 있는 문서가 아니게 됐으면 None: 새 판 · 내림 · A급, 판의 머리말이 A급이거나 읽을 수 없음."""
    sql, args = render(DOC_SQL, current=current_predicate(today), version=version_id, derivable=derivable_sql("d"))
    doc = await conn.fetchrow(sql, *args)
    if doc is None or not derivable(read_level(header_or_empty(doc["raw_markdown"]), doc["security_level"])):
        return None
    concepts = tuple(dict(c) for c in await conn.fetch(CONCEPTS_SQL) if _covers(c, doc))
    title, body = _mask_document(doc["title"], body_of(doc["raw_markdown"]), rules.bars, rules.staff)
    return Basis(version_id, dict(doc) | {"title": title}, concepts, body)


async def open_tasks(conn) -> int:
    return await conn.fetchval(OPEN_SQL)


@dataclass(frozen=True)
class Rules:
    """회사 설정 가운데 후보를 가리는 데 쓰는 것."""
    limits: RequestLimitsPolicy
    view: DocumentViewPermissions
    bars: Bars  # 가릴 개인정보의 기준(`InputPiiPolicy.hides`)
    staff: Staff | None = None


class Judge:
    """한 문서의 답을 하나씩 후보로 바꿈. 받은 표기는 `taken` 에 더해 같은 답 안에서도 겹치지 않게."""

    def __init__(self, basis: Basis, known: Sequence[Mapping[str, Any]], rules: Rules):
        self.basis, self.doc, self.rules = basis, basis.doc, rules
        self.known, self.text = known, written(basis.body)
        self.taken = {term_key(t) for c in basis.concepts for t in _terms(c)}

    def candidate(self, found: Found) -> Candidate:
        """받지 않으면 `Dropped`."""
        try:
            made = self._create(found) if found.known is None else self._update(found, self._concept(found.known))
        except ApiError:  # 용어 사전의 길이 · 개수 · 글자 검사
            raise Dropped("bad_value") from None
        CandidatePayload.model_validate(made.payload, context={"task_type": made.task_type})
        return made

    def _concept(self, no: int) -> Mapping[str, Any]:
        if not 1 <= no <= len(self.known):
            raise Dropped("unknown_concept")
        concept = self.known[no - 1]
        if not may_add_words(self.doc, concept, self.rules.view):
            raise Dropped("wider_concept")
        return concept

    def _create(self, found: Found) -> Candidate:
        term = surface(found.term, self.text, self.rules.bars)
        if term_key(term) in self.taken:
            raise Dropped("known_term")
        if term_key(term) == term_key(self.doc["title"]):
            raise Dropped("title")
        synonyms = surfaces(found.synonyms, self.text, {*self.taken, term_key(term)}, self.rules.bars)
        doc, level, depts = self.doc, self.doc["security_level"], sorted(self.doc["allowed_depts"])
        values = cleaned({"concept_id": f"CON-LLM-{uuid4().hex[:12].upper()}", "canonical_term": term, "description": explained(found.description, (term, *synonyms), self.rules.bars),
                          "synonyms": synonyms, "dept_owner": doc["dept_owner"],
                          "knowledge_pack": doc["knowledge_pack"], "security_level": level, "allowed_depts": depts}, self.rules.limits)
        ConceptCreateRequest.model_validate(values)
        self.taken |= {term_key(t) for t in _terms(values)}
        scope = CandidateScope(status=None, security_level=level, allowed_depts=depts, source_doc_id=doc["doc_id"],
                               source_security_level=level, source_allowed_depts=depts, source_doc_type=doc["doc_type"])
        key = candidate_key(term, dept_key(depts) if department_only(level) else None)
        return Candidate(TASK_TYPES[0], key, self._payload("create", values, scope))

    def _update(self, found: Found, concept: Mapping[str, Any]) -> Candidate:
        """동의어가 있으면 동의어만, 없으면 설명만: 검수하는 사람이 하나씩 정하게."""
        if added := surfaces((found.term, *found.synonyms), self.text, self.taken, self.rules.bars):
            values = {"synonyms": [*concept["synonyms"], *added]}
        elif self._says_otherwise(found, concept):
            values = {"description": explained(found.description, bars=self.rules.bars)}
        else:
            raise Dropped("known_term")
        values = cleaned(values, self.rules.limits)
        self.taken |= {term_key(t) for t in added}
        payload = self._payload("update", values, request_scope(concept)) | {"before": {name: concept[name] for name in values}}
        return Candidate(CONCEPT_TASK, concept["concept_id"], payload)

    @staticmethod
    def _says_otherwise(found: Found, concept: Mapping[str, Any]) -> bool:
        """그 용어를 가리키며 지금과 다른 설명을 냈는지."""
        about = term_key(found.term) in {term_key(t) for t in _terms(concept)}
        return about and term_key(found.description) not in ("", term_key(concept["description"]))

    def _payload(self, op: str, values: dict, scope: CandidateScope) -> dict:
        return {"op": op, "origin": "llm", "values": values, "source_doc_id": self.doc["doc_id"], "source_version_id": self.basis.version_id, "scope": scope.model_dump()}


def _again(payload: Mapping[str, Any], old: Mapping[str, Any]) -> bool:
    """반려한 것과 같은 것을 또 내는지: 새 용어는 같은 대상이면, 있는 용어는 같은 말이나 같은 칸의 설명이 들어 있으면.
    보는 사람이 그때와 달라졌으면 아님: 범위가 바뀌어 반려하라고 안내한 후보가 새 판의 후보를 막지 않게."""
    if (then := old.get("scope")) and not approval_scope_fits(payload["scope"], then):
        return False
    if payload["op"] == "create":
        return True
    new, was = payload["values"], old.get("values") or {}
    if "synonyms" not in new:
        return "description" in was
    before = {term_key(t) for t in payload["before"]["synonyms"]}
    return not {term_key(t) for t in new["synonyms"]}.isdisjoint({term_key(t) for t in was.get("synonyms") or ()} - before)


def _waits(row: Mapping[str, Any]) -> bool:
    """대기 중인 새 용어의 후보가 아직 승인될 수 있는지. 출처 문서가 닫혔거나 뽑은 때 못 보던 사람이 볼 수 있게 됐으면 아님."""
    try:
        scope = CandidateScope.model_validate(json.loads(row["payload_json"]).get("scope"))
    except ValueError:  # 손상된 후보는 승인되지 않음
        return False
    return row["security_level"] is not None and still_for_the_same_people(row, scope)


async def _free_target(conn, made: Candidate) -> str:
    """넣을 대상 ID. 승인될 수 없는 옛 후보만 대기 중이면 그것을 사람이 반려할 때까지 두고 이름을 달리해 넣음(같은 대상의 대기는 하나)."""
    sql, args = render(PENDING_SQL, derivable=derivable_sql("d"), target_type=TARGET_TYPE, task_type=made.task_type, target=made.target_id)
    rows = await conn.fetch(sql, *args)
    if rows and (made.task_type == CONCEPT_TASK or any(map(_waits, rows))):
        raise Dropped("pending")
    if made.target_id not in {r["target_id"] for r in rows}:
        return made.target_id
    return f"{made.target_id[:TARGET_CHARS]} #{made.payload['source_version_id'][:8]}"


async def insert(conn, made: Candidate, dept_owner: str, retry_days: int) -> None:
    """넣지 않으면 `Dropped`."""
    rejected = [json.loads(r["payload_json"]) for r in await conn.fetch(REJECTED_SQL, made.task_type, made.target_id, retry_days)]
    if any(_again(made.payload, old) for old in rejected):
        raise Dropped("rejected_before")
    if await conn.fetchval(INSERT_SQL, made.task_type, TARGET_TYPE, await _free_target(conn, made), dept_owner, json.dumps(made.payload, ensure_ascii=False)) is None:
        raise Dropped("pending")

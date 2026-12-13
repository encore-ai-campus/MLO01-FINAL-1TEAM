"""원문 보기 `documents.view`(documents.md §6, 원문보기 구현계획).

현행 원문·이전 버전·`chunk_id` 의 조항 위치·협업 흐름도. 열람 판정은 `knowledge_engine.acl` 의 조각을 쓰고(문서 문),
이전 버전은 그 버전 머리말의 `allowed_depts` 도 통과해야 엽니다(5차 회신 2번). 판의 등급이 A 면 ADMIN 도(계약 4.14). 문서 문 SQL 에는 모두 `{where}` 가 있습니다.
"""
import asyncio
import re
import weakref
from collections.abc import Sequence
from datetime import date, datetime
from typing import NoReturn

from rag_api.audit import service as audit
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, is_unverified, version_badge
from rag_api.contracts.documents import DocumentResponse, Location, VersionItem, Workflow
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, denied_predicate, render, visible_set
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.rules.values import Rules
from rag_api.shared.config import Config
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.source_check import SECURITY_LEVELS
from rag_shared.version_header import split_header

AUDIT_CONCURRENCY = 4  # 동시에 쓰는 감사 줄 상한(DB 연결을 다 쓰지 않게)
DEFAULT_VERSION_HEAD_CHARS = 4096
HEAD_CHARS = DEFAULT_VERSION_HEAD_CHARS  # 판 목록에서 판마다 가져오는 본문 앞부분(버전 머리말). 이보다 긴 머리말은 읽을 수 없는 것으로 보고 그 판은 닫힘(ADMIN 도, `header_allows`)

# 현행 문서의 판 목록(검수 대기본 제외). `{where}` 는 acl_predicate(문서 문: 현행 + 활성 팩 + 열람 집합)
VERSIONS_SQL = """
SELECT d.title, d.doc_type, d.source_tier, d.dept_owner, d.security_level,
       lv.version_id, lv.doc_version, lv.effective_from, lv.effective_to,
       d.last_verified_at, v.created_at AS current_created_at,
       lv.version_id = d.current_version_id AS is_current, left(lv.raw_markdown, {head}) AS head
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN document_version lv ON lv.doc_id = d.doc_id AND lv.version_status IN ('active', 'archived')
WHERE {where} AND d.doc_id = {doc_id}
ORDER BY is_current DESC, lv.effective_from DESC, lv.doc_version DESC
"""

# 응답에 낼 현행 문서의 점검 기준(`unverified` 배지, 경계 계약 4.11): 확인 시각·현행 판 게시 시각·현행 판 머리말(장). `{where}` 는 acl_predicate
VERIFY_SQL = """
SELECT d.doc_id, d.doc_type, d.last_verified_at, v.created_at, left(v.raw_markdown, {head}) AS head
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
"""

# 고른 판의 원문과(있으면) 그 판의 조각. 문서 문을 다시 겸
BODY_SQL = """
SELECT lv.raw_markdown,
       coalesce(c.chunk_id, ch.chunk_id) AS chunk_id,
       coalesce(c.section_path, ch.section_path) AS section_path,
       coalesce(c.content, ch.content) AS content
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN document_version lv ON lv.doc_id = d.doc_id AND lv.version_id = {version_id}
                 LEFT JOIN chunk c ON c.version_id = lv.version_id AND c.chunk_id = {chunk_id}
                 LEFT JOIN chunk_history ch ON ch.version_id = lv.version_id AND ch.chunk_id = {chunk_id}
WHERE {where} AND d.doc_id = {doc_id}
"""

# 거부 판정: 있는데 볼 수 없는 문서의 존재 공개 여부·소관 부서, 감사의 등급(reason)과 요청한 판(있으면 via · doc_version).
# 본문·청크는 읽지 않음(존재 공개 안내와 같은 예외). 요청한 판이 없으면 asked_version 이 NULL(사용자가 넣은 판 이름은 감사에 안 씀)
DENIED_SQL = """
SELECT d.is_discoverable, d.dept_owner, dep.default_name AS dept_name, d.security_level,
       av.doc_version AS asked_version, av.version_id = v.version_id AS asked_current
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN department dep ON dep.dept_code = d.dept_owner
                 LEFT JOIN document_version av ON av.doc_id = d.doc_id AND av.doc_version = {doc_version}::varchar
                                              AND av.version_status IN ('active', 'archived')
WHERE {denied} AND d.doc_id = {doc_id}
"""

# 소속 밖 A급으로 현행 문서 문을 통과하지 못한 ADMIN의 직접 지목만 조회.
ADMIN_DENIED_SQL = """
SELECT lv.doc_version, lv.version_id = v.version_id AS is_current
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN document_version lv ON lv.doc_id = d.doc_id AND lv.version_status IN ('active', 'archived')
WHERE {current} AND d.doc_id = {doc_id} AND d.knowledge_pack = ANY({packs}::text[])
  AND d.security_level = 'A' AND NOT (d.allowed_depts && {own}::text[])
  AND lv.doc_version = coalesce({doc_version}::varchar, v.doc_version)
"""

CHUNK_ID = re.compile(r"([^:]{1,64})::([^:]{1,32})::c[0-9]{3,}")  # {doc_id}::{doc_version}::cNNN(약속서 00 5절)


_pending: set[asyncio.Task] = set()  # 감사 쓰기 작업의 참조(끝나면 빠짐). 작업이 도중에 치워지지 않게
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # 이벤트 루프마다 세마포어(시험은 루프를 여러 번 만듦)


def audit_later(pool, trace_id: str, actor, detail: dict, ip: str | None, action: str = "acl_denied") -> None:
    """감사(`acl_denied`, 성공한 원문 보기 `doc_view`)를 응답 경로 밖에서 씀. 있는데 못 보는 문서만 감사 INSERT 를 기다리면 응답 시간으로 문서가 있는지 드러남(검토).
    예외로 나가는 403·404 에도 걸려야 해서 BackgroundTasks 가 아니라 asyncio 작업. 쓰지 못해도 응답은 그대로(try_record).
    앱이 끝날 때는 lifespan 이 풀을 닫기 전에 drain 으로 남은 줄을 기다림(짧은 시간 상한).
    ponytail: 쌓이는 작업 수에 상한이 없고(동시 쓰기만 AUDIT_CONCURRENCY), 앞 요청이 감사를 띄웠는지가 다음 요청 시간에 조금
    (+0.04ms) 남음. 호출 한도(429)를 만들 때 같이 볼 것."""
    loop = asyncio.get_running_loop()

    async def write() -> None:
        if loop not in _slots:
            _slots[loop] = asyncio.Semaphore(AUDIT_CONCURRENCY)
        async with _slots[loop]:
            await audit.try_record(pool, trace_id, action, actor, None, detail, ip)
    task = loop.create_task(write())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """띄운 감사 쓰기를 모두 기다림(시험이 감사 줄을 읽기 전에)."""
    while running := [t for t in _pending if not t.done()]:
        await asyncio.gather(*running)


def locate(body: str, content: str) -> str:
    """조각 본문을 `body` 안에서 그대로 찾히는 글로. 합친 조각은 정제 스크립트가 `### 제N조` 줄을 버리고 문단을 `\\n\\n` 로 이어
    본문과 글자가 다름: 첫 문단 시작부터 마지막 문단 끝까지를 `body` 에서 잘라 냄. 잘라 낸 글에서 `#` 줄을 뺀 것이 조각 글과 같을 때만
    그 글을 씀(엉뚱한 구간을 거르는 검사). 못 정하면(첫 문단이 여러 곳·못 찾음·검사 실패) 조각 본문 그대로.
    ponytail: 마지막 문단은 첫 문단 뒤 처음 나온 곳이라 가운데 문단과 같은 글이면 검사에 걸려 조각 그대로로 물러남."""
    text = content.rstrip("\n")
    if text in body:
        return text
    paras = [p for p in text.split("\n\n") if p]
    if len(paras) < 2 or body.count(paras[0]) != 1:
        return content
    start = body.index(paras[0])
    end = body.find(paras[-1], start + len(paras[0]))
    cut = body[start:end + len(paras[-1])] if end >= 0 else None
    return cut if cut is not None and "\n".join(l for l in cut.split("\n") if not l.startswith("#")) == text else content


def not_found() -> ApiError:
    return ApiError(404, "NOT_FOUND", "문서를 찾을 수 없습니다.")


def parse_chunk_id(chunk_id: str) -> tuple[str, str]:
    """(doc_id, doc_version). 모양이 틀리면 422."""
    m = CHUNK_ID.fullmatch(chunk_id)
    if not m:
        raise ApiError(422, "VALIDATION_FAILED", "chunk_id: {doc_id}::{doc_version}::cNNN 모양이어야 합니다.")
    return m[1], m[2]


def is_stale(doc_type: str, last_verified_at: datetime | None, created_at: datetime, head: str, today: date, cfg: Config) -> bool:
    """낡은 문서인지(경계 계약 4.11). 기준 시각 = 확인 시각과 현행 판 게시 시각 중 늦은 쪽(없는 쪽은 뺌), 날짜로 비교.
    긴 주기는 현행 판 머리말의 `chapter_id` 가 설정한 장이고 공식 사규일 때만. 머리말이 없거나 장을 읽을 수 없으면 짧은 주기.
    ponytail: DB 의 TIMESTAMP 는 연결 시간대(한국)의 벽시계라 `.date()` 로 바로 봄."""
    basis = max(t for t in (last_verified_at, created_at) if t is not None).date()
    chapter = split_header(head)[0].get("chapter_id")
    return is_unverified(basis, doc_type == "official_policy" and chapter in cfg.long_interval_chapters, today, cfg)


async def stale_docs(pool, where, doc_ids: list[str], today: date, cfg: Config) -> set[str]:
    """`doc_ids` 중 낡은 현행 문서(응답에 나갈 문서만 기본 키로 한 번에 읽음)."""
    if not doc_ids:
        return set()
    sql, args = render(VERIFY_SQL, where=where, doc_ids=doc_ids, head=HEAD_CHARS)
    return {r["doc_id"] for r in await pool.fetch(sql, *args)
            if is_stale(r["doc_type"], r["last_verified_at"], r["created_at"], r["head"], today, cfg)}


def version_level(meta: dict, doc_level: str) -> str:
    """그 판의 등급: 머리말 값, 읽었는데 없거나 A~D 밖이면 지금 문서의 등급(`doc_level`, 계약 1.2·4.14)."""
    level = meta.get("security_level")
    return level if level in SECURITY_LEVELS else doc_level


def header_allows(head: str, depts: list[str] | None, own_depts: Sequence[str] = (), doc_level: str = "",
                  meta: dict | None = None) -> bool:
    """이전 버전의 머리말 `allowed_depts` 가 열람 집합과 겹치는지.
    머리말이 없거나 읽을 수 없으면(없음·4,096자에 잘림·YAML 오류·맵이 아님·빈 머리말) 그 판의 등급을 몰라 누구에게나 닫힘(ADMIN 포함, 백엔드 결정 2026-12-01).
    `depts` None 은 전체(ADMIN)지만 그 판의 등급이 A 면 ADMIN 도 자기 부서(`own_depts`)가 머리말 `allowed_depts` 에 있어야 함(14차 회신 2절 1번, 계약 4.14).
    읽었는데 머리말에 등급이 없는(적기 전에 쓴) 판은 지금 문서의 등급(`doc_level`)으로 판정.
    `meta` 는 같은 `head` 를 이미 읽은 `split_header(head)[0]`(주면 다시 읽지 않음)."""
    meta = split_header(head)[0] if meta is None else meta
    if not meta:
        return False
    if depts is None and version_level(meta, doc_level) != "A":
        return True
    allowed = meta.get("allowed_depts")
    return (isinstance(allowed, list) and all(isinstance(a, str) for a in allowed)
            and bool(set(allowed) & set(own_depts if depts is None else depts)))


def denial_detail(ctx: AuthContext, doc_id: str, via: str, reason: str, trace_id: str, doc_version: str | None = None) -> dict:
    """`acl_denied` 감사의 detail(audit.md:26, 16차 회신 Doc 1 #1): 경로 · 이유 · 요청자 역할(소문자, 없으면 null), 지난 판이면 그 판.
    reason: `grade_a_denied`(막은 쪽이 A급: 문서 문 거부 · 골라 묻기는 현행 문서 등급, 지난 판 머리말 거부는 그 판 머리말 등급 —
    머리말에 등급이 없거나 A~D 밖이면 현행 문서 등급, `version_level`) ·
    `dept_forbidden`(열람 범위 밖) · `header_unreadable`(머리말을 읽을 수 없는 지난 판)."""
    detail = {"doc_id": doc_id, "trace_id": trace_id, "actor_role": ctx.role.lower() if ctx.role else None,
              "reason": reason, "via": via}
    if doc_version is not None:
        detail["doc_version"] = doc_version
    return detail


def _audit_denial(pool, ctx: AuthContext, doc_id: str, doc_version: str | None, reason: str, trace_id: str,
                  ip: str | None) -> None:
    via = "direct_view" if doc_version is None else "archive_view"
    audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, via, reason, trace_id, doc_version), ip)


async def _deny(pool, ctx: AuthContext, departments: dict[str, str], rules: Rules, doc_id: str, doc_version: str | None, trace_id: str,
                ip: str | None, today: date) -> NoReturn:
    """문서 문에서 걸림(설계 §2.3). 있는데 볼 수 없는 문서면 감사 ACL_DENIED 한 줄, 존재 공개 ∧ ACTIVE 계정이면 403, 아니면 404.
    없는 문서·현행이 아닌 문서·활성 팩 밖 문서는 감사 없이 404(거짓 기록 금지). 어느 경우든 같은 404 본문."""
    packs = active_packs(ctx, True)
    denied = denied_predicate(ctx, packs, today)  # ACTIVE ADMIN 은 None
    if denied is None:
        own = [d for d in (ctx.dept_code, *ctx.extra_depts) if d]
        sql, args = render(ADMIN_DENIED_SQL, current=current_predicate(today), doc_id=doc_id, packs=packs, own=own,
                           doc_version=doc_version)
        target = await pool.fetchrow(sql, *args)
        if target is not None:
            _audit_denial(pool, ctx, doc_id, None if target["is_current"] else target["doc_version"], "grade_a_denied",
                          trace_id, ip)
        raise not_found()

    sql, args = render(DENIED_SQL, denied=denied, doc_id=doc_id, doc_version=doc_version)
    row = await pool.fetchrow(sql, *args)
    if row is None:
        raise not_found()
    archived = row["asked_version"] is not None and not row["asked_current"]
    _audit_denial(pool, ctx, doc_id, row["asked_version"] if archived else None,
                  "grade_a_denied" if row["security_level"] == "A" else "dept_forbidden", trace_id, ip)
    if ctx.principal_type == "user" and ctx.status == "ACTIVE" and row["is_discoverable"]:
        name = departments.get(row["dept_owner"], row["dept_name"])
        raise ApiError(403, "ACL_DENIED", "열람 권한이 없는 문서입니다.",
                       {"dept_owner": row["dept_owner"], "dept_name": name, "text": rules.cooperation_request.format(dept_name=name)})
    raise not_found()


async def view(engine: KnowledgeEngine, pool, departments: dict[str, str], rules: Rules, doc_id: str, doc_version: str | None,
               chunk_id: str | None, ctx: AuthContext, trace_id: str, *, ip: str | None, today: date | None = None
               ) -> DocumentResponse:
    if chunk_id:  # 두 값을 따로 검사: 다른 문서·다른 판의 chunk_id 가 끼어들지 못하게
        chunk_doc, chunk_tag = parse_chunk_id(chunk_id)
        if chunk_doc != doc_id:
            raise ApiError(422, "VALIDATION_FAILED", "chunk_id: 경로의 doc_id 와 다른 문서의 조각입니다.")
        if doc_version is not None and doc_version != chunk_tag:
            raise ApiError(422, "VALIDATION_FAILED", "chunk_id: doc_version 과 다른 버전의 청크입니다.")
        doc_version = chunk_tag

    today = today or today_kst()  # 현행 판 조건·배지가 같은 "오늘"을 씀(요청마다 한 번)
    where = acl_predicate(ctx, active_packs(ctx, True), today)  # 벤치마크 팩 문서도 원문은 엶(계획 2절)
    sql, args = render(VERSIONS_SQL, where=where, doc_id=doc_id, head=HEAD_CHARS)
    rows = await pool.fetch(sql, *args)
    if not rows:
        await _deny(pool, ctx, departments, rules, doc_id, doc_version, trace_id, ip, today)

    depts = visible_set(ctx)
    own = [x for x in (ctx.dept_code, *ctx.extra_depts) if x]
    openable = [r for r in rows if r["is_current"] or header_allows(r["head"], depts, own, r["security_level"])]  # 문서 문 + 이전 버전 머리말
    wanted = next((r for r in rows if (r["is_current"] if doc_version is None else r["doc_version"] == doc_version)), None)
    if wanted is None:
        raise not_found()
    if wanted not in openable:  # 있는 판인데 머리말이 막음(머리말이 없거나 읽을 수 없으면 ADMIN 도)
        meta = split_header(wanted["head"])[0]
        reason = ("header_unreadable" if not meta else
                  "grade_a_denied" if version_level(meta, wanted["security_level"]) == "A" else "dept_forbidden")
        _audit_denial(pool, ctx, doc_id, wanted["doc_version"], reason, trace_id, ip)
        raise not_found()

    sql, args = render(BODY_SQL, where=where, doc_id=doc_id, version_id=wanted["version_id"], chunk_id=chunk_id)
    body_row = await pool.fetchrow(sql, *args)
    if body_row is None:  # 판 목록을 읽은 뒤 바뀜
        raise not_found()

    body = split_header(body_row["raw_markdown"])[1]
    location = None
    if chunk_id:
        found = body_row["chunk_id"] is not None
        location = Location(chunk_id=chunk_id, found=found, section_path=body_row["section_path"],
                            text=locate(body, body_row["content"]) if found else None)

    is_current = wanted["is_current"]
    badge = "previous"  # 이전 판은 배지가 이것 하나
    if is_current:
        badge = version_badge(wanted["effective_from"], today, stale=is_stale(
            wanted["doc_type"], wanted["last_verified_at"], wanted["current_created_at"], wanted["head"], today, engine.cfg))

    workflow = None
    if is_current:  # 흐름도는 문서의 현행 그래프라 현행 판을 볼 때만
        graph = await engine.procedure_graph([doc_id], ctx, today=today)
        workflow = Workflow.model_validate(graph[0].meta) if graph else None

    owner: str = wanted["dept_owner"]
    response = DocumentResponse(
        doc_id=doc_id, title=wanted["title"], doc_type=wanted["doc_type"], source_tier=wanted["source_tier"],
        dept_owner=owner, dept_name=departments.get(owner, owner),
        version_id=wanted["version_id"], doc_version=wanted["doc_version"], effective_from=wanted["effective_from"],
        effective_to=wanted["effective_to"], is_current=is_current, version_badge=badge,
        body=body, location=location,
        versions=[VersionItem(version_id=r["version_id"], doc_version=r["doc_version"], effective_from=r["effective_from"],
                              effective_to=r["effective_to"], is_current=r["is_current"]) for r in openable],
        workflow=workflow, trace_id=trace_id)
    level = wanted["security_level"] if is_current else version_level(split_header(wanted["head"])[0], wanted["security_level"])
    audit_later(pool, trace_id, ctx.user_id, {
        "doc_id": doc_id, "version_id": str(response.version_id), "doc_version": response.doc_version,
        "security_level": level, "via": "current" if is_current else "archive", "trace_id": trace_id,
    }, ip, action="doc_view")
    return response

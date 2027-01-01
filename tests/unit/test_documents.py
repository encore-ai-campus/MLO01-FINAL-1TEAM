"""원문 보기(원문보기 구현계획 6절 DB 없이). 가짜 풀·가짜 엔진으로 입력 확인·머리말 판정·403/404 가르기·감사·응답 조립.
DB 와 함께인 열람 표·감사 줄은 tests/integration/test_api_documents.py."""
import asyncio
import dataclasses
import json
import logging
import signal
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import pytest
from asgi_client import request
from fastapi import Request

from readers import default_reader, sees
from rag_api.audit import later
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents import service
from rag_api.documents.service import parse_chunk_id
from rag_api.knowledge_engine.conflict_priority import Pair, Side
from rag_api.knowledge_engine.types import GraphItem
from rag_api import main
from rag_api.main import create_app
from rag_api.shared.config import Config
from rag_api.settings.display import DisplaySettings
from rag_api.search.archive import body_start
from rag_shared.policy.document_view import EVERY_DEPT, Group, Viewer, can_view_version
from rag_shared.policy_settings import DEFAULTS
from rag_shared.version_header import header_or_empty, split_header

NOW = datetime(2026, 11, 23, tzinfo=UTC)
TODAY = date(2026, 11, 23)
DEPTS = {"FIN": "재무·회계·세무", "HR": "인사·노무", "COMMON": "전사 공통"}
DISPLAY = DisplaySettings(DEPTS, DEFAULTS["document_review_cycle"], DEFAULTS["answer_evidence"], DEFAULTS["answer_texts"], DEFAULTS["search_tuning"])
UID = uuid.UUID(int=7)


def ctx(principal="user", status="ACTIVE", dept="FIN", role="EMPLOYEE", extra=()):
    return AuthContext(principal_type=principal, user_id=UID if principal == "user" else None,
                       status=status if principal == "user" else None, dept_code=dept if principal == "user" else None,
                       role=role if principal == "user" else None, extra_depts=list(extra), active_pack="it_service", snapshot_at=NOW)


ANON, FIN, ADMIN = ctx("anonymous"), ctx(), ctx(role="ADMIN")
HEAD = "---\ndoc_id: D\nallowed_depts: [{}]\n---\n# 제목\n"


def version(tag, current=False, allowed="ALL_EMP", eff=date(2026, 1, 1), eff_to=None, head=None, level="C"):
    return {"title": "문서 제목", "doc_type": "official_policy", "source_tier": 1, "dept_owner": "FIN", "security_level": level,
            "version_id": uuid.uuid5(uuid.NAMESPACE_URL, tag), "doc_version": tag, "effective_from": eff, "effective_to": eff_to,
            "is_current": current, "head": HEAD.format(allowed) if head is None else head,
            # 점검 기준(낡은 문서 배지): 회사가 올린 문서. 오늘(TODAY)보다 6개월 안이라 낡지 않음
            "last_verified_at": None, "source_intake_id": 1, "current_created_at": datetime(2026, 11, 1)}


class Pool:
    """판 목록·본문·거부 조회 결과를 공급하고 감사 INSERT 를 모읍니다."""
    def __init__(self, versions=(), bodies=None, denied=None, chunk=None, audit_fail=False):
        self.versions, self.bodies, self.denied, self.chunk = list(versions), bodies or {}, denied, chunk
        self.audit, self.audit_fail, self.sqls, self.args = [], audit_fail, [], []

    async def fetch(self, sql, *args):
        self.sqls.append(sql)
        self.args.append(args)
        if "FROM knowledge_assertion ka JOIN law_reference" in sql:  # 본문이 가리키는 법령
            return []
        assert "FROM document d" in sql and "{" not in sql  # 문서를 읽는 SQL 은 모두 조각이 채워진 채로
        return self.versions

    async def fetchrow(self, sql, *args):
        self.sqls.append(sql)
        self.args.append(args)
        if "is_discoverable" in sql:
            return self.denied
        version_id = args[-2]  # 값은 where 의 값들, doc_id, version_id, chunk_id 순
        return self.bodies.get(version_id) and {**self.bodies[version_id], **(self.chunk or {"chunk_id": None, "section_path": None, "content": None})}

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self, **_):
        yield

    async def execute(self, sql):
        assert sql.startswith("SET LOCAL statement_timeout")

    async def fetchval(self, sql, *args):
        if self.audit_fail:
            raise ConnectionError("감사 DB 없음")
        self.audit.append(args)
        return uuid.uuid4()


class Engine:
    def __init__(self, graph=None):
        self.graph, self.calls, self.todays, self.cfg = graph, [], [], Config(database_url="x")

    async def procedure_graph(self, query, ctx, *, today):
        doc_ids = list(query.doc_ids)
        self.calls.append(doc_ids)
        self.todays.append(today)
        return [GraphItem(doc_ids[0], self.graph)] if self.graph else []


def body_for(*versions, text="본문"):
    return {v["version_id"]: {"raw_markdown": HEAD.format("ALL_EMP") + text} for v in versions}


def view(pool, c=FIN, doc_id="D", doc_version=None, chunk_id=None, engine=None, **kw):
    async def go():
        try:
            return await service.view(engine or Engine(), pool, DISPLAY, doc_id, doc_version, chunk_id, default_reader(c), "doc-test",
                                      ip="10.0.0.1", today=TODAY, **kw)
        finally:
            await later.drain()  # 감사는 응답 뒤에 써짐: 끝까지 기다린 뒤 줄을 봄
    return asyncio.run(go())


def error(pool, **kw) -> ApiError:
    with pytest.raises(ApiError) as e:
        view(pool, **kw)
    return e.value


# --- 입력 모양 ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("chunk_id, expected", [
    ("T-DOC-008::v1.1::c004", ("T-DOC-008", "v1.1")), ("D::v1.0::c001", ("D", "v1.0")), ("D::v1.0::c1000", ("D", "v1.0")),
    ("D::2026-Q4::c010", ("D", "2026-Q4"))])
def test_parse_chunk_id(chunk_id, expected):
    assert parse_chunk_id(chunk_id) == expected


@pytest.mark.parametrize("chunk_id", ["D", "D::v1.0", "D::v1.0::c01", "D::v1.0::001", "D::v1.0::c001::x", "::v1.0::c001", "D::::c001",
                                      "D::v1.0::cabc", "D:v1.0:c001", " D::v1.0::c001", "D::v1.0::c001\n", "D::v1.0::c００１",
                                      "A:B::v1.0::c001", "D::" + "v" * 33 + "::c001", "D" * 65 + "::v1.0::c001"])
def test_bad_chunk_id_is_422_before_any_db_read(chunk_id):
    pool = Pool()
    e = error(pool, chunk_id=chunk_id)
    assert (e.http_status, e.code) == (422, "VALIDATION_FAILED") and pool.sqls == []


@pytest.mark.parametrize("chunk_id", ["A:B::v1.0::c001", "D::v:1::c001", "D:::v1.0::c001", "D::v1.0:::c001"])
def test_colon_inside_doc_id_or_doc_version_is_ambiguous_and_rejected(chunk_id):
    """`::` 로 나누는 ID 라 doc_id·doc_version 안의 콜론은 어디서 끊을지 모호함 → 모양 오류."""
    with pytest.raises(ApiError) as e:
        parse_chunk_id(chunk_id)
    assert (e.value.http_status, e.value.code) == (422, "VALIDATION_FAILED")
    pool = Pool()
    assert error(pool, doc_id=chunk_id.split("::")[0], chunk_id=chunk_id).http_status == 422 and pool.sqls == []


def test_chunk_id_must_match_path_doc_and_doc_version_separately():
    pool = Pool()
    e = error(pool, doc_id="D", chunk_id="OTHER::v1.0::c001")  # 다른 문서의 조각
    assert (e.http_status, e.code) == (422, "VALIDATION_FAILED") and "doc_id" in e.message
    e = error(pool, doc_id="D", doc_version="v2.0", chunk_id="D::v1.0::c001")  # 다른 판의 조각
    assert (e.http_status, e.code) == (422, "VALIDATION_FAILED") and "doc_version" in e.message
    assert pool.sqls == []  # 둘 다 DB 를 읽기 전에


# --- 머리말 ------------------------------------------------------------------------------------------------

def test_split_header():
    raw = "---\ndoc_id: D\nallowed_depts: [HR, FIN]\neffective_from: 2026-12-01\nsource_url: null\n---\n# 제목\n\n본문\n"
    meta, body = split_header(raw)
    assert meta["allowed_depts"] == ["HR", "FIN"] and meta["source_url"] is None and body == "# 제목\n\n본문\n"  # 본문은 그대로
    assert split_header(raw.replace("\n", "\r\n"))[0]["allowed_depts"] == ["HR", "FIN"]
    assert split_header("# 머리말 없음\n본문") == ({}, "# 머리말 없음\n본문")
    assert split_header("-") == ({}, "-")
    assert split_header("---\nallowed_depts: [HR]\n# 닫히지 않음") == ({}, "---\nallowed_depts: [HR]\n# 닫히지 않음")
    assert split_header("---\na: [\n---\n본문") == ({}, "본문")  # YAML 오류: 머리말은 못 읽어도 뗌
    assert split_header("---\n- a\n- b\n---\n본문") == ({}, "본문")  # 맵이 아님
    assert split_header("본문\n---\nallowed_depts: [HR]\n---\n") == ({}, "본문\n---\nallowed_depts: [HR]\n---\n")  # 맨 앞이 아니면 머리말 아님
    assert split_header(HEAD.format("ALL_EMP") + "---\nx: 1\n---\n")[1] == "# 제목\n---\nx: 1\n---\n"  # 첫 머리말만 뗌


def header_allows(head: str, depts, grade_a, doc_level: str = "") -> bool:
    return can_view_version(sees(None if depts is None else tuple(depts), tuple(grade_a)), header_or_empty(head), doc_level)


@pytest.mark.parametrize("head, depts, allowed", [
    (HEAD.format("ALL_EMP"), ["PUBLIC", "ALL_EMP", "FIN"], True),
    (HEAD.format("HR"), ["PUBLIC", "ALL_EMP", "FIN"], False),
    (HEAD.format("HR, FIN"), ["PUBLIC", "ALL_EMP", "FIN"], True),
    (HEAD.format("PUBLIC"), ["PUBLIC"], True),
    (HEAD.format("ALL_EMP"), ["PUBLIC"], False),
    ("---\nallowed_depts: ALL_EMP\n---\n", None, False),                # 목록이 아니면 ADMIN 도
    (HEAD.format("HR"), None, True),                                  # ADMIN 은 (A급이 아니면) 머리말을 보지 않음
    ("-", None, False),                                               # 머리말이 아예 없는 판: ADMIN 도 닫힘(그 판의 등급을 모름)
    ("-", ["PUBLIC", "ALL_EMP"], False),                              # 머리말 없음 → 닫힘
    ("", ["PUBLIC"], False),
    ("---\ndoc_id: D\n---\n", ["PUBLIC", "ALL_EMP"], False),          # allowed_depts 없음
    ("---\nallowed_depts: ALL_EMP\n---\n", ["ALL_EMP"], False),       # 목록이 아님
    ("---\nallowed_depts: []\n---\n", ["ALL_EMP"], False),
    ("---\nallowed_depts: [ALL_EMP, 3]\n---\n", ["ALL_EMP"], False),  # 문자열이 아닌 값 섞임
    ("---\nallowed_depts: [ALL_EMP]\n", ["ALL_EMP"], False),          # 머리말이 닫히지 않음(4,096자에 잘린 경우도)
    ("---\nallowed_depts: [\n---\n", ["ALL_EMP"], False),             # YAML 오류
])
def test_header_allows(head, depts, allowed):
    assert header_allows(head, depts, ()) is allowed


A_HEAD = "---\ndoc_id: D\nallowed_depts: [{}]\nsecurity_level: A\n---\n# 제목\n"


@pytest.mark.parametrize("head, own, doc_level, allowed", [
    (A_HEAD.format("FIN"), ["FIN"], "C", True),                        # 판 등급 A: 자기 부서가 머리말 허용 부서에 있음
    (A_HEAD.format("HR"), ["FIN"], "C", False),                        # 없음 → ADMIN 도 막힘(지금 문서 등급이 낮아도)
    (A_HEAD.format("HR, FIN"), ["LGL", "FIN"], "C", True),            # 겸직 부서도
    (A_HEAD.format("ALL_EMP"), ["FIN"], "C", False),                   # A급은 전사 값으로 열리지 않음
    (A_HEAD.format("FIN"), [], "C", False),                            # 소속이 없으면 닫힘
    ("---\ndoc_id: D\nsecurity_level: A\n---\n", ["FIN"], "C", False),  # A급인데 허용 부서를 읽을 수 없음
    (HEAD.format("HR"), ["FIN"], "A", False),                          # 머리말에 등급 없음 → 지금 문서의 등급(A)으로
    (HEAD.format("FIN"), ["FIN"], "A", True),
    (HEAD.format("HR"), ["FIN"], "B", True),                           # 지금 문서가 A 가 아니면 ADMIN 통과 그대로
    (HEAD.format("HR"), ["FIN"], "", True),
    ("---\ndoc_id: D\nsecurity_level: Z\nallowed_depts: [HR]\n---\n", ["FIN"], "A", False),  # 알 수 없는 값은 없는 것으로(지금 문서 등급)
    ("---\ndoc_id: D\nsecurity_level: B\nallowed_depts: [HR]\n---\n", ["FIN"], "A", True),  # 판 등급이 B 면 지금 문서가 A 라도 판 기준
])
def test_header_allows_admin_for_a_grade_version(head, own, doc_level, allowed):
    """판 머리말의 등급이 A 면 ADMIN 도 자기 부서가 그 판 머리말의 allowed_depts 에 있어야 열림(14차 회신 2절 1번, 계약 4.14)."""
    assert header_allows(head, None, own, doc_level) is allowed


LONG_A_HEAD = "---\ndoc_id: D\nallowed_depts: [HR]\nsecurity_level: A\nreview_reason: " + "x" * 4300 + "\n---\n# 제목\n"


@pytest.mark.parametrize("head", [
    LONG_A_HEAD[:service.HEAD_CHARS],                                   # 4,096자에 잘려 닫는 줄이 없음(A급 판)
    "---\ndoc_id: D\nsecurity_level: A\nallowed_depts: [FIN\n---\n본문",  # YAML 오류
    "---\n- security_level\n- A\n---\n본문",                         # 맵이 아님
    "---\n---\n본문",                                                  # 빈 머리말
    "본문만 있음",                                                       # 머리말이 아예 없음
])
@pytest.mark.parametrize("doc_level", ["A", "C", ""])
def test_unreadable_header_closes_even_for_admin_whatever_the_current_level(head, doc_level):
    """머리말이 있는데 못 읽으면 그 판의 등급을 몰라 닫힘: 지금 문서가 C급으로 내려와도 A급이던 판이 ADMIN 에게 열리지 않음."""
    assert len(LONG_A_HEAD) > service.HEAD_CHARS
    assert header_allows(head, None, ("FIN", "HR"), doc_level) is False
    assert header_allows(head, ["PUBLIC", "ALL_EMP", "HR"], ("HR",), doc_level) is False


def test_long_a_grade_header_is_closed_to_admin_in_view_and_versions_list():
    """SQL 이 본문 앞 4,096자(`HEAD_CHARS`)만 가져오므로 긴 머리말은 잘려 읽을 수 없음 → 판 목록에서 빠지고 직접 열면 404 + 감사."""
    cur = version("v2.0", True, level="C")
    old = version("v1.0", head=LONG_A_HEAD[:service.HEAD_CHARS], level="C")
    pool = Pool([cur, old], body_for(cur, old))
    e = error(pool, c=ADMIN, doc_version="v1.0")
    assert (e.http_status, e.code) == (404, "NOT_FOUND") and [a[0] for a in pool.audit] == ["acl_denied"]
    assert [v.doc_version for v in view(Pool([cur, old], body_for(cur, old)), c=ADMIN).versions] == ["v2.0"]


def test_readable_header_without_level_uses_the_documents_level():
    """읽었는데 security_level 이 없거나 A~D 밖이면 지금 문서의 등급(계약 1.2·4.14): 옛 판이 문서 등급 A 면 막히고 아니면 열림."""
    for head in (HEAD.format("HR"), "---\ndoc_id: D\nsecurity_level: Z\nallowed_depts: [HR]\n---\n", "---\ndoc_id: D\nsecurity_level:\nallowed_depts: [HR]\n---\n"):
        assert header_allows(head, None, ("FIN",), "A") is False and header_allows(head, None, ("FIN",), "C") is True


def test_header_allows_a_grade_version_only_where_grade_a_opens():
    assert header_allows(A_HEAD.format("HR"), ["PUBLIC", "ALL_EMP", "HR"], ("HR",), "A") is True  # 부서 관리자
    assert header_allows(A_HEAD.format("HR"), ["PUBLIC", "ALL_EMP", "HR"], (), "C") is False  # 사원. 지금 문서가 C급이어도
    assert header_allows(A_HEAD.format("HR"), ["PUBLIC", "ALL_EMP", "FIN"], ("FIN",), "A") is False


# --- 열기: 현행·이전 버전·조항 위치·배지·흐름도 ------------------------------------------------------------------

def test_current_view_shape():
    cur, old = version("v2.0", True, eff=date(2026, 6, 1)), version("v1.0", allowed="HR", eff=date(2026, 1, 1), eff_to=date(2026, 5, 31))
    pool = Pool([cur, old], body_for(cur, old, text="현행 본문"))
    r = view(pool)
    assert (r.doc_id, r.title, r.doc_version, r.is_current, r.version_badge) == ("D", "문서 제목", "v2.0", True, None)
    assert r.dept_name == "재무·회계·세무" and r.body == "# 제목\n현행 본문"
    assert r.location is None and r.workflow is None and r.trace_id == "doc-test"
    assert [v.doc_version for v in r.versions] == ["v2.0"]  # FIN 은 HR 전용 옛 판을 못 엶: 선택기에도 없음
    assert "v1.0" not in r.model_dump_json()


def test_current_view_badge_unverified_scheduled_wins_and_previous_stays_previous():
    old_head = "---\nchapter_id: {}\nallowed_depts: [ALL_EMP]\n---\n# 제목\n"
    stale = {"current_created_at": datetime(2025, 11, 1)}  # 게시한 지 6개월이 넘음
    cur = {**version("v2.0", True), **stale}
    assert view(Pool([cur], body_for(cur))).version_badge == "unverified"
    cur = {**version("v2.0", True), **stale, "last_verified_at": datetime(2026, 11, 1)}  # 최근 확인
    assert view(Pool([cur], body_for(cur))).version_badge is None
    cur = {**version("v2.0", True, eff=date(2026, 12, 1)), **stale}  # 시행 예정이 앞섬
    assert view(Pool([cur], body_for(cur))).version_badge == "scheduled"
    cur = {**version("v2.0", True, head=old_head.format("ch01")), "current_created_at": datetime(2025, 12, 1)}  # 긴 주기(11개월 전)
    assert view(Pool([cur], body_for(cur))).version_badge is None
    cur = {**cur, "current_created_at": datetime(2025, 11, 1)}  # 13개월 전
    assert view(Pool([cur], body_for(cur))).version_badge == "unverified"
    cur, old = {**version("v2.0", True), **stale}, version("v1.0", eff_to=date(2026, 5, 31))
    assert view(Pool([cur, old], body_for(cur, old)), doc_version="v1.0").version_badge == "previous"  # 이전 판은 그대로


BROKEN = "---\ndoc_id: D\nchapter_id: ch01\nallowed_depts: [ALL_EMP, FIN]\neffective_from: 2026-13-45\n---\n"


@pytest.mark.parametrize("head", [BROKEN, "---\na: " + "[" * 3000 + "\n---\n"])
def test_a_broken_header_does_not_stop_the_view_and_its_past_version_stays_closed(head):
    cur, old = version("v2.0", True), version("v1.0", eff_to=date(2026, 5, 31), head=head)
    for who in (FIN, ADMIN):
        assert [v.doc_version for v in view(Pool([cur, old], body_for(cur, old)), c=who).versions] == ["v2.0"]  # 지난 판이 깨짐: 현행은 열림
        pool = Pool([cur, old], body_for(cur, old))
        e = error(pool, c=who, doc_version="v1.0")
        assert (e.http_status, pool.audit[0][0]) == (404, "acl_denied") and "header_unreadable" in str(pool.audit)
    now = version("v2.0", True, head=head)
    r = view(Pool([now], {now["version_id"]: {"raw_markdown": head + "# 제목\n현행 본문"}}))
    assert (r.body, r.version_badge) == ("# 제목\n현행 본문", None)


def test_one_today_goes_to_every_sql_and_the_graph_call():
    """현행 조건·배지가 같은 "오늘"을 씀: 판 목록·본문 SQL 의 값 자리와 흐름도 호출에 모두 넘김(경계 계약 4.1)."""
    cur = version("v2.0", True)
    pool, engine = Pool([cur], body_for(cur)), Engine()
    view(pool, engine=engine)
    assert pool.args and all(TODAY in a for a in pool.args) and engine.todays == [TODAY]
    pool = Pool(denied=denied())  # 거부 판정 SQL 도 같은 오늘
    error(pool, c=ctx(dept="LGL"), doc_id="HR-1")
    assert len(pool.args) == 2 and all(TODAY in a for a in pool.args)


def test_older_version_opens_with_badge_and_header_check_per_requester():
    cur, old = version("v2.0", True), version("v1.0", allowed="HR", eff_to=date(2026, 5, 31))
    pool = Pool([cur, old], body_for(cur, old))
    e = error(pool, doc_version="v1.0")  # FIN: 머리말 HR 만
    assert (e.http_status, e.code) == (404, "NOT_FOUND")
    assert [a[0] for a in pool.audit] == ["acl_denied"]  # 있는 판을 못 엶 → 감사
    assert pool.audit[0][1:] == (UID, None, '{"doc_id": "D", "trace_id": "doc-test", "actor_role": "employee", "reason": '
                                 '"dept_forbidden", "via": "archive_view", "doc_version": "v1.0"}', "10.0.0.1")
    r = view(Pool([cur, old], body_for(cur, old)), c=ctx(dept="HR"), doc_version="v1.0")
    assert (r.is_current, r.version_badge, r.workflow) == (False, "previous", None)
    assert [v.doc_version for v in r.versions] == ["v2.0", "v1.0"] and r.effective_to == date(2026, 5, 31)
    assert error(Pool([cur, old], body_for(cur, old)), c=ADMIN, doc_version="v1.0").http_status == 404  # ADMIN(FIN) 도 HR 전용 옛 판은 못 엶(12-31 사용자)
    assert view(Pool([cur, old], body_for(cur, old)), c=ctx(role="ADMIN", dept="HR"), doc_version="v1.0").doc_version == "v1.0"
    assert view(Pool([cur, old], body_for(cur, old)), c=ctx(role="COMPANY_ADMIN", dept="FIN"), doc_version="v1.0").doc_version == "v1.0"


def test_admin_cannot_open_a_grade_old_version_by_default_while_dept_manager_can():
    """판 머리말 등급 A: 기본 ADMIN 은 자기 부서 A급 옛 판도 못 엶(404 + 감사). 부서 관리자 · 전사 관리자는 자기 부서 A급 옛 판을 엶."""
    cur = version("v2.0", True, level="B")
    old = version("v1.0", head=A_HEAD.format("HR"), eff_to=date(2026, 5, 31), level="B")
    for who_ctx in (ADMIN, ctx(role="ADMIN", dept="HR"), ctx(role="EMPLOYEE", dept="HR")):
        pool = Pool([cur, old], body_for(cur, old))
        e = error(pool, c=who_ctx, doc_version="v1.0")
        assert (e.http_status, e.code) == (404, "NOT_FOUND") and [a[0] for a in pool.audit] == ["acl_denied"]
        assert json.loads(pool.audit[0][3]) == {"doc_id": "D", "doc_version": "v1.0", "trace_id": "doc-test",
                                                "actor_role": who_ctx.role.lower(), "reason": "grade_a_denied", "via": "archive_view"}
        listed = view(Pool([cur, old], body_for(cur, old)), c=who_ctx)  # 열 수 없는 판은 판 목록에서도 빠짐
        assert [v.doc_version for v in listed.versions] == ["v2.0"]
    assert view(Pool([cur, old], body_for(cur, old)), c=ctx(role="DEPT_MANAGER", dept="HR"), doc_version="v1.0").doc_version == "v1.0"
    assert view(Pool([cur, old], body_for(cur, old)), c=ctx(role="COMPANY_ADMIN", dept="FIN"), doc_version="v1.0").doc_version == "v1.0"
    old_no_level = version("v0.9", head=HEAD.format("HR"), level="A")  # 머리말에 등급 없음 → 지금 문서 등급
    cur_a = version("v2.0", True, level="A", allowed="FIN")
    assert error(Pool([cur_a, old_no_level], body_for(cur_a, old_no_level)), c=ADMIN, doc_version="v0.9").http_status == 404


def test_scheduled_badge_only_for_current_with_future_effective_date():
    cur = version("v2.0", True, eff=date(2026, 12, 1))
    r = view(Pool([cur], body_for(cur)))
    assert r.version_badge == "scheduled"
    cur = version("v2.0", True, eff=TODAY)  # 오늘 시행은 예정 아님
    assert view(Pool([cur], body_for(cur))).version_badge is None


def test_previous_badge_even_if_old_version_has_future_date():
    cur, old = version("v2.0", True), version("v1.0", eff=date(2099, 1, 1))
    assert view(Pool([cur, old], body_for(cur, old)), doc_version="v1.0").version_badge == "previous"


def test_unknown_or_unlisted_version_is_404_without_audit():
    cur = version("v2.0", True)
    pool = Pool([cur], body_for(cur))
    for tag in ("v9.9", "v2.0 ", "V2.0"):
        assert error(pool, doc_version=tag).code == "NOT_FOUND"
    assert error(pool, doc_version="v9.9", chunk_id="D::v9.9::c001").code == "NOT_FOUND"
    assert pool.audit == []


def test_chunk_id_picks_version_and_reports_location():
    cur, old = version("v2.0", True), version("v1.0")
    chunk = {"chunk_id": "D::v1.0::c002", "section_path": "제1장 > 제2조", "content": "옛 조항 본문"}
    r = view(Pool([cur, old], body_for(cur, old), chunk=chunk), chunk_id="D::v1.0::c002")  # doc_version 없이: chunk_id 의 판
    assert (r.doc_version, r.is_current, r.version_badge) == ("v1.0", False, "previous")
    assert r.location.model_dump() == {"chunk_id": "D::v1.0::c002", "found": True, "section_path": "제1장 > 제2조", "text": "옛 조항 본문"}
    r = view(Pool([cur, old], body_for(cur, old), chunk=chunk), doc_version="v1.0", chunk_id="D::v1.0::c002")  # 같으면 됨
    assert r.doc_version == "v1.0" and r.location.found


def test_pruned_chunk_is_not_found_location_but_version_opens():
    cur, old = version("v2.0", True), version("v1.0")
    r = view(Pool([cur, old], body_for(cur, old, text="정리된 판 본문")), chunk_id="D::v1.0::c001")  # 청크 행 없음
    assert r.location.model_dump() == {"chunk_id": "D::v1.0::c001", "found": False, "section_path": None, "text": None}
    assert r.body.endswith("정리된 판 본문") and r.doc_version == "v1.0"


def test_body_has_no_version_header():
    cur = version("v1.0", True)
    r = view(Pool([cur], {cur["version_id"]: {"raw_markdown": "---\ndoc_id: D\nallowed_depts: [HR]\nreview_reason: null\n---\n# 제목\n본문"}}))
    assert r.body == "# 제목\n본문" and "allowed_depts" not in r.model_dump_json()


def test_workflow_is_todays_graph_for_every_version():
    cur, old = version("v2.0", True), version("v1.0")
    graph = {"workflow_name": "시험 절차", "current_step": 2,
             "prev_steps": [{"step": 1, "doc_id": "P", "title": "앞", "dept_code": "FIN", "is_active": True, "source_doc_id": "D"}],
             "next_steps": [{"step": 3, "doc_id": "N", "title": "뒤", "dept_code": "FIN", "is_active": False, "source_doc_id": "D",
                             "required_form_id": "F"}],
             "conflicts": [Pair((Side("D", "문서", "COMMON", "C", ("ALL_EMP",)), Side("X", "상대", "HR", "C", ("ALL_EMP",))), ("제1조", "제2조"))]}
    engine = Engine(graph)
    r = view(Pool([cur, old], body_for(cur, old)), engine=engine)
    assert engine.calls == [["D"]] and r.workflow.workflow_name == "시험 절차" and r.workflow.next_steps[0].required_form_id == "F"
    assert r.workflow.prev_steps[0].required_form_id is None and [c.model_dump() for c in r.workflow.conflicts] == [
        {"source_doc_id": "D", "target_doc_id": "X", "target_title": "상대", "clause_pair": "제1조 ↔ 제2조",
         "priority_rule": "「상대」(인사·노무 소관)의 기준을 우선 적용합니다.", "priority_doc_id": "X"}]  # 답변의 카드와 같은 모양
    engine = Engine(graph)
    assert view(Pool([cur, old], body_for(cur, old)), engine=engine, doc_version="v1.0").workflow == r.workflow and engine.calls == [["D"]]
    assert view(Pool([cur], body_for(cur)), engine=Engine(None)).workflow is None  # 그래프 없는 문서


def test_versions_list_order_and_only_openable():
    cur = version("v3.0", True, eff=date(2026, 6, 1))
    rows = [cur, version("v2.0", allowed="ALL_EMP", eff=date(2026, 3, 1)), version("v1.5", allowed="HR", eff=date(2026, 2, 1)),
            version("v1.0", allowed="PUBLIC", eff=date(2025, 1, 1)), version("v0.1", head="-", eff=date(2024, 1, 1))]
    r = view(Pool(rows, body_for(cur)), c=FIN)
    assert [(v.doc_version, v.is_current) for v in r.versions] == [("v3.0", True), ("v2.0", False), ("v1.0", False)]  # HR 전용·머리말 없음은 빠짐
    r = view(Pool(rows, body_for(cur)), c=ADMIN)
    assert [v.doc_version for v in r.versions] == ["v3.0", "v2.0", "v1.0"]  # HR 전용 v1.5 · 머리말 없는 v0.1 은 ADMIN(FIN) 도 빠짐
    r = view(Pool(rows, body_for(cur)), c=ctx(role="COMPANY_ADMIN", dept="FIN"))
    assert [v.doc_version for v in r.versions] == ["v3.0", "v2.0", "v1.5", "v1.0", "v0.1"]


# --- 문서 문에서 걸림: 403 대 404, 감사 -------------------------------------------------------------------------

def denied(discoverable=True, level="B", asked=None, asked_current=None):
    """거부 판정 SQL 의 한 줄. asked · asked_current: 요청한 판(있을 때만, LEFT JOIN)."""
    return {"is_discoverable": discoverable, "dept_owner": "HR", "dept_name": "인사·노무", "security_level": level,
            "asked_version": asked, "asked_current": asked_current}


def test_discoverable_active_account_gets_403_with_cooperation_text_and_audit():
    pool = Pool(denied=denied())
    e = error(pool, doc_id="HR-1")
    assert (e.http_status, e.code, e.message) == (403, "ACL_DENIED", "열람 권한이 없는 문서입니다.")
    assert e.extra == {"dept_owner": "HR", "dept_name": "인사·노무",
                       "text": "[열람 권한 안내] 요청하신 내용과 관련된 문서는 인사·노무(HR) 소관 내부 한정 문서입니다. 열람이 필요한 경우 "
                               "표준 업무협조전(STD-OPS-021)을 통해 인사·노무 부서장에게 열람 협조를 요청해 주세요."}  # QA 기준서 3.2절
    assert pool.audit == [("acl_denied", UID, None, '{"doc_id": "HR-1", "trace_id": "doc-test", "actor_role": "employee", '
                                                     '"reason": "dept_forbidden", "via": "direct_view"}', "10.0.0.1")]


@pytest.mark.parametrize("who", [FIN, ADMIN], ids=["staff", "admin"])
@pytest.mark.parametrize("level, asked, asked_current, doc_version, via, reason", [
    ("A", None, None, None, "direct_view", "grade_a_denied"),          # A급 현행
    ("A", "v1.0", False, "v1.0", "archive_view", "grade_a_denied"),
    ("B", "v1.0", False, "v1.0", "archive_view", "dept_forbidden"),    # 볼 수 없는 문서의 있는 지난 판 지목
    ("B", "v2.0", True, "v2.0", "direct_view", "dept_forbidden"),     # 현행 판을 판 이름으로 지목
    ("B", None, None, "v9.9", "direct_view", "dept_forbidden"),       # 없는 판 지목: 넣은 판 이름을 감사에 쓰지 않음
])
def test_document_gate_denial_audit_has_via_reason_and_role(who, level, asked, asked_current, doc_version, via, reason):
    """시스템 관리자도 같은 길: 거부 조회 하나, 같은 기록."""
    pool = Pool(denied=denied(False, level, asked, asked_current))
    blocked, absent = (error(p, c=who, doc_id="HR-1", doc_version=doc_version) for p in (pool, Pool()))
    assert (blocked.http_status, blocked.code, blocked.message, blocked.extra) == (404, absent.code, absent.message, absent.extra)
    assert len(pool.sqls) == 2 and "av.doc_version" in pool.sqls[-1] and "raw_markdown" not in pool.sqls[-1]  # 요청한 판과 등급도 같은 거부 조회 하나로
    expected = {"doc_id": "HR-1", "trace_id": "doc-test", "actor_role": who.role.lower(), "reason": reason, "via": via}
    if via == "archive_view":
        expected["doc_version"] = asked
    (action, actor, target, detail, ip), = pool.audit
    assert (action, actor, json.loads(detail)) == ("acl_denied", UID, expected)


@pytest.mark.parametrize("c, head, reason", [
    (FIN, HEAD.format("HR"), "dept_forbidden"),     # 그 판 머리말의 열람 범위 밖
    (FIN, A_HEAD.format("HR"), "grade_a_denied"),   # 그 판이 A급
    (FIN, "-", "header_unreadable"),                 # 머리말 없음: 열람 범위를 알 수 없어 닫힘
    (ADMIN, "-", "header_unreadable"),               # ADMIN 에게도
])
def test_older_version_denial_audit_reason(c, head, reason):
    cur, old = version("v2.0", True), version("v1.0", head=head)
    pool = Pool([cur, old], body_for(cur, old))
    error(pool, c=c, doc_version="v1.0")
    (action, actor, target, detail, ip), = pool.audit
    assert json.loads(detail) == {"doc_id": "D", "trace_id": "doc-test", "actor_role": c.role.lower(), "reason": reason,
                                  "via": "archive_view", "doc_version": "v1.0"}


@pytest.mark.parametrize("head", ["-", BROKEN, "---\na: " + "[" * 3000 + "\n---\n"])
def test_whoever_sees_every_document_opens_a_past_version_with_an_unreadable_header(head):
    """머리말은 볼 수 있는지 확인하려고 읽음: 모든 문서를 보는 범위면 확인할 것이 없음. 역할의 이름이 아니라 범위로 정함."""
    cur, old = version("v2.0", True), version("v1.0", eff_to=date(2026, 5, 31), head=head)
    pool = Pool([cur, old], body_for(cur, old))
    seen = view(pool, c=ctx(role="COMPANY_ADMIN"), doc_version="v1.0")
    assert (seen.version_badge, [v.doc_version for v in seen.versions]) == ("previous", ["v2.0", "v1.0"])
    assert not [row for row in pool.audit if row[0] == "acl_denied"]
    every = Viewer((EVERY_DEPT,), None)
    assert [can_view_version(v, {}, "C") for v in (every, Viewer((EVERY_DEPT,), ("HR",)), Viewer((Group(("ALL_EMP", "HR"), None),), None))] == [True, False, False]


@pytest.mark.parametrize("head, past, now", [
    ("본문", False, True), ("---\ntitle: 옛\n---\n본문", False, True), ("---\nallowed_depts: ALL_EMP\nsecurity_level: C\n---\n본문", False, True),
    (BROKEN + "본문", False, False), ("---\nallowed_depts: [HR]\nsecurity_level: B\n---\n본문", True, True), ("---\nallowed_depts: [HR]\nsecurity_level: A\n---\n본문", False, False),
])
def test_the_archive_search_gives_nobody_a_past_version_whose_departments_are_unreadable(head, past, now):
    """예전에 A급이었을 수 있음(계약 4.14): 모든 문서를 보는 사람에게도. 현행 판은 문서의 지금 값으로 봄."""
    rows = [{"head": head, "security_level": "C", "is_current": current} for current in (False, True)]
    assert [body_start(row, Viewer((EVERY_DEPT,), None)) is not None for row in rows] == [past, now]


def test_department_label_of_active_pack_wins_in_403():
    e = error(Pool(denied=denied()), doc_id="HR-1")
    assert e.extra["dept_name"] == "인사·노무"
    e = asyncio.run(_deny_with({"HR": "인사 팀"}))
    assert e.extra["dept_name"] == "인사 팀" and "인사 팀 부서장에게" in e.extra["text"]


async def _deny_with(departments):
    with pytest.raises(ApiError) as e:
        await service._deny(service.Visit(Pool(denied=denied()), default_reader(FIN), dataclasses.replace(DISPLAY, departments=departments), "doc-test", None, TODAY), "HR-1", None)
    await later.drain()
    return e.value


@pytest.mark.parametrize("who", [ANON, ctx(status="PENDING"), ctx(status="REVISION_REQ"), ctx(status="REJECTED"), ctx("system")])
def test_not_active_requesters_get_404_even_if_discoverable_but_audit_is_kept(who):
    pool = Pool(denied=denied(True))
    e = error(pool, c=who, doc_id="HR-1")
    assert (e.http_status, e.code, e.message, e.extra) == (404, "NOT_FOUND", "문서를 찾을 수 없습니다.", {})
    (action, actor, target, detail, ip), = pool.audit
    assert (action, actor, target, ip) == ("acl_denied", who.user_id, None, "10.0.0.1")  # 비로그인은 actor None
    assert json.loads(detail) == {"doc_id": "HR-1", "trace_id": "doc-test", "reason": "dept_forbidden", "via": "direct_view",
                                  "actor_role": who.role.lower() if who.role else None}  # 역할이 없으면 null


def test_not_discoverable_is_404_same_body_as_missing_and_audited():
    hidden, missing = Pool(denied=denied(False)), Pool(denied=None)
    a, b = error(hidden, doc_id="HR-1"), error(missing, doc_id="HR-1")
    assert (a.http_status, a.code, a.message, a.extra) == (b.http_status, b.code, b.message, b.extra)  # 존재를 알 수 없음
    assert len(hidden.audit) == 1 and missing.audit == []  # 없는 문서는 거짓 기록이라 안 남김


def test_audit_failure_does_not_change_response(caplog):
    with caplog.at_level(logging.ERROR, logger="rag_shared.audit"):
        e = error(Pool(denied=denied(), audit_fail=True), doc_id="HR-1")
        e2 = error(Pool(denied=denied(False), audit_fail=True), doc_id="HR-1")
    assert (e.http_status, e2.http_status) == (403, 404)
    assert [(r.getMessage(), r.event, r.trace_id) for r in caplog.records] == [
        ("감사 로그를 쓰지 못함 action=acl_denied ConnectionError", "audit.write_failed", "doc-test")] * 2


def test_audit_detail_has_no_title_or_body():
    pool = Pool(denied=denied())
    error(pool, doc_id="HR-1")
    assert "제목" not in str(pool.audit) and "인사" not in str(pool.audit)


@pytest.mark.parametrize("level", ["A", "B", "C", "D"])
def test_successful_view_records_only_the_approved_doc_view_fields(level):
    cur, old = version("v2.0", current=True, level=level), version("v1.0", level=level, allowed="FIN")
    for tag, target, via in ((None, cur, "current"), ("v1.0", old, "archive")):
        pool = Pool([cur, old], body_for(cur, old))
        view(pool, c=ctx(role="DEPT_MANAGER"), doc_version=tag)
        assert len(pool.audit) == 1
        action, actor, subject, detail, ip = pool.audit[0]
        assert (action, actor, subject, ip) == ("doc_view", UID, None, "10.0.0.1")
        assert json.loads(detail) == {"doc_id": "D", "version_id": str(target["version_id"]),
                                      "doc_version": target["doc_version"], "security_level": level,
                                      "via": via, "other_dept": False, "trace_id": "doc-test"}


@pytest.mark.parametrize("doc_level, head, expected", [
    ("C", A_HEAD.format("ALL_EMP"), "A"),
    ("C", "---\ndoc_id: D\nallowed_depts: [ALL_EMP]\nsecurity_level: B\n---\n", "B"),
    ("A", "---\ndoc_id: D\nallowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n", "C"),
    ("B", HEAD.format("ALL_EMP"), "B"),      # 머리말에 등급 없음 → 문서 등급
    ("C", HEAD.format("ALL_EMP"), "C"),
    ("B", "---\ndoc_id: D\nallowed_depts: [ALL_EMP]\nsecurity_level: Z\n---\n", "B"),  # A~D 밖 → 문서 등급
    ("C", "-", "A"), ("C", BROKEN, "A"),     # 못 읽음(모든 문서를 보는 사람만 엶) → 예전 등급을 모르므로 A. 검수 화면과 같음
])
def test_doc_view_of_an_older_version_uses_that_versions_header_level(doc_level, head, expected):
    """이전 판의 doc_view 는 그 판 머리말의 등급으로 판정(documents.md §6, 계약 5.1·4.14). 현행 판은 문서의 지금 등급."""
    cur, old = version("v2.0", current=True, level=doc_level), version("v1.0", head=head, level=doc_level)
    pool = Pool([cur, old], body_for(cur, old))
    view(pool, c=ctx(role="COMPANY_ADMIN" if expected == "A" else "ADMIN", dept="ALL_EMP"), doc_version="v1.0")
    assert [json.loads(a[3])["security_level"] for a in pool.audit] == [expected]


def test_doc_view_of_the_current_version_ignores_its_header_level():
    cur = version("v2.0", current=True, level="C", head=A_HEAD.format("ALL_EMP"))
    pool = Pool([cur], body_for(cur))
    view(pool)
    assert [json.loads(a[3])["security_level"] for a in pool.audit] == ["C"]


def test_doc_view_audit_failure_does_not_change_response(caplog):
    cur = version("v1.0", current=True, level="B")
    with caplog.at_level(logging.ERROR, logger="rag_shared.audit"):
        res = view(Pool([cur], body_for(cur), audit_fail=True))
    assert res.doc_version == "v1.0"
    assert [(r.getMessage(), r.event, r.trace_id) for r in caplog.records] == [
        ("감사 로그를 쓰지 못함 action=doc_view ConnectionError", "audit.write_failed", "doc-test")]


# --- 감사를 응답 경로에서 뗌(응답 시간으로 문서가 있는지 드러나지 않게) ---------------------------------------------------

class SlowAuditPool(Pool):
    """감사 INSERT 가 끝나지 않음(release 되기 전까지)."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.release, self.started = None, 0

    async def fetchval(self, sql, *args):
        self.started += 1
        await self.release.wait()
        return await super().fetchval(sql, *args)


def test_responses_do_not_wait_for_the_audit_write_but_the_row_is_written_eventually():
    async def go(c, kind):
        pool = SlowAuditPool(denied=denied(True), versions=[] if kind == "doc" else [version("v2.0", True), version("v1.0", allowed="HR")])
        pool.release = asyncio.Event()
        if kind == "doc":  # 있는데 못 보는 문서(403)
            coro = service.view(Engine(), pool, DISPLAY, "HR-1", None, None, default_reader(c), "doc-test", ip="10.0.0.1", today=TODAY)
        else:              # 이전 판이 머리말에 막힘(404)
            coro = service.view(Engine(), pool, DISPLAY, "D", "v1.0", None, default_reader(c), "doc-test", ip="10.0.0.1", today=TODAY)
        with pytest.raises(ApiError) as e:
            await asyncio.wait_for(coro, 1)  # 감사가 끝나지 않아도 응답이 옴
        assert pool.audit == []
        await asyncio.sleep(0)
        assert pool.started == 1  # 쓰기는 이미 시작됨
        pool.release.set()
        await later.drain()
        return e.value, pool.audit
    for kind, status in (("doc", 403), ("version", 404)):
        err, rows = asyncio.run(go(FIN, kind))
        assert err.http_status == status and [r[0] for r in rows] == ["acl_denied"], kind


@pytest.mark.parametrize("blocked", [False, True])
def test_success_and_admin_a_denial_return_before_audit_insert(blocked):
    async def go():
        cur = version("v1.0", current=True)
        pool = (SlowAuditPool(denied=denied(False, "A")) if blocked else
                SlowAuditPool([cur], body_for(cur)))
        pool.release = asyncio.Event()
        call = service.view(Engine(), pool, DISPLAY, "D", None, None, default_reader(ADMIN), "doc-test", ip=None, today=TODAY)
        if blocked:
            with pytest.raises(ApiError) as error:
                await asyncio.wait_for(call, 1)
            assert error.value.http_status == 404
        else:
            assert (await asyncio.wait_for(call, 1)).doc_id == "D"
        await asyncio.sleep(0)
        assert pool.started == 1 and pool.audit == []
        pool.release.set()
        await later.drain()
        assert [row[0] for row in pool.audit] == ["acl_denied" if blocked else "doc_view"]
    asyncio.run(go())


def test_audit_writes_run_at_most_AUDIT_CONCURRENCY_at_a_time():
    async def go():
        pool = SlowAuditPool(denied=denied(True))
        pool.release = asyncio.Event()
        for i in range(later.AUDIT_CONCURRENCY + 5):
            with pytest.raises(ApiError):  # 감사를 기다리게 되돌린 변형에서 멈추지 않고 실패하게 시간 상한
                await asyncio.wait_for(service.view(Engine(), pool, DISPLAY, f"HR-{i}", None, None, default_reader(FIN), f"doc-{i}", ip=None,
                                                    today=TODAY), 1)
        for _ in range(5):
            await asyncio.sleep(0)
        assert pool.started == later.AUDIT_CONCURRENCY  # 나머지는 기다림
        pool.release.set()
        await later.drain()
        return len(pool.audit)
    assert asyncio.run(go()) == later.AUDIT_CONCURRENCY + 5  # 그래도 모두 써짐


def test_audit_task_references_are_released_when_done():
    async def go():
        with pytest.raises(ApiError):
            await service.view(Engine(), Pool(denied=denied(True)), DISPLAY, "HR-1", None, None, default_reader(FIN), "doc-t", ip=None, today=TODAY)
        await later.drain()
        await asyncio.sleep(0)
        return len(later._pending)
    assert asyncio.run(go()) == 0


# --- 앱 종료 때 남은 감사 줄 ----------------------------------------------------------------------------------------

def lifespan_events(monkeypatch, drain):
    from test_app import startup_runner

    run = startup_runner(monkeypatch, create_app)
    events = []

    class ClosingPool:
        def __init__(self, kw):
            self.kwargs = kw

        async def fetchval(self, sql):
            assert sql == "SELECT to_regclass('api_rate.policy')"
            return None  # 기본 비활성 배치의 DB에는 D1 마이그레이션이 없음

        @asynccontextmanager
        async def acquire(self):
            yield None

        async def close(self):
            events.append("close")

    async def create_pool(dsn, **kw):
        return ClosingPool(kw)

    async def recording_drain(limit_s):
        events.append("drain")
        await drain(limit_s)
    monkeypatch.setattr(main.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(main, "drain", recording_drain)
    return run, events


def test_lifespan_drains_audit_writes_before_closing_the_pool(monkeypatch):
    async def done(limit_s):
        pass
    run, events = lifespan_events(monkeypatch, done)
    run()
    assert events == ["drain", "close"]  # 풀을 닫은 뒤에는 남은 감사 줄을 쓸 수 없음


def test_lifespan_does_not_wait_forever_for_audit_writes(monkeypatch):
    async def with_a_stuck_write(limit_s):
        later.write_later(Pool(), "doc_view", "doc-test", lambda conn: asyncio.sleep(3600))
        await later.drain(limit_s)
    run, events = lifespan_events(monkeypatch, with_a_stuck_write)
    monkeypatch.setattr(main, "AUDIT_DRAIN_S", 0.05)

    def stuck(*_):
        raise TimeoutError("앱 종료가 감사 쓰기를 끝없이 기다림")
    signal.signal(signal.SIGALRM, stuck)
    signal.alarm(5)  # 상한이 없는 변형에서 시험이 멈추지 않고 실패하게
    try:
        run()  # 시간 상한에서 끝나고 풀은 닫음
    finally:
        signal.alarm(0)
    assert events == ["drain", "close"]


# --- 조항 위치 글 -------------------------------------------------------------------------------------------------

BODY = "# 제목\n\n## 제1장\n\n### 제1조 (목적)\n목적 문단.\n\n### 제2조 (범위)\n범위 문단.\n\n### 제3조 (기타)\n기타 문단.\n"


@pytest.mark.parametrize("content, expected", [
    ("목적 문단.", "목적 문단."),                                              # 그대로 있음
    ("목적 문단.\n", "목적 문단."),                                            # 끝 줄바꿈은 뗌
    ("목적 문단.\n\n범위 문단.", "목적 문단.\n\n### 제2조 (범위)\n범위 문단."),   # 합친 조각: 사이 제목 줄이 낌
    ("목적 문단.\n\n범위 문단.\n\n기타 문단.", "목적 문단.\n\n### 제2조 (범위)\n범위 문단.\n\n### 제3조 (기타)\n기타 문단."),
    ("범위 문단.\n\n기타 문단.", "범위 문단.\n\n### 제3조 (기타)\n기타 문단."),
    ("목적 문단.\n\n없는 문단.", "목적 문단.\n\n없는 문단."),                    # 끝 문단을 못 찾으면 조각 그대로
    ("없는 문단.\n\n범위 문단.", "없는 문단.\n\n범위 문단."),                    # 첫 문단을 못 찾으면 조각 그대로
    ("없는 글", "없는 글"),
])
def test_locate(content, expected):
    assert service.locate(BODY, content) == expected


@pytest.mark.parametrize("name, body, content", [
    ("끝 문단이 뒤 장에만(앞 조항 글은 가림 전이라 어긋남)",
     "A 문단.\n\n### 제2조\nB 문단 (가림 전).\n\n## 제2장\n\n### 제9조\n긴 다른 조항.\n\n### 제10조\nB 문단.\n", "A 문단.\n\nB 문단."),
    ("첫 문단이 다른 문단의 일부", "머리 A 문단. 꼬리\n\n### 제2조\nB 문단.\n", "A 문단.\n\nB 문단."),
    ("끝 문단이 가운데 문단과 같음", "A.\n\n### 2\n같음.\n\n### 3\nC.\n\n### 4\n같음.\n", "A.\n\n같음.\n\nC.\n\n같음."),
    ("끝 문단이 첫 문단 안의 일부", "A 문단 B.\n\n### 2\n가운데.\n", "A 문단 B.\n\nB."),
])
def test_locate_wrong_span_is_rejected_and_falls_back_to_content(name, body, content):
    """잘라 낸 글에서 `#` 줄을 뺀 것이 조각 글과 다르면(엉뚱한 구간) 조각 본문 그대로: 화면이 형광펜을 엉뚱한 곳에 칠하지 않게."""
    assert service.locate(body, content) == content, name


def test_locate_ambiguous_first_paragraph_falls_back_to_content():
    body = "| 항목 | 값 |\n\n### 제1조\n가\n\n| 항목 | 값 |\n\n### 제2조\n나\n"
    content = "| 항목 | 값 |\n\n나"  # 첫 문단이 두 곳 → 어디인지 정할 수 없음
    assert service.locate(body, content) == content


def test_locate_finds_the_last_paragraph_after_the_first_one():
    body = "공통 문장.\n\n### 제1조\n가 문단.\n\n### 제2조\n공통 문장.\n"  # 마지막 문단과 같은 글이 첫 문단 앞에도 있음
    assert service.locate(body, "가 문단.\n\n공통 문장.") == "가 문단.\n\n### 제2조\n공통 문장."


def test_locate_result_is_always_a_substring_when_found():
    for content in ("목적 문단.\n\n범위 문단.", "범위 문단.\n\n기타 문단.", "목적 문단."):
        assert service.locate(BODY, content) in BODY


def test_location_text_in_response_is_found_in_body():
    cur = version("v1.0", True)
    raw = {"raw_markdown": HEAD.format("ALL_EMP") + BODY}
    chunk = {"chunk_id": "D::v1.0::c001", "section_path": "제1장 > 제1조 (목적) & 제2조 (범위)", "content": "목적 문단.\n\n범위 문단."}
    r = view(Pool([cur], {cur["version_id"]: raw}, chunk=chunk), chunk_id="D::v1.0::c001")
    assert r.location.text == "목적 문단.\n\n### 제2조 (범위)\n범위 문단." and r.location.text in r.body


# --- 본문을 읽는 사이에 판이 사라짐 --------------------------------------------------------------------------------

def test_version_vanished_between_queries_is_404():
    cur = version("v1.0", True)
    e = error(Pool([cur], bodies={}))  # 판 목록에는 있었는데 본문 SQL 이 못 찾음(문서 문·판이 그 사이에 바뀜)
    assert (e.http_status, e.code) == (404, "NOT_FOUND")


# --- HTTP: 입력 검증·헤더 ---------------------------------------------------------------------------------------

@pytest.fixture
def app():
    app = create_app()
    app.state.cfg = Config(database_url="x")
    app.state.active_pack, app.state.departments = "it_service", DEPTS
    cur = version("v1.0", True)
    app.state.pool, app.state.engine = Pool([cur], body_for(cur)), Engine()
    return app


def get(app, path):
    return request(app, "GET", path)


def test_http_ok_has_no_store_header_and_doc_trace_prefix(app):
    r = get(app, "/api/v1/documents/D")
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert r.json()["trace_id"].startswith("doc-") and r.json()["doc_version"] == "v1.0"


@pytest.mark.parametrize("path", ["/api/v1/documents/" + "D" * 65, "/api/v1/documents/D%00X", "/api/v1/documents/D?doc_version=",
                                  "/api/v1/documents/D?doc_version=" + "v" * 33, "/api/v1/documents/D?doc_version=v1%00",
                                  "/api/v1/documents/D?chunk_id=", "/api/v1/documents/D?chunk_id=" + "c" * 129,
                                  "/api/v1/documents/D?chunk_id=D::v1.0::c001%00", "/api/v1/documents/D?chunk_id=bad",
                                  "/api/v1/documents/D?chunk_id=OTHER::v1.0::c001", "/api/v1/documents/D?doc_version=v2.0&chunk_id=D::v1.0::c001"])
def test_http_422_never_reaches_db(app, path):
    r = get(app, path)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_FAILED" and r.json()["error"]["trace_id"].startswith("doc-")
    assert app.state.pool.sqls == []
    assert r.headers["cache-control"] == "no-store"  # 오류 응답은 전부 no-store(main.py)


@pytest.mark.parametrize("query, status", [("version_tag=v1.0", 422), ("version_tag=", 422),
                                           ("doc_version=v1.0&version_tag=v1.0", 422), ("version_tag=v1.0&doc_version=v1.0", 422),
                                           ("doc_version=v1.0", 200)])
def test_http_legacy_version_tag_is_rejected_not_ignored(app, query, status):
    """구형 이름 version_tag 는 혼자든 doc_version 과 함께든 422(별칭 없음, 백엔드 결정 2026-12-02). 무시하면 특정 판 요청이
    현행 판 조회로 바뀜(#55 리뷰). 새 이름만이면 지금처럼."""
    r = get(app, f"/api/v1/documents/D?{query}")
    assert r.status_code == status
    if status == 422:
        assert r.json()["error"]["code"] == "VALIDATION_FAILED" and "version_tag" in r.json()["error"]["message"]
        assert app.state.pool.sqls == [] and r.headers["cache-control"] == "no-store"
    else:
        assert r.json()["doc_version"] == "v1.0"


def test_every_error_response_is_no_store_and_success_keeps_private_no_store(app):
    app.state.pool = Pool(denied=denied(True))
    for path, status in (("/api/v1/documents/HR-1", 404), ("/api/v1/documents/D?chunk_id=bad", 422), ("/api/v1/nowhere", 404)):
        r = get(app, path)
        assert (r.status_code, r.headers["cache-control"]) == (status, "no-store"), path
    assert request(app, "POST", "/api/v1/documents/D").headers["cache-control"] == "no-store"  # 405
    assert request(app, "POST", "/api/v1/qa/answers", json={}).headers["cache-control"] == "no-store"  # 401


def test_http_errors_have_common_shape_and_not_cached_as_documents(app):
    app.state.pool = Pool(denied=denied(True))
    r = get(app, "/api/v1/documents/HR-1")  # 비로그인(본체 기본) → 404
    assert r.status_code == 404 and r.json() == {"error": {"code": "NOT_FOUND", "message": "문서를 찾을 수 없습니다.",
                                                           "trace_id": r.json()["error"]["trace_id"]}}
    assert r.json()["error"]["trace_id"].startswith("doc-")


def test_http_403_error_carries_extra_fields(app):
    from rag_api.auth import context

    async def fin(request: Request):
        return FIN
    app.dependency_overrides[context.get_auth_context] = fin
    app.state.pool = Pool(denied=denied(True))
    r = get(app, "/api/v1/documents/HR-1")
    assert r.status_code == 403
    assert set(r.json()["error"]) == {"code", "message", "trace_id", "dept_owner", "dept_name", "text"}  # 제목은 없음


def test_only_get_is_allowed(app):
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        assert request(app, method, "/api/v1/documents/D").status_code == 405

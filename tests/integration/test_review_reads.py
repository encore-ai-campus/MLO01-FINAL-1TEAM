"""검수 화면에서 변경점을 열면 늘 이벤트 로그 한 줄(`doc_view`, `via = review_diff`). 막힌 요청은 본문이 안 나갔으므로 남기지 않음."""
import asyncio

import asyncpg
from test_document_permissions import ADMIN_ALL, Tries, seeded
from test_document_rules_before import JOBS, VERSIONS


def diff(doc: str, tag: str) -> str:
    return f"/{doc}/versions/{VERSIONS[doc, tag]}/diff"


def test_opening_a_pending_version_is_always_one_view_and_a_blocked_one_is_none():
    async def run():
        async with seeded() as db:
            # C급 문서에 B급으로 쓰인 대기 판. OJT 를 사규로 바꾸며 등급을 안 적은 대기 판
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: C', 'security_level: B') WHERE version_id = $1", VERSIONS["R-C", "v1.2"])
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(regexp_replace(raw_markdown, 'security_level: B\\n', ''), 'ojt_guide', 'official_policy') WHERE version_id = $1", VERSIONS["R-SELF", "v1.0"])
            # A급 문서에 B급으로 쓰인 대기 판
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: A', 'security_level: B') WHERE version_id = $1", VERSIONS["R-A-IN", "v1.2"])
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                async def seen(actor: str, doc: str, tag: str) -> tuple:
                    """(상태, 남은 줄들의 (종류, 길, 등급))"""
                    got = await call(actor, "GET", diff(doc, tag))
                    return got["status"], [(action, detail["via"], detail.get("security_level")) for action, _, detail in got["audit"]]
                call.rules([ADMIN_ALL])
                assert await seen("fin", "R-C", "v1.2") == (200, [("doc_view", "review_diff", "B")])  # 엄한 쪽: 판
                assert await seen("fin", "R-A-IN", "v1.2") == (200, [("doc_view", "review_diff", "A")])  # 엄한 쪽: 문서
                assert await seen("company_admin", "R-SELF", "v1.0") == (200, [("doc_view", "review_diff", "B")])  # 판에 등급이 없으면 문서의 등급
                assert await seen("company_admin", "R-A-OUT", "v1.2") == (200, [("doc_view", "review_diff", "A")])
                assert await seen("company_admin", "R-BROKEN", "v1.0") == (200, [("doc_view", "review_diff", "A")])  # 못 읽는 머리말은 A 로
                assert await seen("admin", "R-A-OUT", "v1.2") == (404, [("acl_denied", "review", None)])  # 기본값에서 ADMIN 도 review_a 없음(12-31 사용자)
                # 막히면 없음: 숨긴 문서(404)는 그 까닭 한 줄뿐, 이미 처리된 판(409), 검수하지 않는 사람 · 맡은 종류가 아닌 판(403)
                assert await seen("fin", "R-A-OUT", "v1.2") == (404, [("acl_denied", "review", None)])
                assert await seen("fin", "R-C", "v1.1") == (409, [])
                assert await seen("emp", "R-C", "v1.2") == (403, [])
                only_ojt = {"scope": "own_dept", "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": True}
                call.rules([ADMIN_ALL], {"roles": {"DEPT_MANAGER": only_ojt}})
                assert await seen("fin", "R-SELF", "v1.0") == (403, [])
            finally:
                await conn.close()

    asyncio.run(run())


def test_the_same_version_leaves_the_same_grade_on_the_screen_and_as_a_file():
    """B급 문서에 A급으로 쓰인 대기 판, A급 문서에 B급으로 쓰인 대기 판: 변경점으로 봐도 파일로 받아도 A."""
    async def run():
        async with seeded() as db:
            await db.owner.execute("UPDATE document_version SET source_format = 'pdf', raw_markdown = replace(raw_markdown, 'security_level: B', 'security_level: A') WHERE version_id = $1", VERSIONS["R-SELF", "v1.0"])
            await db.owner.execute("UPDATE document_version SET source_format = 'pdf', raw_markdown = replace(raw_markdown, 'security_level: A', 'security_level: B') WHERE version_id = $1", VERSIONS["R-A-IN", "v1.2"])
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                call.rules([ADMIN_ALL])
                for doc, tag in (("R-SELF", "v1.0"), ("R-A-IN", "v1.2")):
                    for kind, via in (("diff", "review_diff"), ("markdown", "version_markdown")):
                        got = await call("fin", "GET", diff(doc, tag).replace("/diff", f"/{kind}"))
                        assert (got["status"], [(a, d["via"], d["security_level"]) for a, _, d in got["audit"]]) == (200, [("doc_view", via, "A")]), (doc, kind)
            finally:
                await conn.close()

    asyncio.run(run())


def test_a_pending_header_longer_than_what_the_list_reads_is_answered_alike_everywhere():
    """머리말이 목록이 읽는 길이(4,096자)를 넘는 판: 목록 · 버튼 · 변경점 · 반려가 모두 못 읽은 것으로 봄. 전사 관리자만 지나감."""
    async def run():
        async with seeded() as db:
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(replace(raw_markdown, 'title: R-SELF 문서', 'title: ' || repeat('가', 5000)),"
                                   " 'doc_type: ojt_guide', 'doc_type: official_policy') WHERE version_id = $1", VERSIONS["R-SELF", "v1.0"])
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                only_ojt = {"doc_types": ["ojt_guide"], "can_approve": True, "can_reject": True}
                call.rules([ADMIN_ALL], {"roles": {"ADMIN": {"scope": "all", **only_ojt}, "DEPT_MANAGER": {"scope": "own_dept", **only_ojt}}})

                async def seen(actor: str) -> tuple:
                    listed = await call(actor, "GET", "?view=review")
                    row = next((d for d in listed["body"]["documents"] if d["doc_id"] == "R-SELF"), None)
                    rejected = await call(actor, "POST", diff("R-SELF", "v1.0").replace("diff", "reject"), {"reason": "길이 시험"})
                    return row and row["pending"]["can_reject"], (await call(actor, "GET", diff("R-SELF", "v1.0")))["status"], rejected["status"]
                assert await seen("admin") == (None, 404, 404)
                assert await seen("fin") == (None, 404, 404)
                assert await seen("company_admin") == (True, 200, 200)
            finally:
                await conn.close()

    asyncio.run(run())


def test_a_running_approval_is_told_only_to_those_who_can_approve():
    """검수만 하는 사람: 반려만 맡았으면 상세에 승인 작업이 없고, 작업의 결과를 물어도 없는 작업과 같음."""
    async def run():
        async with seeded() as db:
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                for approves in (True, False):
                    call.rules([ADMIN_ALL], {"roles": {"EMPLOYEE": {"scope": "all", "doc_types": ["official_policy"], "can_approve": approves, "can_reject": True}}})
                    detail, job = await call("emp", "GET", "/R-C"), await call("emp", "GET", f"/restore-jobs/{JOBS['job-approve']}")
                    assert (detail["status"], detail["body"]["restore_job"] is not None, job["status"]) == (200, approves, 200 if approves else 404)
            finally:
                await conn.close()

    asyncio.run(run())


def test_a_pending_version_of_an_unknown_type_is_asked_as_the_type_it_has_now():
    """머리말의 종류가 모르는 값인 대기 판: 문서의 지금 종류를 맡은 사람이 봄. 승인하면 워커가 막으므로 반려할 수 있어야 함."""
    async def run():
        async with seeded() as db:
            await db.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'doc_type: ojt_guide', 'doc_type: memo') WHERE version_id = $1", VERSIONS["R-SELF", "v1.0"])
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                for kind, want in (("ojt_guide", (True, 200, 200)), ("official_policy", (False, 404, 404))):
                    call.rules([ADMIN_ALL], {"roles": {"DEPT_MANAGER": {"scope": "own_dept", "doc_types": [kind], "can_approve": True, "can_reject": True}}})
                    listed = await call("fin", "GET", "?view=review")
                    rejected = await call("fin", "POST", diff("R-SELF", "v1.0").replace("diff", "reject"), {"reason": "종류가 틀림"})
                    assert ("R-SELF" in [d["doc_id"] for d in listed["body"]["documents"]], (await call("fin", "GET", diff("R-SELF", "v1.0")))["status"], rejected["status"]) == want
            finally:
                await conn.close()

    asyncio.run(run())

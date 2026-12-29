"""특정 사람의 급여(2026-12-27 사용자: 어느 문서에도 남으면 안 됨)를 실제 계정 · 워커로: 올린 파일 → 판 · 청크 · 경고 · 검수. 반려와 승인은 `test_pii_review.py`."""
import asyncio

import pytest
from convert_files import docx, tbl
from fakes import real_tokenizer_path
from formats_common import site
from test_ingest_reservation_recovery import rustfs

from rag_shared.embed_tokens import load_tokenizer

PAY = "## 제1조\n| 성명 | 연봉 |\n|---|---|\n| 홍길동 | 52,000,000 |\n"


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture
def on_site(tokenizer):
    def run(fn):
        async def go(s3, raw):
            async with site(s3, raw, tokenizer) as s:
                await fn(s)
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return run


async def approved(s, doc_id):
    """검수 대기 판을 승인해 게시."""
    v = await s.version(doc_id)
    assert v["version_status"] == "pending_review"
    res = await s.call("POST", f"/{doc_id}/versions/{v['version_id']}/approve", "admin", json={"reason": "공시한 금액"})
    assert res.status_code == 202, res.text
    await s.run()
    assert (await s.version(doc_id))["version_status"] == "active"


def test_the_uploader_and_the_reviewer_are_told_what_to_look_at(on_site):
    async def go(s):
        ledger = docx("제1조(급여) 급여 대장이다.", tbl(("성명", "직급", "기본급", "합계"), ("홍길동", "과장", "3,500,000", "3,700,000")))
        rule = docx("제1조(경조금) 다음과 같이 지급한다.", tbl(("구분", "대상자", "지급액"), ("결혼", "본인", "500,000원"), ("출산", "배우자", "300,000원")))
        plain = "## 제1조\n목적이다.\n".encode()
        for name, data, warnings, kept in (("a.docx", ledger, ["WARN:SALARY_HIDDEN:2"], ("3,500,000", "3,700,000")), ("b.docx", rule, ["WARN:SALARY_LEFT:1"], ("500,000원", "300,000원")),
                                           ("c.md", PAY.encode(), ["WARN:SALARY_HIDDEN:1"], ("52,000,000",)), ("d.md", plain, [], ())):
            got = await s.accepted(name, data, "fin")
            await s.run()
            v = await s.version(got["doc_id"])
            told = (await s.status(got["job_id"], "fin"))["warnings"], (await s.call("GET", f"/{got['doc_id']}", "admin")).json()["pending"]["warnings"]
            assert told == (warnings, warnings) == (v["convert_warnings"], v["convert_warnings"])
            chunks = " ".join(r["content"] for r in await s.owner.fetch("SELECT content FROM chunk_history WHERE doc_id = $1", got["doc_id"]))
            for text in (v["raw_markdown"], chunks):
                assert all(amount in text for amount in kept) and (kept or ",000" not in text)  # 가리지 않고 검수로
    on_site(go)


def test_nothing_that_looks_like_pay_is_published_without_a_person(on_site):
    """바로 게시할 수 있는 전사 관리자가 올려도: 특정 사람의 것, 규칙이 놓친 것, 기준표, 제목의 금액은 검수 대기. 급여가 없는 문서는 전처럼 바로 게시."""
    async def go(s):
        for text, title, waits in ((PAY, "대장", True), ("## 제1조\n\n| 이름 | 연봉 |\n|---|---|\n| Maria Santos | 5200 |\n", "명단", True), ("## 제1조\n\n과장급 연봉은 오천이백만원이다.\n", "기준", True),
                                   ("## 제1조\n\n본문이다.\n", "홍산 연봉 5200만원 통지", True), ("## 제1조\n\n숙박비는 1박 100,000원이다.\n", "여비 규정", False)):
            got = await s.accepted("글.md", text.encode(), "company_admin", title=title)
            await s.run()
            state = await s.status(got["job_id"], "company_admin")
            assert (state["status"], bool(state["warnings"])) == (("pending_review", True) if waits else ("published", False)), text
            detail = (await s.call("GET", f"/{got['doc_id']}", "admin")).json()
            assert (detail["current"] is None) is waits and (not waits or detail["pending"]["review_reason"] == "manual_review")
            if waits:
                await approved(s, got["doc_id"])
    on_site(go)


def test_a_title_with_a_persons_pay_is_not_stored(on_site):
    async def go(s):
        res = await s.upload("글.md", "## 제1조\n조정이다.\n".encode(), "admin", title="홍길동 과장 연봉 5,200만 원 조정 통보", doc_type="official_policy", source_tier="1",
                             dept_owner="FIN", allowed_depts="FIN", effective_from="2026-12-01")
        assert (res.status_code, res.json()["error"]["issues"]) == (400, ["DATA:PII_IN_HEADER:title:salary"])
        assert await s.owner.fetchval("SELECT (SELECT count(*) FROM document WHERE title LIKE '%연봉%') + (SELECT count(*) FROM pipeline_job)") == 0
        got = await s.accepted("글.md", "## 제1조\n조정이다.\n".encode(), "admin", reason="홍길동 과장 연봉 5,200만 원 조정")
        detail = await s.owner.fetchval("SELECT detail_json ->> 'reason' FROM auth_audit_log WHERE action = 'doc_upload' ORDER BY created_at DESC LIMIT 1")
        assert detail == "홍길동 과장 연봉 ●●●●●● ● 조정" and got["warnings"] == ["WARN:PII_IN_REASON:salary"]
    on_site(go)

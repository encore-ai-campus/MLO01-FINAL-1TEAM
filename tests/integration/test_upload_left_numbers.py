"""바로 게시가 열린 사람의 문서라도, 가린 뒤에 막는 종류의 번호가 남은 판은 검수로 감(실권한 PG · 저장소 · 워커)."""
import json

import pytest
from company_rules import COMPANIES
from convert_files import docx, hwpx, lines, pdf
from fakes import settings_snapshot
from test_upload_convert import MD, on_site, store, tokenizer  # noqa: F401 — 같은 자리에서 돎

from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions

RULE = "제1조(정산) 출장비는 실비로 정산한다."
RRN, PHONE = "담당 900101 1234567", "연락처 01012345678"  # 하이픈이 없어 본문을 가릴 때는 못 보는 꼴
UNREAD = UploadReviewPermissions.model_validate(COMPANIES["라: 부서 관리자의 검수를 끔"])
WHERE = {"security_level": "B"}


def every_format(*texts) -> dict[str, bytes]:
    return {"md": "\n\n".join(("## 제1조(정산)", *texts, "")).encode(), "docx": docx(*texts), "hwpx": hwpx(*texts), "pdf": pdf(lines(*texts))}


async def review_off(s) -> None:
    """부서 관리자의 검수를 끈 회사. 워커는 게시 직전에 DB 의 값을 다시 봄."""
    await store(s, "upload_review_permissions", UNREAD.model_dump(mode="json"))
    s.apps[0].state.settings_snapshot = settings_snapshot(
        departments={"FIN": True, "HR": True, "COMMON": True}, upload_review_permissions=UNREAD)


@pytest.mark.parametrize(("text", "also_block", "status", "warning"), [
    ("영수증을 붙인다.", (), "active", None), (PHONE, (), "active", "WARN:CONVERT_PII_PHONE_NUMBER:1"),
    (RRN, (), "pending_review", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1"),
    (PHONE, ("phone_number",), "pending_review", "WARN:CONVERT_PII_PHONE_NUMBER:1")])  # 회사가 연락처도 막기로 함
def test_a_number_the_company_blocks_keeps_the_version_for_a_reader(on_site, text, also_block, status, warning):  # noqa: F811
    async def go(s):
        await review_off(s)
        if also_block:
            blocked = ["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number", *also_block]
            await s.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('input_pii_policy', $1::jsonb)",
                                  json.dumps({"block_types": blocked, "mask_types": ["salary"]}))
        got = await s.accepted("a.pdf", pdf(lines(RULE, text)), "fin", **WHERE)
        assert await s.owner.fetchval("SELECT requires_review FROM document_intake") is False  # 접수 때는 아직 모름
        await s.run()
        v = await s.version(got["doc_id"])
        assert (v["version_status"], v["convert_warnings"]) == (status, [warning] if warning else [])
        assert await s.owner.fetchval("SELECT current_version_id IS NOT NULL FROM document") == (status == "active")
        assert (await s.status(got["job_id"]))["status"] == ("published" if status == "active" else status)
        waiting = (await s.call("GET", "?view=review", "admin")).json()["documents"]
        assert [d["pending"]["warnings"] for d in waiting] == ([[warning]] if status == "pending_review" else [])
        if status == "pending_review":  # 올린 사람은 승인 못 하고 다른 사람이 보고 승인
            path = f"/{got['doc_id']}/versions/{v['version_id']}/approve"
            assert (await s.call("POST", path, "fin", json={})).status_code == 403
            assert (await s.call("POST", path, "admin", json={})).status_code == 202
            await s.run()
            assert (await s.version(got["doc_id"]))["version_status"] == "active"
    on_site(go)


TABLE = "## 제1조(담당)\n\n| 성명 | 앞 | 뒤 |\n|---|---|---|\n| 홍길동 | {} | {} |\n"


@pytest.mark.parametrize(("name", "data", "title", "status", "warning"), [
    ("a.md", TABLE.format("900101", "1234567").encode(), "여비 규정", "pending_review", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1"),
    ("a.md", TABLE.format("010", "12345678").encode(), "여비 규정", "active", "WARN:CONVERT_PII_PHONE_NUMBER:1"),
    ("a.md", MD.format("첫").encode(), f"여비 규정 {RRN}", "pending_review", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1"),
    ("a.pdf", pdf(lines(RULE)), f"여비 규정 {RRN}", "pending_review", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1")],
    ids=["md_table", "md_phone_only", "md_title", "pdf_title"])
def test_the_format_and_the_place_of_the_number_do_not_matter(on_site, name, data, title, status, warning):  # noqa: F811
    async def go(s):
        await review_off(s)
        got = await s.accepted(name, data, "fin", title=title, **WHERE)
        await s.run()
        v = await s.version(got["doc_id"])
        assert (v["version_status"], v["convert_warnings"]) == (status, [warning])
        assert (await s.status(got["job_id"]))["warnings"] == [warning]
    on_site(go)


def test_the_text_taken_back_and_sent_as_markdown_is_still_held(on_site):  # noqa: F811
    """번호가 남아 검수로 간 PDF 의 바뀐 글을 받아, 번호는 두고 다른 낱말만 고쳐 올림."""
    async def go(s):
        await review_off(s)
        got = await s.accepted("a.pdf", pdf(lines(RULE, RRN)), "fin", **WHERE)
        await s.run()
        first = await s.version(got["doc_id"])
        path = f"/{got['doc_id']}/versions/{first['version_id']}"
        text = (await s.call("GET", f"{path}/markdown", "fin")).text
        assert "900101 1234567" in text and "실비로" in text

        async def again(word):
            res = await s.upload("고침.md", text.replace("실비로", word).encode(), "fin", mode="new_version", doc_id=got["doc_id"])
            assert res.status_code == 202, res.text
            await s.run()
            return await s.result(res.json()["job_id"])
        assert (await again("실비대로"))["result_code"] == "DATA:PENDING_REVIEW_EXISTS"  # 먼저 온 판을 밀어내지 않음
        assert (await s.version(got["doc_id"]))["version_id"] == first["version_id"]
        assert (await s.call("POST", f"{path}/reject", json={"reason": "번호를 지움"})).status_code == 200
        await again("실비 기준으로")
        second = await s.version(got["doc_id"])
        assert (second["doc_version"], second["source_format"], second["version_status"]) == ("v1.1", "md", "pending_review")
        assert second["convert_warnings"] == ["WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1"]
        assert await s.owner.fetchval("SELECT current_version_id FROM document") is None and await s.owner.fetchval("SELECT count(*) FROM chunk") == 0
    on_site(go)


def test_it_does_not_push_out_a_version_that_already_waits(on_site):  # noqa: F811
    """접수에서는 바로 게시라 막히지 않으므로, 워커가 접수와 같은 규칙으로 막음. 먼저 온 판과 현행 판은 그대로."""
    async def go(s):
        await review_off(s)
        got = await s.accepted("a.md", MD.format("첫").encode(), "fin", **WHERE)
        await s.run()
        now = (await s.version(got["doc_id"]))["version_id"]
        await s.accepted("a.docx", docx(RULE, RRN), "fin", mode="new_version", doc_id=got["doc_id"], **WHERE)
        await s.run()
        waiting = await s.version(got["doc_id"])
        assert waiting["version_status"] == "pending_review"
        late = await s.accepted("a.pdf", pdf(lines(RULE, RRN)), "fin", mode="new_version", doc_id=got["doc_id"], **WHERE)
        await s.run()
        assert (await s.result(late["job_id"]))["result_code"] == "DATA:PENDING_REVIEW_EXISTS"
        assert (await s.version(got["doc_id"]))["version_id"] == waiting["version_id"]
        assert await s.owner.fetchval("SELECT version_status FROM document_version WHERE version_id = $1", waiting["version_id"]) == "pending_review"
        assert await s.owner.fetchval("SELECT current_version_id FROM document") == now
    on_site(go)


def test_even_the_company_administrator_reads_a_version_with_a_blocked_number_first(on_site):  # noqa: F811
    """회사 설정은 기본값. 전사 관리자의 문서는 형식과 상관없이 바로 게시되고 경고가 진행 상태에 보임. 막는 번호가 남은 것만 멈추고, 본 뒤에 스스로 승인할 수 있음."""
    async def go(s):
        cases = [(form, data, status) for text, status in ((PHONE, "active"), (RRN, "pending_review")) for form, data in every_format(RULE, text).items()]
        for form, data, status in cases:
            got = await s.accepted(f"a.{form}", data, "company_admin", **WHERE)
            await s.run()
            v = await s.version(got["doc_id"])
            assert (v["source_format"], v["version_status"]) == (form, status)
            left = "PHONE_NUMBER" if status == "active" else "RESIDENT_REGISTRATION_NUMBER"
            assert (await s.status(got["job_id"], "company_admin"))["warnings"] == v["convert_warnings"] == [f"WARN:CONVERT_PII_{left}:1"]
        assert (await s.call("POST", f"/{got['doc_id']}/versions/{v['version_id']}/approve", "company_admin", json={})).status_code == 202
        await s.run()
        assert (await s.version(got["doc_id"]))["version_status"] == "active"
    on_site(go)


@pytest.mark.parametrize(("name", "data"), [(f"a.{form}", data) for form, data in every_format(RULE).items()], ids=["md", "docx", "hwpx", "pdf"])
def test_a_system_administrator_waits_for_someone_else_by_default(on_site, name, data):  # noqa: F811
    async def go(s):
        got = await s.accepted(name, data, "admin", **WHERE)
        await s.run()
        v = await s.version(got["doc_id"])
        assert v["version_status"] == "pending_review"
        path = f"/{got['doc_id']}/versions/{v['version_id']}/approve"
        mine = await s.call("POST", path, "admin", json={})
        assert (mine.status_code, mine.json()["error"]["message"]) == (403, "본인이 올린 문서는 직접 승인할 수 없습니다.")
        assert (await s.call("POST", path, "fin", json={})).status_code == 202
        await s.run()
        assert (await s.version(got["doc_id"]))["version_status"] == "active"
    on_site(go)


def test_even_the_company_administrator_waits_when_it_looks_like_pay(on_site):  # noqa: F811
    """급여는 회사 설정이 아니라 지키는 규칙. Markdown 과 바꾼 문서가 같음."""
    pay = "홍길동 과장의 연봉은 5,200만 원이다."
    async def go(s):
        for name, data in (("a.md", f"## 제1조\n{pay}\n".encode()), ("a.docx", docx(f"제1조(급여) {pay}"))):
            got = await s.accepted(name, data, "company_admin", **WHERE)
            await s.run()
            v = await s.version(got["doc_id"])
            assert v["version_status"] == "pending_review" and "WARN:SALARY_HIDDEN:1" in v["convert_warnings"] and "5,200" not in v["raw_markdown"]
    on_site(go)

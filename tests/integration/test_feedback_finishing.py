"""답변이 가려진 신고를 누가 끝낼 수 있는지: 신고 × 검수자 × 가릴 등급을 실제 앱과 PG 에서. 끝내는 것은 실제로 `PATCH` 를 보내 봄."""
import asyncio
import json

from integration_common import apply_increment
from test_company_view_rules import KEY, USERS, both_apps, keep_process_dictionary, save  # noqa: F401 (저절로 도는 fixture)

from rag_api.audit import later

FEEDBACK, OPEN = "/admin/v1/feedback", "V-HUB-D"
GONE = object()  # 조각 번호도 판도 없는 근거
# 신고 → (번호로 적은 문서, 번호 없이 판만 적힌 문서)
REPORTS = {
    "모두 봄": ((OPEN,), ()), "인사 A급": ((OPEN, "V-HR-A"), ()), "빠진 인사 A급": ((OPEN,), ("V-HR-A",)), "빠진 법무 B급": ((OPEN,), ("V-LGL-B",)),
    "모름": ((OPEN,), (GONE,)), "인사 A급과 모름": ((OPEN, "V-HR-A"), (GONE,)), "참고 사례": ((OPEN, "V-ALL-R"), ()), "인사 B급 참고 사례": ((OPEN, "V-HR-R"), ()),
    "내린 C급": ((OPEN, "V-ALL-C"), ()), "빠진 내린 C급": ((OPEN,), ("V-ALL-C",)), "빠진 내린 법무 A급": ((OPEN,), ("V-LGL-A",)), "내린 법무 A급": ((OPEN, "V-LGL-A"), ()),
    "내린 재무 B급": ((OPEN, "V-FIN-O"), ()), "내린 인사 B급": ((OPEN, "V-HR-W"), ()), "빠진 내린 인사 B급": ((OPEN,), ("V-HR-W",)),
    "A급이던 내린 인사 B급의 지난 판": ((OPEN, "V-HR-W::v1.0"), ()),
    "머리말을 못 읽는 지난 판": ((OPEN, "V-FIN-B::v1.0"), ()),
    "A급이던 인사 B급의 지난 판": ((OPEN, "V-HR-B::v1.0"), ()), "B급이던 인사 A급의 지난 판": ((OPEN,), ("V-HR-A::v1.0",)),
}
ALWAYS_HIDDEN = {"모름", "인사 A급과 모름"}  # 누구도 확인할 수 없는 근거: 대표이사에게도 가려짐


def lacks_right(who: str, hide: tuple) -> set[str]:
    """이 사람이 볼 권한이 없어 답변이 가려지는 신고. 규칙의 문장만 보고 적음."""
    if who == "company_admin":
        return set()
    lacked = {"내린 법무 A급", "빠진 내린 법무 A급"}
    if who == "mgr_fin":
        lacked |= {"인사 A급", "빠진 인사 A급", "인사 A급과 모름", "A급이던 인사 B급의 지난 판", "B급이던 인사 A급의 지난 판", "A급이던 내린 인사 B급의 지난 판"} | (
            {"빠진 법무 B급", "인사 B급 참고 사례", "내린 인사 B급", "빠진 내린 인사 B급"} if "B" in hide else set())
    return lacked


async def receive(owner) -> dict[str, str]:
    versions = {row["cite"]: row["version_id"] for row in await owner.fetch("SELECT doc_id || '::' || doc_version AS cite, version_id FROM document_version")}
    made = {}
    for name, (numbered, left_out) in REPORTS.items():
        cited = [None if doc is GONE else doc if "::" in doc else f"{doc}::v2.0" for doc in (*numbered, *left_out)]
        chunks = [f"{cite}::c001" for cite in cited[:len(numbered)]] + [None] * len(left_out)
        made[name] = str(await owner.fetchval(
            "INSERT INTO answer_feedback (user_id, dept_code, feedback_type, query_text, answer_snapshot, cited_chunk_ids, cited_version_ids)"
            " VALUES ($1, 'HR', 'error_report', $2, '답변 글', $3, $4) RETURNING feedback_id", USERS[2], name, chunks, [versions.get(cite) for cite in cited]))
    return made


async def withdraw(owner, doc: str) -> None:
    """급히 내린 뒤의 모양(`unpublish_document`)."""
    await owner.execute("UPDATE document_version SET version_status = 'archived', effective_to = CURRENT_DATE WHERE version_id = (SELECT current_version_id FROM document WHERE doc_id = $1)", doc)
    await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc)


async def seed(owner) -> dict[str, str]:
    """등급 · 상태가 다른 문서와 그것을 인용한 신고. 신고 → 번호."""
    await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
    await owner.execute("DELETE FROM answer_feedback")
    await owner.execute("UPDATE document SET dept_owner = 'FIN' WHERE doc_id = $1", OPEN)
    await owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: B', 'security_level: A') WHERE doc_id = 'V-HR-B' AND doc_version = 'v1.0'")
    await owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: A', 'security_level: B') WHERE doc_id = 'V-HR-A' AND doc_version = 'v1.0'")
    await owner.execute("UPDATE document_version SET raw_markdown = '머리말 없는 글' WHERE doc_id = 'V-FIN-B' AND doc_version = 'v1.0'")
    await owner.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                        " VALUES ('V-HR-R', '인사 참고 사례', 'benchmark_reference', 2, 'it_service', 'HR', '{HR}', 'B')")
    await owner.execute("WITH v AS (INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash) VALUES ('V-HR-R', 'v2.0', $1, repeat('0', 64)) RETURNING version_id)"
                        " UPDATE document SET current_version_id = v.version_id FROM v WHERE doc_id = 'V-HR-R'", "---\nsecurity_level: B\nallowed_depts: [HR]\n---\n인사 참고 글")
    await owner.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                        " VALUES ('V-HR-W', '내릴 인사 규정', 'official_policy', 1, 'base', 'HR', '{HR}', 'B')")
    for tag, level, status in (("v1.0", "A", "archived"), ("v2.0", "B", "active")):
        await owner.execute("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status) VALUES ('V-HR-W', $1, $2, repeat('0', 64), $3)",
                            tag, f"---\nsecurity_level: {level}\nallowed_depts: [HR]\n---\n내릴 인사 글", status)
    await owner.execute("UPDATE document SET current_version_id = (SELECT version_id FROM document_version WHERE doc_id = 'V-HR-W' AND doc_version = 'v2.0') WHERE doc_id = 'V-HR-W'")
    made = await receive(owner)
    for doc in ("V-ALL-C", "V-LGL-A", "V-FIN-O", "V-HR-W"):
        await withdraw(owner, doc)
    return made


def test_who_may_finish_a_report_whose_answer_is_hidden(monkeypatch):
    def rules(hide):
        return {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}, {"who": {"roles": ["DEPT_MANAGER"]}, "allowed_depts": ["ALL_EMP", "own_dept"]}],
                "hide_answers_citing_levels": list(hide)}

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            made = await seed(owner)

            async def ask(method: str, name: str, who: str, **body):
                r = await client.request(method, f"{FEEDBACK}/{made[name]}", headers={"x-actor": who}, json=body or None)
                return r.status_code, r.json()

            for version, hide in enumerate(((), ("B",), ("C",))):
                await save(client, KEY, rules(hide), version)
                for who in ("mgr_fin", "admin", "company_admin"):
                    lacked = lacks_right(who, hide)
                    r = await client.get(FEEDBACK, headers={"x-actor": who}, params={"restricted": "true", "limit": 50})
                    picked = {item["question"] for item in r.json()["feedback"]}
                    sure = {"모두 봄", "모름"} | (set() if "B" in hide else {"빠진 법무 B급", "인사 B급 참고 사례"}) | (set() if "C" in hide else {"참고 사례"})
                    assert lacked <= picked and not picked & sure, (hide, who, picked)
                    for name in REPORTS:
                        where = (hide, who, name)
                        status, body = await ask("GET", name, who)
                        assert (status, body["can_finish"]) == (200, name not in lacked), where
                        hidden = lacked | ALWAYS_HIDDEN | (set() if who == "company_admin" else {"머리말을 못 읽는 지난 판"})
                        assert body["answer"] == (None if name in hidden else "답변 글"), where
                        if "참고 사례" in name:  # 사내 근거로 확인된 것처럼 보이지 않음. 함께 인용한 사규는 그대로
                            assert [(cite["visible"], bool(cite.get("text"))) for cite in body["evidence"]] == [(True, True), (False, False)], where
                            assert [cite["title"] for cite in body["cited"]] == [f"{OPEN} 규정", None], where
                        assert (await ask("PATCH", name, who, review_status="in_review", resolution_note="확인 중"))[0] == 200, where
                        for final in ("resolved", "dismissed"):
                            status, body = await ask("PATCH", name, who, review_status=final)
                            if name in lacked:
                                assert (status, body.get("error", {}).get("detail", {}).get("reason")) == (409, "FEEDBACK_ANSWER_HIDDEN"), where
                            else:
                                assert (status, body["review_status"], body["can_finish"]) == (200, final, True), where
                            await owner.execute("UPDATE answer_feedback SET review_status = 'open', resolved_by = NULL, resolved_at = NULL, resolution_note = NULL")
            for who in ("mgr_fin", "admin", "company_admin"):
                r = await client.get("/api/v1/documents/V-FIN-B", headers={"x-actor": who}, params={"doc_version": "v1.0"})
                assert r.status_code == (200 if who == "company_admin" else 404), who
            await later.drain()
            rows = await owner.fetch("SELECT detail_json ->> 'actor_role' AS role, detail_json ->> 'doc_id' AS doc FROM auth_audit_log WHERE action = 'acl_denied'")
            told = "SELECT count(*) FROM auth_audit_log WHERE detail_json ->> 'doc_id' IN ('V-ALL-R', 'V-HR-R')"
            assert await owner.fetchval(told) == 0  # 참고 사례는 권한 거부도 열람도 아님
            assert {r["role"] for r in rows} == {"admin", "dept_manager"}, json.dumps([dict(r) for r in rows])  # 전사 관리자에게는 못 보는 근거가 없음
    asyncio.run(run())


# 신고 → 대표이사가 열면 `doc_view` 가 남는 (문서, 판, 그 판의 등급). 모든 신고가 함께 인용한 사규(`OPEN`)는 뺌
READ_BY_COMPANY_ADMIN = {
    "인사 A급": [("V-HR-A", "v2.0", "A")], "빠진 인사 A급": [("V-HR-A", "v2.0", "A")],
    "내린 법무 A급": [("V-LGL-A", "v2.0", "A")], "빠진 내린 법무 A급": [("V-LGL-A", "v2.0", "A")],
    "A급이던 내린 인사 B급의 지난 판": [("V-HR-W", "v1.0", "A")], "A급이던 인사 B급의 지난 판": [("V-HR-B", "v1.0", "A")],
    "B급이던 인사 A급의 지난 판": [("V-HR-A", "v1.0", "B")],
    "인사 A급과 모름": [("V-HR-A", "v2.0", "A")],  # 답변은 가려졌지만 근거의 글이 나감
    "내린 재무 B급": [], "내린 인사 B급": [], "빠진 법무 B급": [], "내린 C급": [], "참고 사례": [], "모름": [],
}


def test_reading_an_answer_written_from_a_grade_a_document_is_recorded(monkeypatch):
    """근거의 글이 안 나가도(내린 문서 · 신고에서 빠진 근거) A급으로 쓴 답변을 읽었으면 판마다 한 줄. 글로 이미 남긴 판과 겹치지 않음."""
    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            made = await seed(owner)

            async def recorded(method: str, name: str, who: str, **body) -> tuple:
                await owner.execute("TRUNCATE auth_audit_log")
                r = await client.request(method, f"{FEEDBACK}/{made[name]}", headers={"x-actor": who}, json=body or None)
                assert r.status_code == 200, r.text
                await later.drain()
                rows = await owner.fetch("SELECT detail_json ->> 'doc_id' AS doc, detail_json ->> 'doc_version' AS tag, detail_json ->> 'security_level' AS level, detail_json ->> 'via' AS via,"
                                         " detail_json ->> 'feedback_id' AS feedback FROM auth_audit_log WHERE action = 'doc_view' ORDER BY 1, 2")
                assert {(row["via"], row["feedback"]) for row in rows} <= {("feedback", made[name])}
                return r.json()["answer"], [(row["doc"], row["tag"], row["level"]) for row in rows if row["doc"] != OPEN]

            for name, expected in READ_BY_COMPANY_ADMIN.items():
                answer, rows = await recorded("GET", name, "company_admin")
                assert rows == expected and (answer is None) is (name in ALWAYS_HIDDEN), name
            assert (await recorded("PATCH", "내린 법무 A급", "company_admin", review_status="in_review"))[1] == READ_BY_COMPANY_ADMIN["내린 법무 A급"]
            for name in ("내린 법무 A급", "빠진 인사 A급"):  # 답변을 못 받은 사람은 읽은 것이 아님
                assert await recorded("GET", name, "mgr_fin") == (None, []), name
    asyncio.run(run())

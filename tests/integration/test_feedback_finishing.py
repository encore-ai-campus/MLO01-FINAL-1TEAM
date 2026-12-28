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
    "모름": ((OPEN,), (GONE,)), "인사 A급과 모름": ((OPEN, "V-HR-A"), (GONE,)), "참고 사례": ((OPEN, "V-ALL-R"), ()),
    "내린 C급": ((OPEN, "V-ALL-C"), ()), "빠진 내린 C급": ((OPEN,), ("V-ALL-C",)), "빠진 내린 법무 A급": ((OPEN,), ("V-LGL-A",)), "내린 법무 A급": ((OPEN, "V-LGL-A"), ()),
    "머리말을 못 읽는 지난 판": ((OPEN, "V-FIN-B::v1.0"), ()),
    "A급이던 인사 B급의 지난 판": ((OPEN, "V-HR-B::v1.0"), ()),
}
ALWAYS_HIDDEN = {"모름", "인사 A급과 모름"}  # 누구도 확인할 수 없는 근거: 대표이사에게도 가려짐


def lacks_right(who: str, hide: tuple) -> set[str]:
    """이 사람이 볼 권한이 없어 답변이 가려지는 신고. 규칙의 문장만 보고 적음."""
    if who == "company_admin":
        return set()
    lacked = {"내린 법무 A급", "빠진 내린 법무 A급"}
    if who == "mgr_fin":
        lacked |= {"인사 A급", "빠진 인사 A급", "인사 A급과 모름", "A급이던 인사 B급의 지난 판"} | ({"빠진 법무 B급"} if "B" in hide else set())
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


def test_who_may_finish_a_report_whose_answer_is_hidden(monkeypatch):
    def rules(hide):
        return {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}, {"who": {"roles": ["DEPT_MANAGER"]}, "allowed_depts": ["ALL_EMP", "own_dept"]}],
                "hide_answers_citing_levels": list(hide)}

    async def run():
        async with both_apps(monkeypatch) as (owner, client, _):
            await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
            await owner.execute("DELETE FROM answer_feedback")
            await owner.execute("UPDATE document SET dept_owner = 'FIN' WHERE doc_id = $1", OPEN)
            await owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: B', 'security_level: A') WHERE doc_id = 'V-HR-B' AND doc_version = 'v1.0'")
            await owner.execute("UPDATE document_version SET raw_markdown = '머리말 없는 글' WHERE doc_id = 'V-FIN-B' AND doc_version = 'v1.0'")
            made = await receive(owner)
            for doc in ("V-ALL-C", "V-LGL-A"):
                await withdraw(owner, doc)

            async def ask(method: str, name: str, who: str, **body):
                r = await client.request(method, f"{FEEDBACK}/{made[name]}", headers={"x-actor": who}, json=body or None)
                return r.status_code, r.json()

            for version, hide in enumerate(((), ("B",), ("C",))):
                await save(client, KEY, rules(hide), version)
                for who in ("mgr_fin", "admin", "company_admin"):
                    lacked = lacks_right(who, hide)
                    r = await client.get(FEEDBACK, headers={"x-actor": who}, params={"restricted": "true", "limit": 50})
                    picked = {item["question"] for item in r.json()["feedback"]}
                    sure = {"모두 봄", "모름"} | (set() if "B" in hide else {"빠진 법무 B급"}) | (set() if "C" in hide else {"참고 사례"})
                    assert lacked <= picked and not picked & sure, (hide, who, picked)
                    for name in REPORTS:
                        where = (hide, who, name)
                        status, body = await ask("GET", name, who)
                        assert (status, body["can_finish"]) == (200, name not in lacked), where
                        hidden = lacked | ALWAYS_HIDDEN | {"내린 법무 A급", "빠진 내린 법무 A급"} | (set() if who == "company_admin" else {"머리말을 못 읽는 지난 판"})
                        assert body["answer"] == (None if name in hidden else "답변 글"), where
                        assert name != "참고 사례" or None not in [cite.get("text") for cite in body["evidence"]], where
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
            assert {r["role"] for r in rows} == {"admin", "dept_manager"}, json.dumps([dict(r) for r in rows])  # 전사 관리자에게는 못 보는 근거가 없음
    asyncio.run(run())

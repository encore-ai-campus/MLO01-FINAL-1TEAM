"""신고 검수의 두 경계(PR #212 검토): 붙은 정규 분기 밖(DEFAULT 파티션) 행, 인용 배열의 NULL 원소. 실제 PG · `rag_app`."""
import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from test_api_feedback_followup import BASE, EXPORT, STORED, Api, add_doc, clock  # noqa: F401  (clock 은 fixture)
from test_api_feedback_review import add_feedback
from test_api_rate_limits import http, isolated_db, role_pool, user

from rag_shared.current_version import KST

PARTITION = "SELECT tableoid::regclass::text FROM answer_feedback WHERE feedback_id = $1"
TICK = timedelta(microseconds=1)


async def _seen(client, feedback_id: str) -> dict:
    """목록 · JSON · CSV 내보내기에 나오는지와 상세 상태."""
    listed = await client.get("/admin/v1/feedback")
    exported = await client.get(EXPORT)
    as_csv = await client.get(EXPORT, params={"format": "csv"})
    assert listed.status_code == exported.status_code == as_csv.status_code == 200, (listed.text, exported.text)
    return {"list": feedback_id in [f["feedback_id"] for f in listed.json()["feedback"]],
            "json": feedback_id in exported.text, "csv": feedback_id in as_csv.text,
            "detail": (await client.get(BASE + feedback_id)).status_code}


def test_rows_outside_attached_regular_partitions_are_out_of_scope(clock):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            ok = await add_doc(owner, "PB-C", "C", pack="it_service")  # 소관 FIN
            # 붙은 정규 분기: 2026 Q4 · (가운데 2027 Q1 을 떼어 냄) · 2027 Q2, 지금은 마지막 상한 뒤인 2027 Q3
            await owner.execute("ALTER TABLE answer_feedback DETACH PARTITION answer_feedback_2027_q1")
            clock.at = datetime(2027, 8, 10, 3, tzinfo=UTC)
            q4, q1, q2, q3 = (datetime(2026, 10, 1, tzinfo=KST), datetime(2027, 1, 1, tzinfo=KST),
                              datetime(2027, 4, 1, tzinfo=KST), datetime(2027, 7, 1, tzinfo=KST))

            async def add(key, created):
                return await add_feedback(owner, key, [ok[0]], [ok[1]], created=created, golden=True)

            outside = {await add(601, datetime(2027, 2, 10, tzinfo=UTC)): "가운데 공백",
                       await add(602, q3): "마지막 상한 정각", await add(603, datetime(2027, 8, 1, tzinfo=UTC)): "마지막 상한 뒤"}
            edges = [await add(611, q4), await add(612, q1 - TICK), await add(613, q2), await add(614, q3 - TICK)]
            for feedback_id in outside:
                assert await owner.fetchval(PARTITION, UUID(feedback_id)) == "answer_feedback_default"
            assert [await owner.fetchval(PARTITION, UUID(f)) for f in edges] == [
                "answer_feedback_2026_q4", "answer_feedback_2026_q4", "answer_feedback_2027_q2", "answer_feedback_2027_q2"]
            before = {f: dict(await owner.fetchrow(STORED, UUID(f))) for f in outside}
            api = Api(pool)
            async with http(api.app) as client:
                for feedback_id, name in outside.items():
                    assert await _seen(client, feedback_id) == {"list": False, "json": False, "csv": False, "detail": 404}, name
                    patched = await client.patch(BASE + feedback_id, json={"is_golden_candidate": False})
                    assert (patched.status_code, patched.json()["error"]["code"]) == (404, "NOT_FOUND"), name
                    assert dict(await owner.fetchrow(STORED, UUID(feedback_id))) == before[feedback_id], name
                for feedback_id in edges:  # 붙은 분기의 하한 정각 · 상한 바로 앞은 들어옴
                    assert await _seen(client, feedback_id) == {"list": True, "json": True, "csv": True, "detail": 200}
                api.ctx = user()  # FIN 부서 관리자(own_dept): 소관 문서를 인용했어도 DEFAULT 행은 없음
                listed = [f["feedback_id"] for f in (await client.get("/admin/v1/feedback")).json()["feedback"]]
                assert not set(outside) & set(listed) and set(edges) <= set(listed)
                assert {(await client.get(BASE + f)).status_code for f in outside} == {404}

    asyncio.run(run())


def test_null_citation_element_is_an_unverified_citation(clock):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            c_doc = await add_doc(owner, "NL-C", "C", pack="it_service")
            d_doc = await add_doc(owner, "NL-D", "D")
            mixed = await add_feedback(owner, 701, [c_doc[0], None], [c_doc[1]])
            mixed_golden = await add_feedback(owner, 702, [c_doc[0], None], [c_doc[1]], golden=True)
            null_only = await add_feedback(owner, 703, [None], [])
            unordered = await add_feedback(owner, 705, [None, c_doc[0]], [c_doc[1], d_doc[1]])  # 옮겨 온 행: 순서가 따로라 번호 없는 칸의 판을 모름
            normal = await add_feedback(owner, 704, [c_doc[0], d_doc[0]], [c_doc[1], d_doc[1]])
            api = Api(pool)
            async with http(api.app) as client:
                shown = (await client.get(BASE + mixed)).json()
                assert shown["answer"] is None
                assert [c["chunk_id"] for c in shown["cited"]] == [e["chunk_id"] for e in shown["evidence"]] == [c_doc[0]]
                assert shown["evidence"][0]["visible"] is True
                listed = {f["feedback_id"]: f for f in (await client.get("/admin/v1/feedback")).json()["feedback"]}
                assert [c["chunk_id"] for c in listed[mixed]["cited"]] == [c_doc[0]]
                assert listed[null_only]["cited"] == []
                untouched = dict(await owner.fetchrow(STORED, UUID(mixed)))
                assert (await client.get(BASE + unordered)).json()["answer"] is None
                for feedback_id in (mixed, null_only, unordered):
                    refused = await client.patch(BASE + feedback_id, json={"is_golden_candidate": True})
                    error = refused.json()["error"]
                    assert (refused.status_code, error["code"], error["detail"]["reason"]) == (
                        409, "CONFLICT", "GOLDEN_EVIDENCE_UNVERIFIED")
                assert dict(await owner.fetchrow(STORED, UUID(mixed))) == untouched
                alone = (await client.get(BASE + null_only)).json()
                assert (alone["answer"], alone["cited"], alone["evidence"]) == (None, [], [])
                # 정상 C · D 만: 답변 보임 · 후보 표시 200 · 내보내기 포함
                assert (await client.get(BASE + normal)).json()["answer"] == "synthetic answer"
                marked = await client.patch(BASE + normal, json={"is_golden_candidate": True})
                assert marked.status_code == 200, marked.text
                exported = await client.get(EXPORT)
                as_csv = await client.get(EXPORT, params={"format": "csv"})
                assert [c["source_feedback_id"] for c in exported.json()["cases"]] == [normal]
                assert normal in as_csv.text and mixed_golden not in as_csv.text

    asyncio.run(run())

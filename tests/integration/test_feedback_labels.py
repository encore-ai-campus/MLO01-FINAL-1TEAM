"""검수자의 표시(`evidence_label` · `useful_chunk_ids`): 신고 행에만 남고, 좋아요와 끝난 신고에도 되고, 못 여는 조각이 후보에 있었는지는 드러나지 않음."""
import json
import uuid

import asyncpg
import pytest
from integration_accounts import LOGIN
from integration_common import apply_increment
from requester import headers
from test_answer_feedback import report
from test_answer_record import app_account, ask  # noqa: F401
from test_api_search import _requester  # noqa: F401  (autouse 고정물)

from rag_api.audit.later import drain

FIN, ALL, HR, GONE = "T-FIN::v1.0::c001", "T-ALL::v1.0::c001", "T-HR::v1.0::c001", "GONE::v1.0::c001"  # HR 은 재무 검수자가 못 여는 부서 문서
AUDITS = "SELECT count(*) FROM auth_audit_log"


async def labeled(conn, client, *candidates, kind="error_report"):
    """재무 사람이 받은 답변에 온 신고. 후보를 정해 둠."""
    await apply_increment(conn, "20261221_01_rag_app_feedback_ontology_update")
    await conn.execute("INSERT INTO user_account (login_id, name, email, requested_dept_code, dept_code, extra_depts, role, status)"
                       " VALUES ('chief', '전사관리', 'chief@example.invalid', 'COMMON', 'COMMON', '{}', 'company_admin', 'active') ON CONFLICT (login_id) DO NOTHING")
    trace_id = (await ask(client))["trace_id"]
    await drain()
    await conn.execute("UPDATE answer_run SET run = jsonb_set(run, '{attempts,0,candidates}', $2::jsonb) WHERE trace_id = $1", trace_id,
                       json.dumps([{"chunk_id": c, "grade": "C", "rrf": 0.01} for c in candidates]))
    return await report(client, trace_id, cited_chunk_ids=[FIN], feedback_type=kind)


def reviewer(client, feedback_id, who="fin"):
    path, sent = f"/admin/v1/feedback/{feedback_id}", headers(LOGIN.get(who, who))

    async def patch(status=200, **body):
        response = await client.patch(path, headers=sent, json=body)
        assert response.status_code == status, response.text
        return response.json()

    async def get():
        return (await client.get(path, headers=sent)).json()
    return patch, get


async def stored(conn, feedback_id):
    row = await conn.fetchrow("SELECT evidence_label, useful_chunk_ids, labeled_by, labeled_at FROM answer_feedback WHERE feedback_id = $1", uuid.UUID(feedback_id))
    return tuple(row)


def test_a_label_and_the_useful_chunks_are_kept_in_the_report_row(app_account):
    async def run(client, conn):
        feedback_id = await labeled(conn, client, FIN, ALL)
        patch, get = reviewer(client, feedback_id)
        first = await get()
        assert (first["evidence_label"], first["useful_chunk_ids"], first["labeled_by"], first["labeled_at"]) == (None,) * 4
        assert [(c["chunk_id"], c["doc_id"]) for c in first["candidates"]] == [(FIN, "T-FIN"), (ALL, "T-ALL")] and all(c["title"] and c["section_path"] is not None for c in first["candidates"])
        await drain()
        before = await conn.fetchval(AUDITS + " WHERE action NOT IN ('doc_view', 'acl_denied')")
        done = await patch(evidence_label="partial", useful_chunk_ids=[ALL, FIN])
        me = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", LOGIN["fin"])
        label, useful, by, at = await stored(conn, feedback_id)
        assert (label, useful, by) == ("partial", [FIN, ALL], me) and done["labeled_at"].endswith("+09:00") and done["labeled_by"] == str(me) and done["useful_chunk_ids"] == [FIN, ALL]
        await patch(evidence_label="partial", useful_chunk_ids=[FIN, ALL])
        assert (await stored(conn, feedback_id))[3] == at  # 같은 값은 바뀐 것이 아님
        await patch(useful_chunk_ids=[])
        assert (await stored(conn, feedback_id))[:2] == ("partial", [])
        await patch(useful_chunk_ids=None)
        assert (await stored(conn, feedback_id))[:2] == ("partial", None)
        await patch(evidence_label=None)
        assert await stored(conn, feedback_id) == (None,) * 4
        await drain()
        assert await conn.fetchval(AUDITS + " WHERE action NOT IN ('doc_view', 'acl_denied')") == before  # 표시는 신고 행에만
    app_account(run)


def test_a_like_and_a_finished_report_take_a_label_and_a_review_ends_without_one(app_account):
    async def run(client, conn):
        patch, _ = reviewer(client, await labeled(conn, client, FIN, kind="like"))
        assert (await patch(evidence_label="sufficient", useful_chunk_ids=[FIN]))["evidence_label"] == "sufficient"
        patch, _ = reviewer(client, await labeled(conn, client, FIN))
        assert (await patch(review_status="resolved"))["evidence_label"] is None
        done = await patch(evidence_label="insufficient")
        assert (done["evidence_label"], done["useful_chunk_ids"], done["review_status"]) == ("insufficient", None, "resolved")
    app_account(run)


def test_a_chunk_the_reviewer_cannot_open_is_never_told(app_account):
    async def run(client, conn):
        feedback_id = await labeled(conn, client, HR, FIN, GONE)
        patch, get = reviewer(client, feedback_id)
        wide, see_all = reviewer(client, feedback_id, "chief")
        assert [c["chunk_id"] for c in (await get())["candidates"]] == [FIN] and [c["chunk_id"] for c in (await see_all())["candidates"]] == [HR, FIN]
        answers = [await patch(422, evidence_label="partial", useful_chunk_ids=[FIN, other]) for other in (HR, GONE, "T-ALL::v1.0::c001", "없는 번호")]
        assert len({json.dumps(a["error"] | {"trace_id": None}, sort_keys=True) for a in answers}) == 1 and HR not in json.dumps(answers)
        assert await stored(conn, feedback_id) == (None,) * 4
        await wide(evidence_label="sufficient", useful_chunk_ids=[HR, FIN])
        assert (await get())["useful_chunk_ids"] == [FIN]
        # 못 여는 조각이 남아 있어도 이 사람이 보는 것은 없을 때와 같음
        for sent in ([], None, [FIN], []):
            assert (await patch(useful_chunk_ids=sent))["useful_chunk_ids"] == sent and (await get())["useful_chunk_ids"] == sent
            assert HR in (await stored(conn, feedback_id))[1] and sorted((await see_all())["useful_chunk_ids"]) == sorted({HR, *(sent or ())})
    app_account(run)


@pytest.mark.parametrize("body", [{"evidence_label": "good"}, {"useful_chunk_ids": [FIN]}, {"evidence_label": None, "useful_chunk_ids": [FIN]}, {"evidence_label": "partial", "useful_chunk_ids": [None]},
                                  {"evidence_label": "partial", "useful_chunk_ids": ["x"] * 101}, {"labeled_by": None}, {}])
def test_a_wrong_label_is_refused(app_account, body):
    async def run(client, conn):
        feedback_id = await labeled(conn, client, FIN)
        patch, _ = reviewer(client, feedback_id)
        await patch(422, **body)
        assert await stored(conn, feedback_id) == (None,) * 4
    app_account(run)


def test_a_report_without_its_answer_has_no_candidates(app_account, test_dsn):
    async def run(client, conn):
        feedback_id = await labeled(conn, client, FIN)
        patch, get = reviewer(client, feedback_id)
        await patch(evidence_label="sufficient", useful_chunk_ids=[FIN])
        await conn.execute("TRUNCATE answer_run")  # 보관 날이 지나 지워짐
        assert ((await get())["candidates"], (await get())["useful_chunk_ids"]) == ([], [FIN])
        parsed = await asyncpg.connect(test_dsn)
        await parsed.execute("SET ROLE rag_app")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await parsed.fetch("SELECT * FROM answer_run")
        await parsed.close()
    app_account(run)


@pytest.mark.parametrize("other, prepare", [(HR, None), (ALL, "UPDATE document_version SET effective_to = current_date - 1 WHERE doc_id = 'T-ALL'")])
def test_none_of_them_speaks_only_of_what_was_shown(app_account, other, prepare):
    """후보 가운데 이 검수자에게 보이지 않은 것이 있으면(다른 부서, 답한 뒤 만료) `[]` 이 그것까지 틀렸다는 말이 되지 않음."""
    async def run(client, conn):
        feedback_id = await labeled(conn, client, FIN, other)
        try:
            if prepare:
                await conn.execute(prepare)
            await conn.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('training_data', '{\"enabled\": true}')")
            taught = lambda: conn.fetchval("SELECT jsonb_path_query_array(candidates, '$[*].useful')::text FROM fn_training_answers() WHERE evidence_label = 'insufficient'")
            patch, get = reviewer(client, feedback_id)
            assert [c["chunk_id"] for c in (await get())["candidates"]] == [FIN]
            assert (await patch(evidence_label="insufficient", useful_chunk_ids=[]))["useful_chunk_ids"] == [] == (await get())["useful_chunk_ids"]
            assert json.loads(await taught()) == [None, None]
            if prepare is None:  # 모두 본 검수자의 같은 말
                wide, _ = reviewer(client, feedback_id, "chief")
                await wide(useful_chunk_ids=[])
                assert json.loads(await taught()) == [False, False]
            await patch(useful_chunk_ids=None)
            assert (await get())["useful_chunk_ids"] is None
        finally:
            await conn.execute("DELETE FROM system_setting WHERE setting_key = 'training_data'; UPDATE document_version SET effective_to = NULL WHERE doc_id = 'T-ALL'; DELETE FROM answer_feedback")
    app_account(run)

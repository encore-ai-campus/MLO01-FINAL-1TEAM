"""올릴 때 부딪치는 조항 찾기(진짜 워커)와 담당자의 답 · 검수 화면(`/admin/v1/conflicts/candidates`)."""
import asyncio
import json
import time

import asyncpg
import pytest
from feature_rules import feature_rules
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import CONFLICTS, DOCUMENTS, uid, world

from rag_pipeline import conflict_check
from rag_shared import metrics
from rag_shared.policy_settings.document_conflicts import DEFAULT_DOCUMENT_CONFLICTS

CANDIDATES = CONFLICTS + "/candidates"
NOTE = "숫자가 다른 조항만 자동으로 찾습니다. 찾은 것이 없어도 충돌이 없다는 뜻은 아닙니다."


def meal(price, more="") -> str:
    return f"## 제3조 (식대)\n평일 점심 식대는 1일 {price} 한도로 지원한다.\n{more}"


TEN, TWELVE = meal("1만 원"), meal("12,000원")


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


async def on_upload(w, value) -> None:
    await w.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_conflicts', $1::jsonb)"
                          " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value",
                          DEFAULT_DOCUMENT_CONFLICTS.model_copy(update={"on_upload": value}).model_dump_json())


async def listed(w, actor="admin", **params) -> list[dict]:
    status, out = await w.call(actor, "GET", CANDIDATES, **params)
    assert status == 200 and out["conflicts_note"] == NOTE, out
    return out["candidates"]


async def only(w, actor="admin") -> str:
    [candidate] = await listed(w, actor)
    return candidate["task_id"]


async def note(w, status) -> str | None:
    """할 일에 적힌 메모. 감사가 남는 답이면 까닭은 감사에만."""
    return await w.owner.fetchval("SELECT decision_note FROM review_task WHERE task_type = 'knowledge_candidate' AND status = $1", status)


async def two(w, **second) -> None:
    await w.publish("FIN-9", dept="FIN", body=TWELVE)
    await w.publish("HR-27", **{"dept": "HR", "body": TEN, **second})


async def current(w, doc_id):
    return await w.owner.fetchval("SELECT current_version_id::text FROM document WHERE doc_id = $1", doc_id)


def test_the_two_clauses_are_shown_side_by_side_and_a_yes_becomes_a_pair():
    async def steps(w):
        await two(w)
        [candidate] = await listed(w)
        assert [d["doc_id"] for d in candidate["documents"]] == ["FIN-9", "HR-27"] and candidate["kinds"] == ["금액"] and candidate["created_at"].endswith("+09:00")
        assert await listed(w, doc_id="FIN-9") == [candidate] and await listed(w, doc_id="FIN") == []
        path = f"{CANDIDATES}/{candidate['task_id']}"
        status, shown = await w.call("hr", "GET", path)
        assert status == 200 and shown["status"] == "pending"
        [match] = shown["matches"]
        assert [(line["doc_id"], line["text"], line["table_header"]) for line in match["lines"]] == [
            ("FIN-9", "평일 점심 식대는 1일 12,000원 한도로 지원한다.", None), ("HR-27", "평일 점심 식대는 1일 1만 원 한도로 지원한다.", None)]
        assert [(a["doc_id"], a["via"], a["version_id"]) for a in await w.audits("doc_view")] == [(doc, "conflict", await current(w, doc)) for doc in ("FIN-9", "HR-27")]
        payload = await w.owner.fetchval("SELECT payload_json::text FROM review_task WHERE target_type = 'version_pair'")
        assert not any(word in payload for word in ("식대", "12,000", "규정"))
        status, pair = await w.call("admin", "POST", path + "/approve", {"reason": "식대 기준이 다름"})
        assert status == 200 and [d["clause"] for d in pair["documents"]] == ["제3조", "제3조"] and pair["priority"] == "setting"
        [audit] = await w.audits("relation_update")
        assert audit["task_id"] == candidate["task_id"] and audit["assertion_id"] == pair["conflict_id"] and audit["reason"] == "식대 기준이 다름" and await note(w, "approved") is None
        assert await w.refused("admin", "POST", path + "/approve") == await w.refused("admin", "POST", path + "/reject") == (409, "CANDIDATE_DECIDED")
        assert await listed(w) == [] and [t[1:] for t in await w.tasks("version_pair")] == [("approved", "numbers_differ")]
        await w.publish("HR-27", body=meal("9천 원"))  # 등록한 쌍은 찾지 않고 "다시 확인"만
        assert await listed(w) == [] and [t[1] for t in await w.tasks("conflict_pair")] == ["pending"]
    go(steps)


def test_a_no_holds_until_one_of_the_two_lines_changes():
    async def steps(w):
        await two(w)
        assert (await w.call("fin", "POST", f"{CANDIDATES}/{await only(w)}/reject", {"note": "범위가 다름"}))[1]["status"] == "rejected"
        assert not await w.audits("relation_update") and await note(w, "rejected") == "범위가 다름"
        other = "\n## 제4조 (회식)\n회식비는 분기마다 3만 원이다.\n"
        await w.publish("HR-27", body=TEN + other)  # 같은 줄, 다른 조가 더해짐
        await w.publish("FIN-9", body=TWELVE + "\n## 제9조 (기록)\n기록은 남긴다.\n")  # 상대 쪽에서 올려도
        assert await listed(w) == []
        await w.publish("HR-27", body=meal("1만 5천 원") + other)
        assert len(await listed(w)) == 1
    go(steps)


@pytest.mark.parametrize("mine, theirs, found", [
    ({"allowed": ("SLS",), "dept": "SLS"}, {"allowed": ("CX",), "dept": "CX"}, False),  # 부서 세칙끼리는 독자적
    ({"allowed": ("SLS", "FIN"), "dept": "SLS"}, {"allowed": ("FIN",), "dept": "FIN"}, True),
    ({"allowed": ("ALL_EMP",), "dept": "HR"}, {"allowed": ("SLS",), "dept": "SLS"}, True),
    ({"dept": "HR", "body": meal("12,000원 또는 1만 원")}, {}, False),  # 값이 하나라도 겹침
    ({"dept": "HR", "body": meal("10%")}, {}, False),  # 종류가 다름
    ({"dept": "HR", "doc_type": "ojt_guide"}, {}, False), ({"dept": "HR"}, {"doc_type": "ojt_guide"}, False),
    ({"dept": "HR", "pack": "ecommerce"}, {}, False), ({"dept": "HR", "pack": "base"}, {}, True),
])
def test_which_documents_and_lines_are_compared(mine, theirs, found):
    async def steps(w):
        await w.publish("X-1", **{"dept": "FIN", "body": TWELVE, **theirs})
        await w.publish("X-2", **{"body": TEN, **mine})
        assert bool(await listed(w, "company_admin")) is found
    go(steps)


def test_a_grade_a_document_is_neither_compared_nor_shown():
    async def steps(w):
        await two(w)
        path = f"{CANDIDATES}/{await only(w)}"
        await w.access("FIN-9", "A", "FIN")
        for actor in ("admin", "company_admin", "hr", "fin"):
            assert await listed(w, actor) == [] and await w.refused(actor, "GET", path) == (404, "NOT_FOUND") == await w.refused(actor, "POST", path + "/reject")
        await w.publish("HR-27", body=meal("9천 원"))  # 상대가 A급
        await w.publish("FIN-9", body=meal("8천 원"))  # 올린 쪽이 A급
        assert len(await w.tasks("version_pair")) == 1
    go(steps)


def test_nobody_learns_of_a_document_they_cannot_see():
    """다른 부서의 B급과 부딪침: 담당자 · 검수자 · 기본 ADMIN 의 응답이 후보가 없을 때와 같고, `hold` 여도 게시됨. 볼 수 있는 전사 관리자에게만 뜸."""
    async def steps(w):
        await on_upload(w, "hold")
        await w.publish("FIN-9", dept="FIN", body=TWELVE, allowed=("FIN",))
        await w.publish("HR-27", dept="HR", body=TEN, uploader="hr")
        assert await current(w, "HR-27") is not None and await listed(w, "hr") == [] and await listed(w, "admin") == [] and len(await listed(w, "company_admin")) == 1
        path = f"{CANDIDATES}/{await only(w, 'company_admin')}"
        assert await w.refused("hr", "GET", path) == (404, "NOT_FOUND")
        assert await w.refused("admin", "GET", path) == (404, "NOT_FOUND")
        version = await w.publish("HR-27", body=meal("9천 원"), review=True, uploader="hr")
        diff = f"{DOCUMENTS}/HR-27/versions/{version}/diff"
        assert [(await w.call(actor, "GET", diff))[1]["conflicts"] != [] for actor in ("hr", "admin", "company_admin")] == [False, False, True]
        assert (await w.call("hr", "GET", diff))[1]["conflicts_note"] == NOTE
    go(steps)


def test_calling_a_candidate_with_an_unseen_document_is_audited():
    async def steps(w):
        await w.publish("MEAL-1", dept="FIN", body=TEN)
        await w.publish("MEAL-2", dept="SLS", allowed=["SLS"], body=TWELVE)
        w.set(feature_permissions=feature_rules(("DEPT_MANAGER", "all", ["review_knowledge"])))
        task = await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_type = 'version_pair'")
        for method, tail in (("GET", ""), ("POST", "/approve"), ("POST", "/reject")):
            for number, found in ((task, [("hr", "MEAL-2", "dept_forbidden")]), (uid("none"), [])):
                assert await w.refused("hr", method, f"{CANDIDATES}/{number}{tail}") == (404, "NOT_FOUND")
                assert await w.denied() == found, tail
    go(steps)


@pytest.mark.parametrize("setting, held, tasks", [("off", False, 0), ("notify", False, 1), ("hold", True, 1)])
def test_what_the_company_chose_happens_on_a_find(setting, held, tasks):
    async def steps(w):
        await on_upload(w, setting)
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        assert await current(w, "FIN-9") is not None  # 부딪치는 것이 없으면 늘 게시
        await w.publish("HR-27", dept="HR", body=TEN)
        assert (await current(w, "HR-27") is None) is held and len(await w.tasks("version_pair")) == tasks
        reason = await w.owner.fetchval("SELECT review_reason FROM document WHERE doc_id = 'HR-27'")
        assert reason == ("manual_review" if held else None)
    go(steps)


@pytest.mark.parametrize("setting", ["notify", "hold"])
@pytest.mark.parametrize("trouble", ["error", "slow_sql", "slow_count"])
def test_an_unfinished_check_never_loses_the_upload(setting, trouble, monkeypatch, caplog):
    async def steps(w):
        await on_upload(w, setting)
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        if trouble == "slow_count":
            monkeypatch.setattr(conflict_check, "CHECK_LIMIT_S", 0.3)
            real = conflict_check._places
            monkeypatch.setattr(conflict_check, "_places", lambda *a: time.sleep(0.4) or real(*a))
        else:
            monkeypatch.setattr(conflict_check, "CHECK_LIMIT_S", 0.2)
            monkeypatch.setattr(conflict_check, "_ANSWERED_SQL", "SELECT 1 / 0, $1::text" if trouble == "error" else "SELECT pg_sleep(20), $1::text")
        before = metrics.CONFLICT_CHECK_UNFINISHED._value.get()
        await w.publish("HR-27", dept="HR", body=TEN)
        assert (await current(w, "HR-27") is None) is (setting == "hold") and await w.tasks("version_pair") == []
        assert metrics.CONFLICT_CHECK_UNFINISHED._value.get() == before + 1
        [record] = [r for r in caplog.records if getattr(r, "event", None) == "conflict_check.not_finished"]
        assert record.code == {"error": "DivisionByZeroError", "slow_sql": "QueryCanceledError", "slow_count": "TimeoutError"}[trouble]
    go(steps)


def test_a_lost_connection_is_a_job_to_run_again_not_a_failed_check(monkeypatch):
    async def steps(w):
        async def lost(*args):
            raise asyncpg.ConnectionDoesNotExistError("gone")
        monkeypatch.setattr(conflict_check, "_find", lost)
        job = await w.queue("HR-27", dept="HR", body=TEN)
        await w.run()
        assert await w.owner.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1::uuid", job) == "pending"
    go(steps)


def test_a_waiting_version_shows_its_candidate_in_the_review_and_in_the_list_after_approval():
    async def steps(w):
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        await w.publish("HR-27", dept="HR", body=meal("12,000원"))
        version = await w.publish("HR-27", body=TEN, review=True, uploader="hr")
        assert await listed(w) == []
        status, diff = await w.call("admin", "GET", f"{DOCUMENTS}/HR-27/versions/{version}/diff")
        assert status == 200, diff
        [candidate] = diff["conflicts"]
        assert [line["text"] for line in candidate["matches"][0]["lines"]] == [f"평일 점심 식대는 1일 {price} 한도로 지원한다." for price in ("12,000원", "1만 원")]
        assert sorted((a["doc_id"], a["via"]) for a in await w.audits("doc_view")) == [("FIN-9", "conflict"), ("HR-27", "review_diff")]
        path = f"{CANDIDATES}/{candidate['task_id']}"
        assert await w.refused("admin", "POST", path + "/approve") == (409, "NOT_PUBLISHED")
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/HR-27/versions/{version}/approve")
        assert status == 202, out
        await w.run()
        assert await only(w) == candidate["task_id"] and (await w.call("admin", "POST", path + "/approve"))[0] == 200
    go(steps)


def test_a_no_can_be_given_while_the_version_waits():
    async def steps(w):
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        await w.publish("HR-27", dept="HR", body=TEN, review=True, uploader="hr")
        task = await w.owner.fetchval("SELECT task_id::text FROM review_task WHERE target_type = 'version_pair'")
        assert await w.refused("cx", "POST", f"{CANDIDATES}/{task}/reject") == (404, "NOT_FOUND")  # 맡지 않음
        assert (await w.call("hr", "POST", f"{CANDIDATES}/{task}/reject"))[0] == 200
    go(steps)


def test_a_waiting_version_is_hidden_from_who_could_not_read_its_header():
    """문서는 그 뒤 전 직원에게 열렸어도 대기 판의 머리말은 인사팀만: 후보에 답할 수도, 상세로 볼 수도 없음."""
    async def steps(w):
        await w.publish("FIN-9", dept="FIN", body=TWELVE)
        await w.publish("HR-27", dept="HR", body=meal("12,000원"), allowed=("HR",))
        await w.publish("HR-27", body=TEN, review=True, uploader="hr")
        await w.access("HR-27", "C")
        path = f"{CANDIDATES}/{await w.owner.fetchval("SELECT task_id::text FROM review_task WHERE target_type = 'version_pair'")}"
        assert await w.refused("fin", "POST", path + "/reject") == (404, "NOT_FOUND") and await w.denied() == [("fin", "HR-27", "dept_forbidden")]
        assert {await w.refused(actor, "GET", path) for actor in ("fin", "hr", "admin")} == {(404, "NOT_FOUND")}  # 대기 판의 두 줄은 검수 화면에만
        assert (await w.call("hr", "POST", path + "/reject"))[0] == 200
    go(steps)


def test_two_people_saying_yes_at_once_make_one_pair():
    async def steps(w):
        await two(w)
        path = f"{CANDIDATES}/{await only(w)}/approve"
        assert sorted([status for status, _ in await asyncio.gather(*(w.call(actor, "POST", path) for actor in ("admin", "company_admin")))]) == [200, 409]
        assert len(await w.rows("FIN-9", "HR-27")) == 2 and len(await w.audits("relation_update")) == 1
    go(steps)


def test_registering_a_pair_and_approving_its_candidate_at_once_never_deadlocks():
    async def steps(w):
        await two(w)
        for n in range(5):
            task_id = await only(w)
            got = await asyncio.gather(
                w.call("admin", "POST", CONFLICTS, {"doc_ids": ["FIN-9", "HR-27"]}),
                w.call("company_admin", "POST", f"{CANDIDATES}/{task_id}/approve"),
            )
            statuses = sorted(status for status, _ in got)
            assert statuses in ([200, 409], [201, 409]), got
            assert len([r for r in await w.rows("FIN-9", "HR-27") if r[3]]) == 2
            cid = await w.owner.fetchval("SELECT assertion_id FROM knowledge_assertion WHERE subject_key = 'FIN-9' AND object_key = 'HR-27' AND status = 'approved'")
            assert (await w.call("company_admin", "POST", f"{CONFLICTS}/{cid}/revoke", {"reason": "반복"}))[0] == 200
            await w.publish("HR-27", body=meal(f"{8 + n}천 원"))
    go(steps)


def test_an_answer_waits_for_the_one_being_given():
    async def steps(w):
        await two(w)
        task = await only(w)
        async with w.owner.transaction():
            await w.owner.execute("UPDATE review_task SET status = 'rejected', decided_at = now() WHERE task_id = $1::uuid", task)
            late = asyncio.create_task(w.refused("admin", "POST", f"{CANDIDATES}/{task}/reject"))
            async with asyncio.timeout(10):
                while not await w.owner.fetchval("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock')"):
                    await asyncio.sleep(0.02)
        assert await late == (409, "CANDIDATE_DECIDED")
    go(steps)


def test_only_a_person_who_keeps_both_documents_sets_the_priority():
    async def steps(w):
        await two(w)
        path = f"{CANDIDATES}/{await only(w)}/approve"
        assert (await w.refused("hr", "POST", path, {"priority": "document", "priority_doc_id": "HR-27"}))[0] == 403
        assert (await w.call("hr", "POST", path, {"clauses": ["", "제3조"]}))[0] == 200
        assert await w.refused("emp", "GET", CANDIDATES) == (403, "ROLE_REQUIRED")
    go(steps)


def test_a_version_that_comes_back_brings_its_unanswered_candidate():
    async def steps(w):
        await two(w)
        first = await only(w)
        await w.publish("HR-27", body=meal("12,000원"))
        assert await listed(w) == []
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/HR-27/rollback", {"current_version_id": await current(w, "HR-27"), "reason": "되돌림"})
        assert status == 202, out
        await w.run()
        assert await only(w) == first
    go(steps)


def test_clauses_that_do_not_fit_become_the_whole_document():
    async def steps(w):
        await two(w)
        path = " & ".join(f"제{n}조" for n in range(100, 140))
        await w.owner.execute("UPDATE chunk SET section_path = $1 WHERE doc_id = 'FIN-9'", path)
        status, pair = await w.call("admin", "POST", f"{CANDIDATES}/{await only(w)}/approve")
        assert status == 200 and [d["clause"] for d in pair["documents"]] == ["", "제3조"]
    go(steps)


def test_a_line_masked_after_the_find_is_left_out():
    async def steps(w):
        await two(w)
        await w.owner.execute("UPDATE chunk SET content = replace(content, '12,000원', '[가림]') WHERE doc_id = 'FIN-9'")
        assert (await w.call("admin", "GET", f"{CANDIDATES}/{await only(w)}"))[1]["matches"] == [] and not await w.audits("doc_view")
    go(steps)


def test_the_weights_are_made_from_the_current_rules_without_grade_a():
    async def steps(w):
        await two(w)
        await w.publish("SEC-1", dept="FIN", body="## 제1조\n비밀번호를 바꾼다.\n")
        await w.access("SEC-1", "A", "FIN")
        await w.worker.conflict_weights.refresh(w.pipe)
        weights = w.worker.conflict_weights.now
        assert weights.lines >= 2 and "식대" in weights.seen and "비밀" not in weights.seen
    go(steps)


def test_the_hold_looks_at_what_the_uploader_could_see_when_the_upload_was_taken_in():
    async def steps(w):
        await on_upload(w, "hold")
        await w.publish("FIN-9", dept="FIN", body=TWELVE, allowed=("FIN", "SLS"))
        job = await w.queue("SLS-1", dept="SLS", body=TEN, uploader="sls")
        kept = json.loads(await w.owner.fetchval("SELECT restore_payload::text FROM pipeline_job WHERE job_id = $1::uuid", job))
        assert set(kept) == {"uploader_view"} and str(uid("sls")) not in json.dumps(kept)
        await w.owner.execute("UPDATE user_account SET dept_code = 'CX' WHERE user_id = $1", uid("sls"))  # 접수한 뒤 바뀐 것은 안 들음
        await w.run()
        assert await current(w, "SLS-1") is None
        await w.owner.execute("UPDATE user_account SET dept_code = 'SLS' WHERE user_id = $1", uid("sls"))
        w.unknown.add("sls")  # 범위를 적지 않은 옛 접수: 검수로 돌리지 않고 후보만
        await w.publish("SLS-2", dept="SLS", body=meal("9천 원"), allowed=("SLS",), uploader="sls")
        assert await current(w, "SLS-2") is not None and [t[0].split()[1] for t in await w.tasks("version_pair")].count("FIN-9") == 2
        await w.publish("CX-1", dept="CX", body=meal("8천 원"), allowed=("CX",), uploader="cx")
        assert await current(w, "CX-1") is not None
        w.lent["cx"] = ("FIN",)  # 한시로 열린 부서의 문서도 볼 수 있음
        await w.publish("CX-2", dept="CX", body=meal("7천 원"), uploader="cx")
        assert await current(w, "CX-2") is None
    go(steps)


def test_documents_the_uploader_cannot_see_do_not_take_the_place_of_one_they_can(monkeypatch):
    """못 보는 문서가 더 닮아 자리를 다 채워도: 검수로 가고, 볼 수 있는 후보가 남음."""
    monkeypatch.setattr(conflict_check, "DOCS_PER_UPLOAD", 2)

    async def steps(w):
        for n in range(3):
            await w.publish(f"FIN-{n}", dept="FIN", body=meal(f"{n + 2}만 원"), allowed=("FIN",))
        await w.publish("COM-1", dept="COMMON", body="## 제3조 (식대)\n평일 점심 식대는 1일 12,000원 한도로 직원에게 준다.\n")
        before = len(await w.tasks("version_pair"))
        await on_upload(w, "hold")
        await w.publish("HR-27", dept="HR", body=TEN, uploader="hr")
        assert await current(w, "HR-27") is None
        others = [t[0].split()[1] for t in await w.tasks("version_pair")][before:]
        assert len(others) == 2 and "COM-1" in others
        w.unknown.add("hr")
        await w.publish("HR-28", dept="HR", body=TEN, uploader="hr")  # 범위를 모르면 전 직원에게 열린 것부터 담고, 검수로는 안 돌림
        assert await current(w, "HR-28") is not None and "COM-1" in [t[0].split()[1] for t in await w.tasks("version_pair")][before + 2:]
    go(steps)


def test_the_payload_has_the_agreed_items_only():
    async def steps(w):
        await two(w)
        payload = json.loads(await w.owner.fetchval("SELECT payload_json::text FROM review_task WHERE target_type = 'version_pair'"))
        assert set(payload) == {"docs", "versions", "found"} and payload["docs"] == ["FIN-9", "HR-27"]
        [item] = payload["found"]
        assert set(item) == {"kinds", "lines"} and {frozenset(line) for line in item["lines"].values()} == {frozenset(("chunk_id", "line", "sha256"))}
    go(steps)

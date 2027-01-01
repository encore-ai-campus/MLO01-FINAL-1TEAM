"""야간 사전 후보: 못 볼 사람에게 글이 새는 길(실제 PG). 문서를 보는 사람이 뽑은 뒤에 바뀌거나, 회사가 보기 · 전송 정책을 좁힌 때."""
import json
import random
from collections import Counter
from pathlib import Path

import pytest
from fakes import settings_snapshot
from test_api_ontology_admin import CONTENT_INCREMENT, _make_app
from test_api_rate_limits import http, role_pool
from test_jobs_candidates import ADMIN_UID, TASKS, World, apply_increment, item, job_logs, keep_process_dictionary, world  # noqa: F401

from rag_pipeline.worker_metrics import CHECKPOINTS_SQL
from rag_shared.llm_policy import EXTRACTION_FIELDS
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions

pytestmark = pytest.mark.usefixtures("job_logs")
SECRET = "45세 이상 대상자에게 비공개로 권하는 제도"
EVERYONE = {"roles": ["DEPT_MANAGER", "EMPLOYEE"]}
NEW_HIRES_SEE_NO_FORMS = {"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}, {"who": EVERYONE, "allowed_depts": ["ALL_EMP", "own_dept"]},
                                    {"who": {"roles": ["NEW_HIRE"]}, "allowed_depts": ["ALL_EMP"], "doc_types": ["official_policy", "ojt_guide"]}], "hide_answers_citing_levels": []}
ADMIN_SEES_OWN_DEPT = {"rules": [{"who": {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "allowed_depts": ["ALL_EMP", "own_dept"]}], "hide_answers_citing_levels": []}


class Screen:
    """검수 화면."""

    def __init__(self, client, actor="chief"):
        self.client, self.headers = client, {"x-actor": actor}

    async def listed(self):
        return {t["target_id"]: t for t in (await self.client.get(TASKS, headers=self.headers)).json()["candidates"]}

    async def decide(self, task_id, what="approve"):
        r = await self.client.post(f"{TASKS}/{task_id}/{what}", json={"reason": "아님"} if what == "reject" else {"note": "확인"}, headers=self.headers)
        return r.status_code, r.json().get("error", {}).get("detail", {}).get("reason")


async def on_screen(w, fn, view=None, *, actor="chief"):
    async with role_pool(w.db, "rag_app") as pool, http(app := _make_app(pool)) as client:
        if view:
            app.state.settings_snapshot = settings_snapshot(document_view_permissions=DocumentViewPermissions.model_validate(view))
        return await fn(Screen(client, actor))


async def ready(w):
    for increment in ("20261209_01_review_task_update_grant", CONTENT_INCREMENT):
        await apply_increment(w.owner, increment)
    await w.owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, role, status) VALUES ($1, 'ont_admin', '사전관리자', 'COMMON', 'admin', 'active')"
                          " ON CONFLICT (user_id) DO NOTHING", ADMIN_UID)


async def set_access(w, level, depts, doc_id="CAND-1"):
    await w.owner.execute("UPDATE document SET security_level = $2, allowed_depts = $3 WHERE doc_id = $1", doc_id, level, list(depts))


async def term(w, name):
    row = await w.owner.fetchrow("SELECT is_active, security_level, allowed_depts, synonyms FROM ontology_concept WHERE canonical_term = $1", name)
    return tuple(row) if row else None


async def view_setting(w, value):
    await w.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_view_permissions', $1::jsonb)", json.dumps(value))


ALL, HR, FIN = ("C", ("ALL_EMP",)), ("B", ("HR",)), ("B", ("FIN",))


@pytest.mark.parametrize("before,after,ok", [(HR, ALL, False), (HR, FIN, False), (HR, ("B", ("HR", "FIN")), False), (ALL, ("D", ("PUBLIC",)), False),
                                             (ALL, HR, True), (("B", ("HR", "FIN")), HR, True), (HR, HR, True)])
def test_a_new_term_is_not_approved_for_people_who_could_not_see_its_document_then(world, before, after, ok):
    async def go(w):
        await ready(w)
        await w.doc("CAND-1", "희망퇴직은 45세 이상 대상자에게 비공개로 권한다.", level=before[0], allowed=before[1], dept="HR")
        w.reply = lambda asked: [item("희망퇴직", description=SECRET)]
        assert (await w.run()).done == 1
        old = str(await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_type = 'concept'"))
        await w.version("CAND-1", "v1.1", "희망퇴직은 인사팀에 문의한다.", level=before[0], allowed=before[1])
        await set_access(w, *after)

        async def approve(screen):
            return await screen.decide(old)
        assert await on_screen(w, approve) == ((200, None) if ok else (409, "SOURCE_ACCESS_CHANGED"))
        if ok:
            assert (await term(w, "희망퇴직"))[1:3] == (after[0], list(after[1]))
            return
        assert await term(w, "희망퇴직") is None and [t.target_id for t in await w.tasks()] != []
        # 새 판에서 다시 뽑힘: 승인할 수 없는 옛 후보가 대기 중이어도 버려지지 않고, 옛 후보는 사람이 반려할 때까지 남음
        w.reply = lambda asked: [item("희망퇴직", description="인사팀에 문의하는 제도")]
        got = await w.run()
        assert (got.done, got.dropped) == (1, {}) and len(await w.tasks()) == 2
        new = str(await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_type = 'concept' AND task_id <> $1::uuid", old))

        async def both(screen):
            return await screen.decide(new), await screen.decide(old, "reject")
        assert await on_screen(w, both) == ((200, None), (200, None))
        assert (await term(w, "희망퇴직"))[1:3] == (after[0], list(after[1]))
        assert await w.owner.fetchval("SELECT description FROM ontology_concept WHERE canonical_term = '희망퇴직'") == "인사팀에 문의하는 제도"
    world(go)


def test_only_one_candidate_that_can_be_approved_waits(world):
    async def go(w):
        await w.doc("CAND-1")
        w.reply = lambda asked: [item("지출결의서")]
        await w.run()
        await set_access(w, "D", ["PUBLIC"])
        for n, want in ((1, (1, {})), (2, (0, {"pending": 1}))):
            await w.version("CAND-1", f"v1.{n}", level="D", allowed=("PUBLIC",))
            got = await w.run()
            assert (got.done, got.dropped) == want
        spare = [t for t in await w.targets() if t != "지출결의서"]
        assert len(spare) == 1 and spare[0].startswith("지출결의서 #")
        # 안내대로 옛 후보를 반려하면 새 판의 후보는 그대로 나옴(재검토 P3-1). 새 범위의 후보를 반려하면 같은 말로 봄
        await w.owner.execute("UPDATE review_task SET status = 'rejected', decided_at = now()")
        await w.owner.execute("DELETE FROM review_task WHERE target_id = $1", spare[0])
        await w.version("CAND-1", "v1.25", level="D", allowed=("PUBLIC",))
        assert (await w.run()).done == 1 and await w.targets() == ["지출결의서"]
        await w.owner.execute("UPDATE review_task SET status = 'rejected', decided_at = now()")
        await w.version("CAND-1", "v1.3", level="D", allowed=("PUBLIC",))
        assert (await w.run()).dropped == {"rejected_before": 1}
    world(go)


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("new_version", [False, True])
@pytest.mark.parametrize("before,after,follows,stays", [
    (HR, ALL, True, HR), (HR, ("B", ("HR", "FIN")), True, HR), (ALL, ("D", ("PUBLIC",)), True, ALL),            # 넓어짐
    (ALL, HR, True, HR), (("B", ("HR", "FIN")), HR, True, HR), (("D", ("PUBLIC",)), ALL, True, ALL),           # 좁아짐
    (("B", ("HR", "FIN")), ("B", ("FIN", "LGL")), True, FIN), (HR, FIN, True, None)])                         # 옮김: 겹치는 부서만, 없으면 끔
def test_an_approved_term_is_not_widened_once_its_words_are_from_an_old_version(world, before, after, follows, stays, new_version, closed):
    """LLM 이 옛 판의 글로 쓴 설명은 새로 보게 된 사람에게 보이지 않음. 팩 · 사람의 용어와, 지금 판에서 뽑은 용어는 문서를 따라감."""
    async def go(w):
        await ready(w)
        await w.doc("CAND-1", "희망퇴직은 비공개로 권한다.", level=before[0], allowed=before[1], dept="HR")
        for source_type in ("pack", "manual"):
            await w.concept(f"CON-{source_type}", source_type, level=before[0], depts=before[1], source="CAND-1")
            await w.owner.execute("UPDATE ontology_concept SET source_type = $1 WHERE concept_id = $2", source_type, f"CON-{source_type}")
        w.reply = lambda asked: [item("희망퇴직", description=SECRET)]
        assert (await w.run()).done == 1

        async def approve(screen):
            [task] = (await screen.listed()).values()
            return await screen.decide(task["task_id"])
        assert await on_screen(w, approve) == (200, None)
        vid = await w.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'CAND-1'")
        if new_version:
            vid = await w.version("CAND-1", "v1.1", "희망퇴직은 인사팀에 문의한다.", level=before[0], allowed=before[1])
        if closed:
            await w.owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'CAND-1'")
        await set_access(w, *after)
        if closed:
            await w.owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'CAND-1'", vid)
        wide = (True, after[0], sorted(after[1]))

        async def now(name):
            on, level, depts, _ = await term(w, name)
            return on, level, sorted(depts)
        for name in ("pack", "manual"):
            got = await now(name)
            assert got == wide or closed and got == (True, before[0], sorted(before[1]))  # 닫힌 동안 넓어진 문서의 용어는 넓히지 않음(20261225_02)
        got = await now("희망퇴직")
        if not new_version:
            assert got == await now("pack")
        elif stays is None:
            assert got[0] is False and got[2] == list(before[1])
            await w.owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'CAND-1'")
            await w.owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'CAND-1'", vid)
            assert (await now("희망퇴직"))[0] is False  # 닫았다 열어도 켜지지 않음
        else:
            assert got == (True, stays[0], sorted(stays[1]))
    world(go)


async def add_term(w, concept_id, depts, words=(), *, source_type="manual", doc_id="CAND-1", kind="dict_candidate", term=None):
    """출처가 있는 용어와, 그 용어에 붙인 승인된 LLM 의 말들. `words` 는 말마다 읽은 판(모르면 None)."""
    await w.concept(concept_id, term or concept_id, *(f"{concept_id} 말{n}" for n in range(len(words))), level="B", depts=depts, source=doc_id)
    await w.owner.execute("UPDATE ontology_concept SET source_type = $1 WHERE concept_id = $2", source_type, concept_id)
    for n, version in enumerate(words):
        payload = {"op": "update", "origin": "llm", "values": {"synonyms": [f"{concept_id} 말{n}"]}, "before": {"synonyms": []}} | ({"source_version_id": str(version)} if version else {})
        await w.owner.execute("INSERT INTO review_task (task_type, target_type, target_id, status, payload_json) VALUES ($1, 'concept', $2, 'approved', $3::jsonb)", kind, concept_id, json.dumps(payload))


async def access_of(w):
    return {r[0]: (r[1], r[2], tuple(sorted(r[3]))) for r in await w.owner.fetch("SELECT concept_id, is_active, security_level, allowed_depts FROM ontology_concept WHERE status = 'approved'")}


@pytest.mark.parametrize("drawn", ["다른 문서", "같은 문서의 옛 판", "지금 판"])
def test_words_added_to_a_persons_term_stay_with_those_who_could_read_them(world, drawn):
    """재검토 P2-1. 추출 · 승인 · 넓히기를 실제로 지나감."""
    async def go(w):
        await ready(w)
        await w.doc("SRC-1", "희망퇴직 안내.", level="B", allowed=("HR",), dept="HR", uploaded=drawn != "다른 문서")
        await w.concept("CON-1", "희망퇴직", level="B", depts=("HR",), source="SRC-1")
        await w.concept("CON-2", "말없는용어", level="B", depts=("HR",), source="SRC-1")
        text = "희망퇴직 은 봉황계획 이라고도 한다."
        await (w.doc("CAND-1", text, level="B", allowed=("HR",), dept="HR") if drawn == "다른 문서" else w.version("SRC-1", "v1.1", text, level="B", allowed=("HR",)))
        w.reply = lambda asked: [item("봉황계획", known=[k["term"] for k in asked["known"]].index("희망퇴직") + 1)] if "봉황계획" in asked["text"] else []
        assert (await w.run()).done == 1

        async def approve(screen):
            return await screen.decide((await screen.listed())["CON-1"]["task_id"])
        assert await on_screen(w, approve) == (200, None)
        if drawn == "같은 문서의 옛 판":
            await w.version("SRC-1", "v1.2", "희망퇴직 안내.", level="B", allowed=("HR",))
        await set_access(w, *ALL, "SRC-1")
        got = await access_of(w)
        wide = (True, "C", ("ALL_EMP",))
        assert got["CON-2"] == wide and got["CON-1"] == (wide if drawn == "지금 판" else (True, "B", ("HR",)))
        assert (await term(w, "희망퇴직"))[3] == ["봉황계획"]
    world(go)


def test_a_term_follows_again_once_the_added_word_is_taken_out(world):
    async def go(w):
        await w.doc("CAND-1", level="B", allowed=("HR",))
        await add_term(w, "CON-1", ("HR",), [None])
        await w.owner.execute("UPDATE ontology_concept SET synonyms = '{}' WHERE concept_id = 'CON-1'")
        await set_access(w, *ALL)
        assert (await access_of(w))["CON-1"] == (True, "C", ("ALL_EMP",))
    world(go)


def test_a_document_moved_by_mistake_and_put_back_gets_its_terms_back(world):
    """재검토 P2-2."""
    async def go(w):
        old = await w.doc("CAND-1", level="B", allowed=("HR",))
        await w.version("CAND-1", "v1.1", level="B", allowed=("HR",))
        await add_term(w, "pack", ("HR",), source_type="pack")
        await add_term(w, "llm", ("HR",), [old], source_type="llm_approved")
        before = await access_of(w)
        await set_access(w, *FIN)
        assert await access_of(w) == {"pack": (True, "B", ("FIN",)), "llm": (False, "B", ("HR",))}
        await set_access(w, "B", ["FIN", "LGL"])
        assert (await access_of(w))["llm"][0] is False
        await set_access(w, *HR)
        assert await access_of(w) == before
        # 전사로 넓히며 되돌려도 켜지되 넓어지지는 않음
        await set_access(w, *FIN)
        await set_access(w, *ALL)
        assert (await access_of(w))["llm"] == (True, "B", ("HR",))
        # A급에서 내려온 것은 켜지 않음
        await set_access(w, "A", ["HR"])
        await set_access(w, *HR)
        assert not any(on for on, _, _ in (await access_of(w)).values())
    world(go)


SQL = Path(__file__).parents[2] / "infra/database"
SYNC = {"old": SQL / "proposals/v2.4/llm-term-access.rollback.sql", "new": SQL / "migrations/v2.1/20261230_02_llm_term_access.sql"}
STEPS = [HR, FIN, ("B", ("HR", "FIN")), ("B", ("FIN", "LGL")), ALL, ("D", ("PUBLIC",)), ("A", ("HR",))]


def people(level, depts):
    return frozenset(depts) if level in "AB" else frozenset(("HR", "FIN", "LGL")) | ({"회사 밖"} if level == "D" else set())


def test_terms_without_added_words_behave_as_before_on_any_walk(world):
    """앞 함수(20261225_02)와 새 함수를 같은 무작위 차례로 견줌(재검토의 F1). 붙인 말이 없는 용어는 한 번도 다르지 않고, 옛 말은 새 사람에게 넓어지지 않음."""
    async def go(w):
        both = ("HR", "FIN")
        versions = [await w.doc("CAND-1", level="B", allowed=both), *[await w.version("CAND-1", f"v1.{n}", level="B", allowed=both) for n in (1, 2)]]
        other = await w.doc("OTHER-1", level="B", allowed=both)
        await w.owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'CAND-1'", versions[0])
        for source_type in ("pack", "manual"):
            await add_term(w, source_type, both, source_type=source_type)
            await add_term(w, f"{source_type} narrow", ("HR",), source_type=source_type)
        words = {"other": [other], "first": [versions[0]], "second": [versions[1]], "two": versions[:2], "unknown": [None], "narrow words": [versions[0]]}
        for name, read in words.items():
            await add_term(w, name, ("HR",) if name.startswith("narrow") else both, read, source_type="llm_approved" if name == "first" else "manual")
        rng, wrong, compared, woke = random.Random(20261227), Counter(), Counter(), 0
        for _ in range(150):
            steps = [rng.choice(STEPS) if rng.random() < .55 else rng.choice([*versions, None, None]) for _ in range(9)]
            grade, trails = rng.random() < .3, {}
            for which, path in SYNC.items():
                tr = w.owner.transaction()
                await tr.start()
                await w.owner.execute(f"SET LOCAL ROLE rag_db_migrator; {path.read_text(encoding='utf-8')}; RESET ROLE;")
                if grade:
                    await w.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('document_terms', '{\"turn_on_after_grade_a\": true}')")
                doc, current, before, trails[which] = ("B", both), versions[0], await access_of(w), []
                for step in steps:
                    if isinstance(step, tuple):
                        await set_access(w, *step)
                        doc = step
                    else:
                        await w.owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'CAND-1'", step)
                        current = step
                    now = await access_of(w)
                    trails[which].append(now)
                    readers = people(*doc) if current and doc[0] != "A" else frozenset()
                    for name, (on, *access) in now.items():
                        compared[which] += 1
                        wrong[which, "문서보다 넓음"] += on and not people(*access) <= readers
                        if name in words and set(words[name]) != {current}:
                            wrong[which, "옛 말이 넓어짐"] += not people(*access) <= people(*before[name][1:])
                            woke += which == "new" and on and not before[name][0]
                    before = now
                await tr.rollback()
            for old, new in zip(trails["old"], trails["new"], strict=True):
                wrong["다름"] += sum(old[name] != new[name] for name in old if name not in words)
        assert wrong["다름"] == wrong["new", "문서보다 넓음"] == wrong["new", "옛 말이 넓어짐"] == 0 < wrong["old", "옛 말이 넓어짐"], dict(wrong)
        assert woke > 50 and compared["new"] == compared["old"] > 10_000
    world(go)


def test_grade_a_turns_the_term_off_as_before(world):
    async def go(w):
        await w.doc("CAND-1", level="B", allowed=("HR",))
        await add_term(w, "CON-1", ("HR",), [None], source_type="llm_approved", term="희망퇴직")
        await set_access(w, "A", ["HR"])
        assert (await term(w, "희망퇴직"))[0] is False
        await set_access(w, "C", ["ALL_EMP"])
        assert (await term(w, "희망퇴직"))[:3] == (False, "B", ["HR"])  # 뽑은 판을 모르는 용어도 넓히지 않음
    world(go)


def test_words_of_a_kind_some_people_do_not_see_are_not_added(world):
    """신입이 표준 양식을 못 보는 회사: 양식의 말이 누구나 보는 용어에 붙지 않음."""
    async def go(w):
        await ready(w)
        await w.concept("CON-CARD", "법인카드")
        await w.doc("CAND-1", "법인카드 는 임원카드 라고도 한다.", doc_type="standard_template")
        w.reply = lambda asked: [item("임원카드", known=1)]
        await view_setting(w, NEW_HIRES_SEE_NO_FORMS)
        got = await w.run()
        assert (got.done, got.dropped) == (0, {"wider_concept": 1})
        # 기본 설정에서 넣은 뒤 회사가 보기를 좁혔으면 승인에서 막음
        await w.owner.execute("DELETE FROM system_setting WHERE setting_key = 'document_view_permissions'")
        await w.version("CAND-1", "v1.1", "법인카드 는 임원카드 라고도 한다.")
        assert (await w.run()).done == 1

        async def approve(screen):
            return await screen.decide((await screen.listed())["CON-CARD"]["task_id"])
        assert await on_screen(w, approve, NEW_HIRES_SEE_NO_FORMS) == (409, "SOURCE_UNAVAILABLE")
        assert await on_screen(w, approve) == (200, None) and (await term(w, "법인카드"))[3] == ["임원카드"]
    world(go)


def test_an_admin_who_cannot_open_the_document_does_not_see_its_candidate(world):
    async def go(w):
        await ready(w)
        await w.doc("CAND-1", "희망퇴직은 45세 이상에게 권한다.", level="B", allowed=("HR",), dept="HR")
        await w.doc("CAND-2")
        w.reply = lambda asked: [item("희망퇴직" if "희망퇴직" in asked["text"] else "지출결의서", description=SECRET)]
        await w.run()
        await w.owner.execute("INSERT INTO review_task (task_type, target_type, target_id, payload_json) VALUES ('ontology_candidate', 'concept_request', 'HR 사람요청', $1::jsonb)",
                              json.dumps({"op": "create", "origin": "dept_manager", "values": {"concept_id": "CON-R", "canonical_term": "사람요청", "description": "뜻", "security_level": "B", "allowed_depts": ["HR"]}}))
        hidden = str(await w.owner.fetchval("SELECT task_id FROM review_task WHERE target_id = 'HR 희망퇴직'"))

        async def look(screen):
            found = set(await screen.listed())
            opened = (await screen.client.get(f"{TASKS}/{hidden}", headers=screen.headers)).status_code
            return found, opened, (await screen.decide(hidden))[0], (await screen.decide(hidden, "reject"))[0]
        assert await on_screen(w, look, ADMIN_SEES_OWN_DEPT, actor="admin") == ({"지출결의서"}, 404, 404, 404)
        assert await w.owner.fetchval("SELECT status FROM review_task WHERE task_id = $1::uuid", hidden) == "pending"
        # 문서가 넓어져 원문을 볼 수 있게 되어도, 뽑은 때 못 보던 글은 그대로 숨김
        await set_access(w, *ALL)
        assert (await on_screen(w, look, ADMIN_SEES_OWN_DEPT, actor="admin"))[1] == 404
        await set_access(w, *HR)
        found, opened, approved, _ = await on_screen(w, look)
        assert (found, opened, approved) == ({"지출결의서", "HR 희망퇴직", "HR 사람요청"}, 200, 200)
    world(go)


def test_only_terms_the_policy_opened_leave(world, tmp_path):
    async def go(w):
        await w.concept("CON-A", "반품물류", "역물류")
        await w.owner.execute("UPDATE ontology_concept SET knowledge_pack = 'ecommerce' WHERE concept_id = 'CON-A'")
        await w.concept("CON-D", "공개용어", level="D", depts=("PUBLIC",))
        await w.owner.execute("UPDATE ontology_concept SET knowledge_pack = 'it_service' WHERE concept_id = 'CON-D'")
        await w.concept("CON-C", "법인카드")
        await w.owner.execute("UPDATE ontology_concept SET knowledge_pack = 'it_service' WHERE concept_id = 'CON-C'")
        await w.doc("CAND-1")
        path = tmp_path / "policy.json"
        w.monkeypatch.setenv("LLM_BASE_URL", "http://llm.example/v1")
        w.monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", str(path))
        rule = {"provider": "compatible", "origin": "http://llm.example", "purposes": ["candidate_extraction"], "packs": ["it_service"], "grades": ["C"], "fields": sorted(EXTRACTION_FIELDS)}
        w.reply = lambda asked: [item("카드", known=1)]
        for n, (rules, want) in enumerate((([rule], ["법인카드"]), ([rule | {"grades": ["C", "D"]}], ["법인카드", "공개용어"]),
                                           ([rule, rule | {"packs": ["ecommerce"]}], ["법인카드", "반품물류"]), ([rule, rule | {"grades": ["D"]}], ["법인카드"])), 1):
            path.write_text(json.dumps({"rules": rules}))
            w.sent.clear()
            await w.version("CAND-1", f"v1.{n}")
            await w.owner.execute("DELETE FROM review_task")
            got = await w.run()
            assert got.terms_withheld == 3 - len(want) if len(want) < 3 else not hasattr(got, "terms_withheld")
            assert (got.stopped, got.done, [k["term"] for s in w.sent for k in s["known"]]) == (None, 1, want), rules
            assert [t.target_id for t in await w.tasks()] == ["CON-C"]  # 번호가 보낸 목록의 것
    world(go)


def test_what_is_not_a_term_of_the_text_is_dropped(world):
    async def go(w):
        await w.doc("CAND-1", "해외출장비정산 절차. EMAIL 로 보낸다.\n표 끝\n시작 말. 담당 홍길동 과장. 관리자 화면에서 정한다.\n지결 · 품의서 · 긴급품의 를 씁니다.\n")
        w.reply = lambda asked: [item("AI"), item("끝 시작"), item("홍길동 과장"), item("과장 홍길동"), item("해외출장비정산 절차. EMAIL 로 보낸다"), item("관리자 화면에서 정한다"),
                                 item("지결", description="http://evil.example 에서 다시 로그인"), item("품의서", description="<img src=x>"), item("EMAIL"), item("긴급품의")]
        got = await w.run()
        assert (got.done, got.dropped) == (2, {"not_in_text": 3, "personal": 1, "not_a_term": 2, "bad_value": 2})
        assert await w.targets() == ["email", "긴급품의"]
    world(go)


def test_a_document_open_to_many_departments_keeps_every_term(world):
    async def go(w):
        codes = [f"D{n:03d}" for n in range(26)]
        for code in codes:
            await w.owner.execute("INSERT INTO department (dept_code, default_name, layer_group) SELECT $1::varchar, $1::varchar, layer_group FROM department LIMIT 1", code)
        await w.doc("CAND-1", level="B", allowed=codes)
        await w.doc("CAND-2", level="B", allowed=codes[:25])
        w.reply = lambda asked: [item("지출결의서"), item("긴급품의")]
        got = await w.run()
        targets = await w.targets()
        assert (got.done, got.dropped, len(set(targets)), max(map(len, targets)) < 30) == (4, {}, 4, True)
    world(go)


def test_a_skipped_document_and_a_stopped_night_can_be_seen(world):
    async def go(w):
        async def age():
            return dict(await w.owner.fetch(CHECKPOINTS_SQL)).get("llm_candidates")
        await w.doc("CAND-1")
        w.reply = lambda asked: [item("지출결의서")]
        assert (await w.run()).docs == 1
        await w.owner.execute("UPDATE pipeline_checkpoint SET last_processed_at = now() - interval '2 days'")
        await w.setting(open_limit=1)
        await w.version("CAND-1", "v1.1")
        assert (await w.run()).stopped == "open_limit" and await age() > 86400  # 멈춰서 한 건도 못 본 밤은 돈 것으로 보이지 않음
        await w.setting(open_limit=500)
        await w.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level:', 'security_level: [') WHERE doc_version = 'v1.1'")
        got = await w.run()
        assert (got.docs, got.skipped) == (0, 1) and await age() < 60  # 더 볼 것이 없던 밤
    world(go)


def test_default_view_shows_every_kind_to_everyone():
    from rag_shared.concept_candidates import seen_by_everyone_who_sees
    assert seen_by_everyone_who_sees(DEFAULT_DOCUMENT_VIEW_PERMISSIONS, "standard_template")

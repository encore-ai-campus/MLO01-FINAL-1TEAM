"""답변 기록(계획 4절)을 실제 `rag_app` 권한의 앱으로: 답변 하나에 두 줄, 설정마다 남는 줄, 못 쓰면 답변도 나가지 않음."""
import asyncio
import dataclasses
import json
import logging
import re
import uuid
from urllib.parse import urlsplit

import asyncpg
import pytest
from fakes import FakeLLM
from integration_accounts import LOGIN
from integration_common import MIGRATIONS
from requester import headers
from test_api_search import _requester  # noqa: F401  (autouse 고정물)

from rag_api import main
from rag_api.audit import later
from rag_api.audit.later import drain
from rag_api.knowledge_engine import engine as engine_module
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.shared.llm import LLMFailed
from rag_shared.policy_settings import DEFAULTS

QUESTION = "출장비 정산 기준을 알려 주세요"
TABLES = {"audit": "SELECT count(*) FROM auth_audit_log WHERE action = 'qa_answer'", "run": "SELECT count(*) FROM answer_run",
          "pending": "SELECT count(*) FROM answer_pending"}


@pytest.fixture
def app_account(api, test_dsn, monkeypatch):
    """`api` 와 같되 앱이 실제 서비스 계정(`rag_app`)으로 붙고, 시작할 때 기록과 설정이 비어 있음."""
    parsed = urlsplit(test_dsn)
    monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@{parsed.hostname}:{parsed.port}").geturl())
    monkeypatch.setenv("SETTINGS_REFRESH_S", "0.05")

    async def clear():
        conn = await asyncpg.connect(test_dsn)
        await conn.execute("GRANT SELECT (login_id) ON user_account TO rag_app")  # 시험의 요청자 찾기(requester.py)만 씀
        await conn.execute("DELETE FROM auth_audit_log WHERE action = 'qa_answer'; TRUNCATE answer_run, answer_pending, answer_feedback;"
                           " DELETE FROM system_setting WHERE setting_key = 'answer_record'")
        await conn.close()
    asyncio.run(clear())
    yield api
    asyncio.run(clear())


async def ask(client, who="fin", **body):
    response = await client.post("/api/v1/qa/answers", json={"question": QUESTION, **body}, headers=headers(LOGIN[who]))
    assert response.status_code == 200, response.text
    return response.json()


async def refused(client):
    """기록을 못 쓴 답변: 503 이고 답변의 글이 하나도 없음."""
    response = await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
    error = response.json()["error"]
    assert response.status_code == 503 and response.json() == {
        "error": {"code": "SERVICE_UNAVAILABLE", "message": "잠시 뒤 다시 시도해 주세요.", "trace_id": error["trace_id"]}}
    return error["trace_id"]


async def set_mode(client, conn, mode, **values):
    """저장하고 앱이 그 판을 쓸 때까지."""
    value = DEFAULTS["answer_record"].model_dump(mode="json") | {"mode": mode} | values
    version = await conn.fetchval(
        "INSERT INTO system_setting (setting_key, setting_value) VALUES ('answer_record', $1::jsonb) ON CONFLICT (setting_key)"
        " DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1 RETURNING version", json.dumps(value))
    async with asyncio.timeout(5):
        while client._transport.app.state.settings_snapshot.policy_versions["answer_record"] != version:
            await asyncio.sleep(0.02)


async def counts(conn) -> dict[str, int]:
    await drain()
    return {name: await conn.fetchval(sql) for name, sql in TABLES.items()}


def failures(caplog, event="audit.write_failed"):
    return [r.code for r in caplog.records if getattr(r, "event", None) == event]


async def rows(conn, trace_id):
    await drain()
    audit = await conn.fetchrow("SELECT actor_user_id, target_user_id, ip_address, created_at, detail_json::text AS d FROM auth_audit_log"
                                " WHERE action = 'qa_answer' AND detail_json->>'trace_id' = $1", trace_id)
    run = await conn.fetchrow("SELECT answered_at, run::text AS r FROM answer_run WHERE trace_id = $1", trace_id)
    return audit, run


def test_one_answer_leaves_one_audit_line_and_one_run_without_text(app_account, caplog):
    async def run(client, conn):
        body = await ask(client)
        audit, kept = await rows(conn, body["trace_id"])
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
        uid = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", LOGIN["fin"])
        assert (audit["actor_user_id"], audit["target_user_id"], audit["ip_address"]) == (uid, None, "127.0.0.1")
        event, computed = json.loads(audit["d"]), json.loads(kept["r"])
        assert event["result"] == "answered" and abs((audit["created_at"] - kept["answered_at"]).total_seconds()) < 2
        assert {d["doc_id"] for d in event["docs"] if d["shown"]} == {e["doc_id"] for e in body["evidence"]}
        levels = dict(await conn.fetch("SELECT doc_id, security_level FROM document"))
        versions = dict(await conn.fetch("SELECT doc_id, current_version_id::text FROM document"))
        assert all((d["security_level"], d["version_id"]) == (levels[d["doc_id"]], versions[d["doc_id"]]) for d in event["docs"])
        (attempt,) = computed["attempts"]
        assert attempt["hits"]["keyword"] and attempt["hits"]["vector"] and {"total", "embed", "keyword", "vector", "hydrate"} <= set(attempt["ms"])
        assert [c["chunk_id"] for c in attempt["candidates"]][: len(computed["evidence"])] and set(computed["evidence"]) <= {
            c["chunk_id"] for c in attempt["candidates"]}
        assert all(c["grade"] == levels[c["chunk_id"].split("::")[0]] for c in attempt["candidates"])
        made = computed["versions"]
        assert set(made) == {"dictionary", "code", "prompt", "embedding", "data", "policy"}
        assert re.fullmatch("[0-9a-f]{16}", made["code"]) and made["data"].endswith("+09:00") and made["policy"]["active_packs"] >= 1
        everything = audit["d"] + kept["r"] + caplog.text
        texts = [QUESTION, *(s["text"] for s in body["answer"]), *(e["text"] for e in body["evidence"]), *(e["title"] for e in body["evidence"])]
        assert not [t for t in texts if len(t) > 3 and t in everything]
        assert not [v for v in (str(uid), LOGIN["fin"], "user") if v in kept["r"]] and str(uid) not in caplog.text
    app_account(run, llm=lambda cfg, *, approve=None: FakeLLM(lambda ids: {
        "status": "answered", "answer": [{"text": "합성 답변 문장입니다.", "citations": ids[:1]}]}, cfg=cfg))


def test_the_path_from_a_strange_answer_can_be_followed_in_the_record(app_account):
    """설계서 3.3 의 갈림길: 대체됐나 → 후보에 있나 → 근거에 들었나 → 부족으로 끝났나 → 문장이 빠졌나."""
    async def run(client, conn):
        answered = json.loads((await rows(conn, (await ask(client))["trace_id"]))[1]["r"])
        assert not answered["attempts"][0]["is_fallback"] and answered["llm_error"] is None  # 장애 아님
        ranked = [c["chunk_id"] for c in answered["attempts"][0]["candidates"]]
        assert len(ranked) > len(answered["evidence"]) and set(answered["evidence"]) == set(ranked[: len(answered["evidence"])])  # 고르지 않은 후보의 순위도 보임
        assert answered["sentences"] == {"written": 2, "kept": 1}  # 인용이 틀린 문장이 빠짐
        lost = json.loads((await rows(conn, (await ask(client, question="회사 근처 점심 맛집 추천해 줘"))["trace_id"]))[1]["r"])
        judged = lost["attempts"][-1]["judged"]
        assert judged["lacking"] and any(p["value"] is not None and p["value"] < p["min"] for p in judged["pieces"])
        assert lost["evidence"] == [] and lost["sentences"] is None
    app_account(run, llm=lambda cfg, *, approve=None: FakeLLM(lambda ids: {"status": "answered", "answer": [
        {"text": "맞는 문장.", "citations": ids[:1]}, {"text": "근거 없는 문장.", "citations": ["T-HR::v1::c001"]}]}, cfg=cfg))


@pytest.mark.parametrize("mode, left", [("all", {"audit": 2, "run": 2, "pending": 0}), ("feedback_only", {"audit": 0, "run": 0, "pending": 2}),
                                        ("off", {"audit": 0, "run": 0, "pending": 0})])
def test_each_mode_leaves_its_own_rows(app_account, mode, left):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        await ask(client)
        await ask(client, question="회사 근처 점심 맛집 추천해 줘")
        assert await counts(conn) == left
    app_account(run)


def test_an_answer_follows_the_setting_its_request_started_with(app_account):
    started, go_on = None, None

    class Waits(FakeLLM):
        async def parse(self, *args, **kwargs):
            started.set()
            await go_on.wait()
            return await super().parse(*args, **kwargs)

    async def run(client, conn):
        nonlocal started, go_on
        started, go_on = asyncio.Event(), asyncio.Event()
        await set_mode(client, conn, "feedback_only")
        answering = asyncio.create_task(ask(client))
        await asyncio.wait_for(started.wait(), 5)
        await set_mode(client, conn, "off")
        go_on.set()
        await answering
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}
        await ask(client)  # 다음 답변부터 바뀐 값
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 1}
    app_account(run, llm=lambda cfg, *, approve=None: Waits(cfg=cfg))


BREAK = {  # 못 쓰는 까닭 → 망가뜨리는 SQL, 되돌리는 SQL
    "guard_before_the_increment": ("DROP TRIGGER trg_v21_guard_audit_action ON auth_audit_log; CREATE FUNCTION old_guard() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN"
                                   " IF NEW.action = 'qa_answer' THEN RAISE EXCEPTION 'x' USING ERRCODE = '42501'; END IF; RETURN NEW; END $f$;"
                                   " CREATE TRIGGER old_guard BEFORE INSERT ON auth_audit_log FOR EACH ROW EXECUTE FUNCTION old_guard()",
                                   "DROP TRIGGER old_guard ON auth_audit_log; DROP FUNCTION old_guard(); CREATE TRIGGER trg_v21_guard_audit_action BEFORE INSERT ON"
                                   " auth_audit_log FOR EACH ROW EXECUTE FUNCTION v21_guard_audit_action()"),
    "no_table": ("ALTER TABLE answer_run RENAME TO answer_run_gone", "ALTER TABLE answer_run_gone RENAME TO answer_run"),
    "no_right": ("REVOKE INSERT ON answer_run FROM rag_app", "GRANT INSERT ON answer_run TO rag_app"),
}


@pytest.mark.parametrize("why", BREAK)
def test_an_answer_whose_record_cannot_be_written_is_refused_and_reported(app_account, caplog, why):
    async def run(client, conn):
        await ask(client)
        await conn.execute(BREAK[why][0])
        try:
            trace_id = await refused(client)
        finally:
            await conn.execute(BREAK[why][1])
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}  # 앞의 답변 것뿐. 한 줄만 남는 일도 없음
        (failed,) = [r for r in caplog.records if getattr(r, "event", None) == "audit.write_failed"]
        assert failed.trace_id == trace_id and failed.levelno == logging.ERROR and "qa_answer" in failed.getMessage()
    app_account(run)


@pytest.mark.parametrize("mode, kept", [("all", 1), ("feedback_only", 0), ("off", 0)])
@pytest.mark.parametrize("error, status", [(IndexUnavailable("x"), 503), (asyncpg.ConnectionDoesNotExistError("x"), 503), (RuntimeError("x"), 500)])
def test_an_answer_lost_after_the_evidence_left_is_recorded_as_failed(app_account, monkeypatch, error, status, mode, kept):
    async def run(client, conn):
        await set_mode(client, conn, mode)

        async def hints(self, *args, **kwargs):
            raise error
        monkeypatch.setattr(engine_module.KnowledgeEngine, "discoverable_hints", hints)
        response = await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        assert response.status_code == status
        assert await counts(conn) == {"audit": kept, "run": kept, "pending": 0}
        if kept:
            audit, run_row = await rows(conn, response.json()["error"]["trace_id"])
            event = json.loads(audit["d"])
            assert event["result"] == "failed" and {(d["shown"], d["sent"]) for d in event["docs"]} == {(False, True)}
            assert audit["actor_user_id"] is not None and json.loads(run_row["r"])["evidence"]
    app_account(run)


@pytest.mark.parametrize("before", ["search", "llm"])
def test_a_request_that_ended_before_anything_left_is_not_recorded(app_account, monkeypatch, before):
    async def broken(self, *args, **kwargs):
        raise IndexUnavailable("x")
    monkeypatch.setattr(engine_module.KnowledgeEngine, {"search": "retrieve", "llm": "discoverable_hints"}[before], broken)

    async def run(client, conn):
        response = await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        assert response.status_code == 503 and await counts(conn) == {"audit": 0, "run": 0, "pending": 0}

    class Refused(FakeLLM):
        async def parse(self, *args, **kwargs):
            raise LLMFailed("LLM_UNAVAILABLE", "egress_not_approved")
    app_account(run, llm=lambda cfg, *, approve=None: Refused(cfg=cfg))


@pytest.mark.parametrize("mode", ["all", "feedback_only"])
@pytest.mark.parametrize("why, code", [("wrong shape", "CheckViolationError"), ("locked", "TimeoutError")])
def test_an_answer_whose_record_is_refused_or_takes_too_long_does_not_go_out(app_account, caplog, test_dsn, monkeypatch, mode, why, code):
    async def run(client, conn):
        await set_mode(client, conn, mode)
        holder = await asyncpg.connect(test_dsn)
        try:
            with monkeypatch.context() as broken:
                if why == "wrong shape":
                    broken.setattr("rag_api.qa.trail.AnswerTrail.run", lambda self, versions: {"question": QUESTION})
                else:
                    broken.setattr(later, "WRITE_LIMIT_S", 0.3)
                    await holder.execute("BEGIN; LOCK TABLE answer_run, answer_pending IN ACCESS EXCLUSIVE MODE")
                await asyncio.wait_for(refused(client), 5)
        finally:
            await holder.close()  # 실패해도 잠금을 풀어 다음 시험이 멈추지 않게
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 0} and failures(caplog) == [code]
        await ask(client)  # 다음 답변은 나감
        assert sum((await counts(conn)).values()) == (2 if mode == "all" else 1)
    app_account(run)


def test_an_error_stays_the_same_when_its_record_cannot_be_written(app_account, caplog, monkeypatch):
    async def hints(self, *args, **kwargs):
        raise RuntimeError
    monkeypatch.setattr(engine_module.KnowledgeEngine, "discoverable_hints", hints)
    monkeypatch.setattr("rag_api.qa.trail.AnswerTrail.run", lambda self, versions: {})

    async def run(client, conn):
        response = await client.post("/api/v1/qa/answers", json={"question": QUESTION}, headers=headers(LOGIN["fin"]))
        assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
        assert failures(caplog) == ["CheckViolationError"] and await counts(conn) == {"audit": 0, "run": 0, "pending": 0}
    app_account(run)


def test_a_request_cut_off_after_the_evidence_left_is_still_recorded(app_account, caplog, monkeypatch):
    """MCP 는 연결이 끊기면 처리도 멈춤: 응답은 없어도 근거가 LLM 으로 나간 일은 남음."""
    async def run(client, conn):
        at = asyncio.Event()

        async def hints(self, *args, **kwargs):
            at.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(engine_module.KnowledgeEngine, "discoverable_hints", hints)
        asking = asyncio.create_task(ask(client))
        await asyncio.wait_for(at.wait(), 5)
        while not asking.done():  # 멈출 때까지 되풀이해 취소하는 것까지 같게
            asking.cancel()
            await asyncio.sleep(0)
        assert asking.cancelled() and await counts(conn) == {"audit": 1, "run": 1, "pending": 0} and failures(caplog) == []
        assert await conn.fetchval("SELECT detail_json->>'result' FROM auth_audit_log WHERE action = 'qa_answer'") == "failed"
    app_account(run)


def test_a_locked_record_table_does_not_stop_the_other_audits(app_account, caplog, test_dsn, monkeypatch):
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.3)

    async def run(client, conn):
        holder = await asyncpg.connect(test_dsn)
        async with holder.transaction():
            await holder.execute("LOCK TABLE answer_run IN ACCESS EXCLUSIVE MODE")
            for _ in range(later.AUDIT_CONCURRENCY):
                await refused(client)
            seen = await client.get("/api/v1/documents/T-FIN", headers=headers(LOGIN["fin"]))
            await asyncio.wait_for(drain(), 5)
            assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_view' AND detail_json->>'trace_id' = $1",
                                       seen.json()["trace_id"]) == 1
        await holder.close()
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 0}  # 한 줄만 남는 일도 없음
        assert failures(caplog) == ["TimeoutError"] * later.AUDIT_CONCURRENCY
        await ask(client)  # 멈춘 쓰기가 쓰던 연결도 다시 쓸 수 있음
        assert await counts(conn) == {"audit": 1, "run": 1, "pending": 0}
    app_account(run)


def test_records_lost_at_shutdown_are_counted(app_account, caplog, test_dsn, monkeypatch):
    monkeypatch.setattr(main, "AUDIT_DRAIN_S", 0.3)
    holders = []

    async def run(client, conn):
        holders.append(await asyncpg.connect(test_dsn))
        await holders[0].execute("BEGIN; LOCK TABLE auth_audit_log IN ACCESS EXCLUSIVE MODE")
        for _ in range(6):  # 열람 감사는 응답 뒤에 씀
            assert (await client.get("/api/v1/documents/T-FIN", headers=headers(LOGIN["fin"]))).status_code == 200

    async def unlock():
        conn = await asyncpg.connect(test_dsn)
        await conn.execute(f"SELECT pg_terminate_backend({holders[0].get_server_pid()})")
        await conn.close()
    try:
        app_account(run)  # 끝날 때 앱을 끔
    finally:
        asyncio.run(unlock())
    assert failures(caplog) == ["SHUTDOWN"] and "6건" in caplog.text


def test_a_mistake_while_building_the_record_is_reported_too(app_account, caplog, monkeypatch):
    monkeypatch.setattr("rag_api.qa.trail.AnswerTrail.run", lambda self, versions: {"score": float("nan")})

    async def run(client, conn):
        await refused(client)
        assert await counts(conn) == {"audit": 0, "run": 0, "pending": 0}
        assert failures(caplog) == ["ValueError"]
    app_account(run)


ODD = {"NaN 점수": {"bm25": float("nan"), "cosine": float("inf"), "rrf": float("-inf")}, "큰 점수": {"bm25": 1e300, "cosine": -1e300, "rrf": 5e-324},
       "모르는 등급": {"level": None}, "긴 조각 번호": {"chunk_id": f"{'가' * 64}::{'v' * 32}::c0001"}, "후보 없음": None}


@pytest.mark.parametrize("what", ODD)
def test_whatever_the_search_returns_is_recorded(app_account, caplog, monkeypatch, what):
    real = engine_module.KnowledgeEngine.retrieve

    async def retrieve(self, q, ctx, *, today):
        found = await real(self, q, ctx, today=today)
        if ODD[what] is None:
            return dataclasses.replace(found, chunks=[], vector_top1_cosine=float("nan"))
        for chunk in found.chunks:
            for name, value in ODD[what].items():
                if name == "level":
                    chunk.doc = dataclasses.replace(chunk.doc, security_level=value)
                else:
                    setattr(chunk, name, value)
        return found
    monkeypatch.setattr(engine_module.KnowledgeEngine, "retrieve", retrieve)
    monkeypatch.setenv("EMBED_MODEL", "회사가 고친 모델 " + "x" * 500)

    async def run(client, conn):
        body = await ask(client)
        audit, kept = await rows(conn, body["trace_id"])
        assert audit is not None and kept is not None, [r.getMessage() for r in caplog.records]
        assert json.loads(kept["r"])["versions"]["embedding"] == ("회사가_고친_모델_" + "x" * 500)[:200]
    app_account(run)


def test_a_company_without_any_approved_term_keeps_its_records(app_account, caplog, monkeypatch):
    """승인된 용어가 없으면 사전 판이 빈 글자(`settings/ontology.py`)."""
    real = engine_module.KnowledgeEngine.retrieve

    async def retrieve(self, q, ctx, *, today):
        found = await real(self, q, ctx, today=today)
        return dataclasses.replace(found, trace=dataclasses.replace(found.trace, dict_version=""))
    monkeypatch.setattr(engine_module.KnowledgeEngine, "retrieve", retrieve)

    async def run(client, conn):
        audit, kept = await rows(conn, (await ask(client))["trace_id"])
        assert audit is not None and json.loads(kept["r"])["versions"]["dictionary"] is None and failures(caplog) == []
    app_account(run)


def test_every_kind_of_end_is_accepted_by_the_database(app_account, caplog):
    """대체 · 근거 부족(LLM 전 · 뒤) · 찾기 전에 끝남 · 이어 묻기 · 임베딩 장애: 모두 두 줄."""
    replies = iter([LLMFailed("LLM_TIMEOUT", "x", sent=True), {"status": "insufficient", "answer": []}, None, None, None])

    class Plays(FakeLLM):
        async def parse(self, messages, schema, *, scope=None, **kwargs):
            reply = next(replies)
            if isinstance(reply, LLMFailed):
                raise reply
            self.reply = reply and (lambda ids: reply)
            return await super().parse(messages, schema, scope=scope, **kwargs)

    async def run(client, conn):
        results = [(await ask(client))["trace_id"], (await ask(client))["trace_id"],
                   (await ask(client, doc_ids=["없는-문서"]))["trace_id"], (await ask(client, question="제가 신청한 출장비 정산 처리 상태가 어떻게 되나요"))["trace_id"],
                   (await ask(client, question="출장비 정산 절차를 단계별로 알려 주세요"))["trace_id"],
                   (await ask(client, question="그럼 숙박비는?", previous_query=QUESTION))["trace_id"]]
        seen = []
        for trace_id in results:
            audit, kept = await rows(conn, trace_id)
            seen.append((json.loads(audit["d"])["result"], len(json.loads(kept["r"])["attempts"])))
        assert seen[:4] == [("fallback", 1), ("insufficient", 1), ("insufficient", 0), ("insufficient", 0)] and seen[5][1] == 2
        assert failures(caplog) == []
    app_account(run, llm=lambda cfg, *, approve=None: Plays(cfg=cfg))


def test_judgments_assembled_by_a_company_fit_the_record(app_account, monkeypatch):
    """규칙 조립 계획 3.1 의 예: 같은 조각이 기준을 달리해 두 번, 참 · 거짓인 조각, 문서 수."""
    pieces = [("cosine_min", 0.35, 0.21), ("distinct_documents", 2, 2), ("coverage_min", 0.3, 0.55), ("multi_hop", True, None), ("coverage_min", 0.3, 0.25),
              ("coverage_union_min", 0.5, 0.5)]
    made = [{"piece": name, "value": value, "min": least} for name, value, least in pieces]

    def judge(*args, note, **kwargs):
        note.update(chunks=5, pieces=list(made))
        return False
    monkeypatch.setattr("rag_api.knowledge_engine.term_stats.insufficient", judge)

    async def run(client, conn):
        _, kept = await rows(conn, (await ask(client))["trace_id"])
        judged = json.loads(kept["r"])["attempts"][0]["judged"]
        assert judged == {"lacking": False, "chunks": 5, "pieces": made} and judged["pieces"][3]["value"] is True
    app_account(run)


def test_the_database_refuses_text_and_people_in_the_records(app_account, test_dsn):
    """앱이 잘못 고쳐져 글이나 사용자를 넣으려 해도 DB 가 거부함. 앱과 같은 계정으로, 방금 남은 줄에 한 칸만 더해 봄."""
    async def run(client, conn):
        audit, kept = await rows(conn, (await ask(client))["trace_id"])
        event, computed = json.loads(audit["d"]), json.loads(kept["r"])
        short = ["출장비 신청은 어떻게 하나요?", "네, 신청할 수 있습니다."]  # 있는 칸의 값만 바꿔 넣는 질문 · 답변
        bad_events = [event | {"question": QUESTION}, event | {"docs": [event["docs"][0] | {"title": "x"}]}, event | {"result": QUESTION},
                      *(event | {"docs": [event["docs"][0] | {"doc_id": text}]} for text in (*short, "가능합니다"))]
        first = computed["attempts"][0]
        made, uid = computed["versions"], str(audit["actor_user_id"])
        bad_versions = [made | {"question": "이름이 든 " + QUESTION}, made | {"user_id": uid}, made | {QUESTION * 100: None}, {},
                        made | {"policy": {"qa_history": QUESTION}}, made | {"policy": None}, {k: v for k, v in made.items() if k != "data"},
                        *(made | {key: text} for key in ("code", "prompt", "dictionary", "embedding", "data") for text in short),
                        *(made | {key: value} for key in ("code", "prompt") for value in (None, "가능합니다", made[key].upper() + "A", made[key] + "\n")),
                        made | {"data": "2026-12-30T00:00:00Z"}, made | {"dictionary": ""}]
        bad_runs = [*(computed | {"versions": v} for v in bad_versions), computed | {"user_id": uid}, computed | {"rewrite": QUESTION},
                    computed | {"attempts": [first | {"question": QUESTION}]},
                    computed | {"attempts": [first | {"candidates": [first["candidates"][0] | {"text": "x"}]}]},
                    *(computed | {"evidence": [text]} for text in (*short, "가능합니다")),
                    *(computed | {"attempts": [first | {"candidates": [first["candidates"][0] | {"chunk_id": text}]}]} for text in (*short, "가능합니다"))]
        good_versions = [made, made | {"data": "2026-12-30T09:00:00+09:00"}, made | {"data": None, "dictionary": None, "embedding": None}]
        pending = ("INSERT INTO answer_pending (trace_id, user_id, answered_at, event, run)"
                   " SELECT $1::text, $2::uuid, now(), $3::jsonb || jsonb_build_object('trace_id', $1::text), $4::jsonb")
        parsed = urlsplit(test_dsn)
        app = await asyncpg.connect(parsed._replace(netloc=f"rag_app@{parsed.hostname}:{parsed.port}").geturl())
        try:
            for bad in bad_events:
                with pytest.raises(asyncpg.CheckViolationError):
                    await app.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('qa_answer', $1, $2::jsonb)",
                                      audit["actor_user_id"], json.dumps(bad))
            for bad in bad_runs:
                with pytest.raises(asyncpg.CheckViolationError):
                    await app.execute("INSERT INTO answer_run (trace_id, answered_at, run) VALUES ($1, now(), $2::jsonb)", f"qa-{uuid.uuid4().hex}", json.dumps(bad))
            for bad_event, bad_run in [*((bad, computed) for bad in bad_events), *((event, bad) for bad in bad_runs)]:
                with pytest.raises(asyncpg.CheckViolationError):
                    await app.execute(pending, f"qa-{uuid.uuid4().hex}", audit["actor_user_id"], json.dumps(bad_event), json.dumps(bad_run))
            for versions in good_versions:
                good = json.dumps(computed | {"versions": versions})
                await app.execute("INSERT INTO answer_run (trace_id, answered_at, run) VALUES ($1, now(), $2::jsonb)", f"qa-{uuid.uuid4().hex}", good)
                await app.execute(pending, f"qa-{uuid.uuid4().hex}", audit["actor_user_id"], json.dumps(event), good)
        finally:
            await app.close()
        assert await counts(conn) == {"audit": 1, "run": 1 + len(good_versions), "pending": len(good_versions)}
    app_account(run)


@pytest.mark.parametrize("role", ["rag_app", "rag_pipeline", "rag_batch"])
def test_no_service_account_reads_or_changes_the_records(app_account, test_dsn, role):
    async def run(client, conn):
        await ask(client)
        await drain()
        parsed = urlsplit(test_dsn)
        account = await asyncpg.connect(parsed._replace(netloc=f"{role}@{parsed.hostname}:{parsed.port}").geturl())
        try:
            for table in ("answer_run", "answer_pending"):
                for sql in (f"SELECT trace_id FROM {table}", f"UPDATE {table} SET answered_at = now()", f"DELETE FROM {table}", f"TRUNCATE {table}"):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await account.execute(sql)
        finally:
            await account.close()
    app_account(run)


def test_undo_file_then_the_api_still_answers_with_recording_off(app_account, test_dsn):
    """8.1 의 빼는 순서: 끄고 → 빼는 SQL → 앱은 그대로 답함. 다시 넣으면 다시 남음."""
    rollback = (MIGRATIONS.parents[1] / "proposals/v2.4/answer-record.rollback.sql").read_text(encoding="utf-8")
    forward = (MIGRATIONS / "20261226_04_answer_record.sql").read_text(encoding="utf-8")

    async def run(client, conn):
        await ask(client)
        await set_mode(client, conn, "off")
        await drain()
        await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {rollback} COMMIT")
        try:
            assert (await ask(client))["result"] == "answered"
            await drain()
            assert await conn.fetchval(TABLES["audit"]) == 1  # 쌓인 감사는 남음
        finally:
            await conn.execute(f"BEGIN; SET LOCAL ROLE rag_db_migrator; {forward} COMMIT")
        await set_mode(client, conn, "all")
        await ask(client)
        assert await counts(conn) == {"audit": 2, "run": 1, "pending": 0}
    app_account(run)


def test_trace_ids_of_real_requests_fit_the_column():
    """경로마다의 접두사(`contracts/common.py`)가 DB CHECK 의 모양 안인지."""
    from rag_api.contracts.common import _PREFIXES
    assert all(re.fullmatch("[a-z]{1,8}-[0-9a-f]{32}", f"{prefix}-{uuid.uuid4().hex}") for prefix in (*(p for _, p in _PREFIXES), "req"))

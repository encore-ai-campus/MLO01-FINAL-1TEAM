"""`law_sync` · `purge_law_chunks` 를 명령으로(실제 PG, 실제 계정). 법제처 · 저장소 · 임베딩은 가짜."""
import asyncio
import json
from dataclasses import replace
from functools import partial

import asyncpg
import boto3
import pytest
from eval_retrieval import laws_in_force
from integration_common import fake_vec, keep_process_dictionary
from jobs_common import caller
from law_common import CountingEmbedder, LawGoKr, RuleWorld, World, day, law_body
from storage_fakes import MemoryLawRawStore
from test_api_rate_limits import isolated_db
from test_law_sync import RULE_CODE, TOKENIZER, _install, _old

from rag_api.knowledge_engine.pg_backend import PgLawIndex
from rag_api.laws.service import load
from rag_pipeline.index_dictionary import dictionary_fingerprint, index_concepts
from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.jobs import law as job
from rag_pipeline.jobs.registry import JOBS
from rag_pipeline.pack_store import INSTALL_KEY
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_shared.current_version import today_kst
from rag_shared.tokenize import tokenize_ko

__all__ = ["keep_process_dictionary"]
A, B, NEW = "000100", "000200", "000300"
FIRST = {A: 100, B: 200, NEW: 300}


def code_of(number):
    return f"LAW-API-{number}"


def world_of(number, *more):
    serial = FIRST[number]
    return World(number, [("2026-12-10", "2026-06-09", serial, ""), *more], "2026-12-25", title=f"시험법{serial}")


class Day:
    """작업을 부를 DB 하나와 가짜 도구. `await sync(*인자)` 는 (종료 코드, done, failed)."""

    def __init__(self, db, conn, call, monkeypatch):
        self.owner, self.conn, self.name, self.call = db.owner, conn, db.name, call
        self.dsn = db.dsn("rag_pipeline")
        self.source, self.raw, self.embedder = LawGoKr(world_of(A), world_of(B)), MemoryLawRawStore(), CountingEmbedder()
        monkeypatch.setattr(job.LawGoKrSource, "from_env", lambda: self.source)
        monkeypatch.setattr(job, "build_law_raw_store", lambda cfg, bucket: self.raw)
        monkeypatch.setattr(job, "load_embedder", lambda cfg: (TOKENIZER, self.embedder))
        monkeypatch.setattr(job, "LawTools", partial(job.LawTools, today=day("2026-12-25")))

    async def sync(self, *args):
        self.source.calls.clear()
        return await self.call("law_sync", *args)

    async def set(self, **changes):
        value = {"enabled": True, "extra_law_ids": [], "excluded_law_ids": []} | changes
        await self.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('law_sync', $1::jsonb)"
                                 " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))

    async def used(self):
        rows = await self.owner.fetch("SELECT DISTINCT doc_code FROM law_reference WHERE status = 'active' ORDER BY 1")
        return [r["doc_code"] for r in rows]

    async def chunks(self):
        rows = await self.owner.fetch("SELECT DISTINCT law_version FROM law_chunk JOIN law_reference USING (law_version_id) ORDER BY 1")
        return [r["law_version"] for r in rows]


@pytest.fixture
def run(monkeypatch, capsys):
    monkeypatch.setenv("RAW_BUCKET", "raw")
    monkeypatch.setenv("LAW_RAW_BUCKET", "law")

    def go(check):
        async def body():
            async with isolated_db() as db:
                conn = await asyncpg.connect(db.dsn("rag_pipeline"))
                try:
                    await db.owner.execute("DELETE FROM law_reference; DELETE FROM data_sync_log; DELETE FROM pipeline_checkpoint")
                    await check(Day(db, conn, caller(db, monkeypatch, capsys), monkeypatch))
                finally:
                    await conn.close()
        asyncio.run(body())
    return go


# ---- 받기를 끈 회사(키도 버킷도 없음)

@pytest.fixture
def offline(monkeypatch):
    """`offline()` 뒤로는 받는 데 쓰는 설정이 하나도 없고, 도구를 만들려 하면 실패."""
    def go():
        for name in ("LAW_RAW_BUCKET", "RAW_BUCKET", "LAW_API_OC", "EMBED_TOKENIZER_PATH"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(job.LawGoKrSource, "from_env", lambda: pytest.fail("법제처를 부르려 함"))
        monkeypatch.setattr(job, "load_embedder", lambda cfg: pytest.fail("임베딩을 만들려 함"))
    return go


async def shown(today, number):
    """관련 법령 · 조문 찾기 · 조문 보기에 나오는지."""
    async with asyncpg.create_pool(today.dsn, min_size=1, max_size=1) as pool:
        on, words = today_kst(), " ".join(tokenize_ko("조문"))
        related = await PgLawIndex(pool).keyword(on, words, 50)
        found = await PgLawIndex(pool).vector(on, fake_vec("조문"), 50, numbered=True)
        return (code_of(number) in {r.doc_code for r in related}, code_of(number) in {r.doc_code for r in found},
                await load(pool, number, on) is not None)


def test_turned_off_does_not_receive(run, offline):
    async def check(today):
        await today.set(enabled=False, extra_law_ids=[A])
        offline()
        assert await today.sync() == (jobs.OK, 0, 0) and today.source.calls == [] and await today.used() == []
    run(check)


def test_turned_off_company_still_drops_laws_and_takes_them_back(run, offline):
    async def check(today):
        rule = RuleWorld("777", ("2026-11-01", 1))
        today.source.worlds["777"] = rule
        await today.set(extra_law_ids=[A, B, "ADM-777"])
        assert (await today.sync())[0] == jobs.OK
        rule.now = ("2026-12-20", 2)
        assert (await today.sync())[0] == jobs.OK
        offline()
        rows = "SELECT law_version_id, effective_to, status FROM law_reference ORDER BY 1"
        before = await today.owner.fetch(rows)
        await today.set(enabled=False, extra_law_ids=[NEW], excluded_law_ids=[B, "ADM-777"])
        assert await today.sync() == (jobs.OK, 2, 0) and await today.used() == [code_of(A)]
        assert await shown(today, B) == (False, False, False) and await shown(today, A) == (True, True, True)
        assert await today.sync() == (jobs.OK, 0, 0)
        assert (await today.call("purge_law_chunks"))[0] == jobs.OK
        await today.set(enabled=False)
        assert await today.sync() == (jobs.OK, 2, 0) and await today.owner.fetch(rows) == before
        assert await shown(today, B) == (True, True, True)
        assert await today.sync() == (jobs.OK, 0, 0) and today.source.calls == []
        logged = await today.owner.fetch("SELECT source_key, sync_version FROM data_sync_log ORDER BY executed_at DESC, source_key LIMIT 4")
        assert sorted(tuple(r) for r in logged) == [(code, None) for code in (code_of(B), code_of(B), RULE_CODE, RULE_CODE)]
    run(check)


def test_turned_off_company_with_the_old_pack_gets_the_new_rows_only_once(run, offline, tmp_path):
    """옛 팩이 든 DB 에 새 팩을 넣음: 옛 줄은 제목이 같은 새 줄로 바뀜. 새 줄이 시행 전이거나 이름이 같은 다른 부처의 규칙이면 그대로 둠."""
    async def check(today):
        await _install(today, tmp_path, [row | {"title": f"[법령 원문] 시험법{serial} ({n}/2)"}
                                         for serial in ("100", "200") for n, row in enumerate(_old(1, 2, serial=serial), 1)]
                       + [row | {"title": "[행정규칙·고시] 시험고시", "source_org": "법제처 행정규칙 (가부처)"} for row in _old(1, serial="ADM-1")])
        old = await today.used()
        await today.owner.executemany(
            "INSERT INTO law_reference (law_version_id, doc_code, law_version, title, effective_from, content_markdown, source_org)"
            " VALUES (gen_random_uuid(), $1, $2, $3, $4, '### 제1조\n글', $5)",
            [(code_of(A), "20261210-100", "시험법 100", day("2026-12-10"), None), (code_of(B), "20990101-200", "시험법200", day("2099-01-01"), None),
             (RULE_CODE, "20261210-9", "시험고시", day("2026-12-10"), "법제처 행정규칙 (나부처)")])
        offline()
        await today.set(enabled=False)
        assert await today.sync() == (jobs.OK, 1, 0)
        assert await today.used() == sorted([code for code in old if "-100-" not in code] + [code_of(A), code_of(B), RULE_CODE])
        await today.set(enabled=False, excluded_law_ids=[B])  # 빼면 옛 줄도 함께
        assert await today.sync() == (jobs.OK, 1, 0) and not [code for code in await today.used() if "200" in code]
        assert await today.sync() == (jobs.OK, 0, 0)
    run(check)


def test_dropped_laws_go_even_when_the_settings_for_receiving_are_missing(run, monkeypatch):
    async def check(today):
        await today.set(extra_law_ids=[A, B])
        await today.sync()
        monkeypatch.delenv("LAW_RAW_BUCKET")
        await today.set(excluded_law_ids=[B])
        assert await today.sync() == (jobs.MISCONFIGURED, 1, 0) and await today.used() == [code_of(A)]
    run(check)


# ---- 받는 회사


@pytest.mark.parametrize("missing", ["RAW_BUCKET", "LAW_RAW_BUCKET", "EMBED_TOKENIZER_PATH", "LAW_API_OC", "LAW_API_BASE_URL"])
def test_missing_or_wrong_settings_are_a_configuration_error(missing, monkeypatch, capsys):
    """가짜 도구를 끼우지 않고 실제 환경 변수를 읽음."""
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)  # 아래의 가짜 키가 공용 세션에 남아 뒤의 S3 시험이 쓰지 않게
    for name, value in {"RAW_BUCKET": "raw", "LAW_RAW_BUCKET": "law", "LAW_API_OC": "key-marker", "EMBED_TOKENIZER_PATH": "unused",
                        "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x"}.items():
        monkeypatch.setenv(name, value)
    if missing == "LAW_API_BASE_URL":
        monkeypatch.setenv(missing, "http://example.invalid/")  # https 가 아님
    else:
        monkeypatch.delenv(missing)
    if missing != "EMBED_TOKENIZER_PATH":
        monkeypatch.setattr(job, "load_embedder", lambda cfg: (TOKENIZER, CountingEmbedder()))

    async def go():
        async with isolated_db() as db:
            assert await caller(db, monkeypatch, capsys)("law_sync") == (jobs.MISCONFIGURED, 0, 0)
    asyncio.run(go())


def test_wrong_setting_value_and_wrong_arguments_are_configuration_errors(run):
    async def check(today):
        for args in (["law_sync", "--accept", "LAW-API-000100"], ["law_sync", "--accept", "000100@20261210-100"], ["retag", "--accept", f"{code_of(A)}@20261210-100"]):
            with pytest.raises(SystemExit) as stopped:
                jobs.main(args)
            assert stopped.value.code == jobs.MISCONFIGURED
        await today.owner.execute("ALTER TABLE system_setting DROP CONSTRAINT chk_system_setting_law_sync")
        await today.set(extra_law_ids=["100"])
        assert await today.sync() == (jobs.MISCONFIGURED, 0, 0)
    run(check)


def test_adding_and_dropping_laws(run):
    """더한 법이 들어오고, 뺀 법은 받지 않고 꺼지고, 목록에서 지우면 임베딩 없이 다시 켜짐."""
    async def check(today):
        await today.set(extra_law_ids=[A, B])
        assert await today.sync() == (jobs.OK, 2, 0) and await today.used() == [code_of(A), code_of(B)]
        await today.set(excluded_law_ids=[B])  # 더할 목록에서 지워도 들어 있는 법은 계속 맞춤
        assert await today.sync() == (jobs.OK, 1, 0) and await today.used() == [code_of(A)]
        assert not [c for c in today.source.calls if B in c or "200" in c]
        before = await today.owner.fetch("SELECT xmin, * FROM law_reference ORDER BY law_version_id")
        assert await today.sync() == (jobs.OK, 0, 0)  # 이미 꺼져 있으면 쓰지 않음
        assert await today.owner.fetch("SELECT xmin, * FROM law_reference ORDER BY law_version_id") == before
        embedded = len(today.embedder.texts)
        await today.set()
        assert await today.sync() == (jobs.OK, 1, 0) and await today.used() == [code_of(A), code_of(B)]
        assert len(today.embedder.texts) == embedded
        rows = await today.owner.fetch("SELECT source_key, sync_version FROM data_sync_log ORDER BY executed_at")
        assert [r["source_key"] for r in rows] == [code_of(A), code_of(B), code_of(B), code_of(B)]
    run(check)


def test_dropped_law_known_only_by_its_old_number(run, tmp_path):
    """옛 줄을 끄고 새 번호로 받지 않음. 다시 쓰면 새 번호로 들어오고, 그 뒤로는 옛 줄 때문에 묻지 않음."""
    async def check(today):
        old = [row | {"title": "시험법100"} for row in _old(1, 2)]
        await _install(today, tmp_path, old)
        await today.set(excluded_law_ids=[A])
        assert await today.sync() == (jobs.OK, 1, 0) and await today.used() == []
        assert await today.sync() == (jobs.OK, 0, 0) and today.source.calls == ["law 100"]  # 번호를 모르므로 날마다 한 번 물음
        assert await today.call("purge_law_chunks") == (jobs.OK, 2, 0)
        await today.set()
        assert await today.sync() == (jobs.OK, 1, 0) and await today.used() == [code_of(A)]
        assert await today.sync() == (jobs.OK, 0, 0) and today.source.calls == [f"versions {A}"]
    run(check)


def test_dropped_rule_comes_back_with_its_past_versions(run):
    """규칙은 지난 판을 다시 받을 길이 없으므로 꺼 두었던 판이 그대로 켜져야 함."""
    async def check(today):
        rule = RuleWorld("777", ("2026-11-01", 1))
        today.source = LawGoKr(rule)
        await today.set(extra_law_ids=["ADM-777"])
        assert (await today.sync())[:2] == (jobs.OK, 1)
        rule.now = ("2026-12-20", 2)
        assert (await today.sync())[:2] == (jobs.OK, 1)
        periods = "SELECT law_version, effective_to, status FROM law_reference WHERE doc_code = $1 ORDER BY 1"
        before = await today.owner.fetch(periods, RULE_CODE)
        await today.set(excluded_law_ids=["ADM-777"])
        assert (await today.sync())[1] == 1 and await today.used() == []
        await today.set()
        assert (await today.sync())[1] == 1 and await today.owner.fetch(periods, RULE_CODE) == before and len(before) == 2
    run(check)


def test_one_failed_law_is_named_and_the_others_go_in(run, monkeypatch):
    seen = []
    monkeypatch.setattr(job.log, "warning", lambda text, *args, **kw: seen.append((text % args, kw["extra"])))

    async def check(today):
        await today.set(extra_law_ids=[A, B, NEW])
        today.source.worlds[NEW] = world_of(NEW)
        today.source.worlds[B].fail[200] = lambda body: law_body("000999", "다른 법", body.text.effective, "본문 글")
        assert await today.sync() == (jobs.FAILED, 2, 1) and await today.used() == [code_of(A), code_of(NEW)]
        text, extra = seen.pop()
        assert extra == {"event": "law_sync.failed", "key": B, "code": "OTHER_LAW"} and "본문 글" not in text
        today.source.worlds[B].fail.clear()
        assert await today.sync() == (jobs.OK, 1, 0) and await today.used() == [code_of(A), code_of(B), code_of(NEW)]

        X = ("2027-03-01", "2026-12-20", 201, "")
        today.source.worlds[B].items.append(X)
        today.source.worlds[B].fail[201] = lambda body: law_body(B, "시험법200", body.text.effective, "짧아짐", articles=1)
        assert await today.sync() == (jobs.FAILED, 0, 1)
        text, extra = seen.pop()
        name = f"{code_of(B)}@20270301-201"
        assert extra["code"] == "SHRUNK" and f"--accept {name} " in text
        assert (await today.sync("--accept", f"{code_of(A)}@20270301-201"))[0] == jobs.FAILED  # 다른 법의 이름
        assert await today.sync("--accept", f"{code_of(A)}@20261210-100", "--accept", name) == (jobs.OK, 1, 0)
        assert await today.sync() == (jobs.OK, 0, 0)

        today.embedder.fail = True
        today.source.worlds[A].items.append(("2027-04-01", "2026-12-20", 101, ""))
        assert (await today.sync())[0] == jobs.FAILED
        assert seen.pop() == (f"법령을 맞추지 못함: {A}", {"event": "law_sync.failed", "key": A, "code": "LawEmbeddingError"})
    run(check)


def test_source_that_does_not_answer_is_given_up_after_five_in_a_row(run):
    async def check(today):
        numbers = [f"{n:06d}" for n in range(1, 9)]
        await today.set(extra_law_ids=numbers)
        today.source.down = True
        assert await today.sync() == (jobs.FAILED, 0, job.MAX_SILENT) and len(today.source.calls) == job.MAX_SILENT

        await today.owner.executemany("INSERT INTO law_reference (law_version_id, doc_code, law_version, title, effective_from, content_markdown)"
                                      " VALUES (gen_random_uuid(), $1, '20261210-1', '뺀 법', '2026-12-10', '글')", [(code_of(n),) for n in numbers[1::2]])
        await today.set(extra_law_ids=[*numbers[::2], "000009", "000010"], excluded_law_ids=numbers[1::2])  # 사이사이 끄는 법은 답이 아님
        assert await today.sync() == (jobs.FAILED, 4, job.MAX_SILENT) and len(today.source.calls) == job.MAX_SILENT
        await today.owner.execute("DELETE FROM law_reference")
        await today.set(extra_law_ids=numbers)

        # 답은 왔는데 그 법만 틀린 것은 멈춘 것으로 보지 않음: 다섯이 넘어도 끝까지 감
        today.source = LawGoKr(*(World(n, [], "2026-12-25") for n in numbers))
        assert await today.sync() == (jobs.FAILED, 0, 8) and len(today.source.calls) == 8
    run(check)


def test_lost_connection_ends_the_job(run):
    async def check(today):
        await today.set(extra_law_ids=[A, B])

        def cut(texts):
            async def kill():
                await today.owner.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                                          " WHERE datname = current_database() AND application_name = 'rag_jobs:law_sync'")
            asyncio.run_coroutine_threadsafe(kill(), loop).result(5)
            raise RuntimeError("cut")
        loop = asyncio.get_running_loop()
        today.embedder.embed_passages = cut
        code, _, _ = await today.sync()
        assert code == jobs.FAILED and today.source.calls[0] == f"versions {A}" and f"versions {B}" not in today.source.calls
    run(check)


@pytest.mark.parametrize("also", ["nothing", "one law fails", "source stops"])
def test_the_day_a_rule_ends_is_told_before_any_other_failure(run, caplog, also):
    """코드 1 이면 Airflow 가 다시 돌리고, 끝은 이미 적혀 있어 0 으로 끝나 알림이 묻힘. 코드 2 는 바로 실패로 보임."""
    async def check(today):
        rule = RuleWorld("777", ("2026-12-10", 1))
        today.source = LawGoKr(rule)
        await today.set(extra_law_ids=["ADM-777"])
        assert (await today.sync())[0] == jobs.OK
        rule.now, rule.repealed = None, {1: "2026-12-10"}
        more = {"nothing": [], "one law fails": [B], "source stops": [f"ADM-{n}" for n in range(800, 806)]}[also]
        await today.set(extra_law_ids=["ADM-777", *more])
        real = today.source.rule

        async def rule_or_silence(number):
            if number != "777":
                today.source.down = True
            return await real(number)
        today.source.rule = rule_or_silence
        code, done, failed = await today.sync()
        assert (code, done, failed) == (jobs.MISCONFIGURED, 1, 1 + {"nothing": 0, "one law fails": 1, "source stops": job.MAX_SILENT}[also])
        assert "없어진 행정규칙: ADM-777. " in caplog.text and "extra_law_ids" in caplog.text
        today.source.down = False
        await today.set()
        assert await today.sync() == (jobs.OK, 0, 0)
    run(check)


def test_the_error_hidden_by_the_end_of_a_rule_is_still_logged(run, caplog, monkeypatch):
    """시간 상한에 걸려도 종료 코드는 2 이지만, 남은 법을 보지 못했다는 기록이 남음."""
    async def check(today):
        rule = RuleWorld("777", ("2026-12-10", 1))
        today.source = LawGoKr(rule)
        await today.set(extra_law_ids=["ADM-777", "ADM-888"])
        await today.sync()
        rule.now, rule.repealed = None, {1: "2026-12-10"}
        real = today.source.rule

        async def stuck(number):
            return await (real(number) if number == "777" else asyncio.sleep(60))
        today.source.rule = stuck
        monkeypatch.setitem(JOBS, "law_sync", replace(JOBS["law_sync"], limit_s=1.5))
        caplog.clear()
        assert (await today.sync())[:2] == (jobs.MISCONFIGURED, 1)
        cut = [r for r in caplog.records if getattr(r, "event", None) == "law_sync.cut"]
        assert [(r.code, bool(r.exc_info)) for r in cut] == [("CancelledError", True)] and "없어진 행정규칙: ADM-777. " in caplog.text
    run(check)


def test_nothing_happens_while_a_law_pack_is_unfinished_or_being_installed(run, tmp_path):
    async def check(today):
        await _install(today, tmp_path, [row | {"title": "시험법100"} for row in _old(1, 2)])
        await today.set(extra_law_ids=[B], excluded_law_ids=[A])
        await today.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"status\": \"installing\"}'")
        assert await today.sync() == (jobs.FAILED, 0, 1) and today.source.calls == [] and len(await today.used()) == 2
        await today.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"status\": \"complete\"}'")
        async with advisory_lock(today.owner, RECONCILE_LOCK, INSTALL_KEY):
            assert await today.sync() == (jobs.FAILED, 0, 1) and today.source.calls == []
        async with advisory_lock(today.owner, RECONCILE_LOCK, "scheduled-job:law_sync"):
            assert (await today.sync())[0] == jobs.BUSY
        assert await today.sync() == (jobs.OK, 2, 0) and await today.used() == [code_of(B)]
    run(check)


def test_retag_looks_again_only_when_laws_were_written_with_another_dictionary(run):
    async def check(today):
        async def recorded():
            return await today.owner.fetchval("SELECT metadata_json->>'fingerprint' FROM pipeline_checkpoint WHERE pipeline_name = 'retag'")
        now = dictionary_fingerprint(await index_concepts(today.owner))
        await today.set(extra_law_ids=[A])
        await today.sync()
        assert await recorded() is None  # `retag` 가 돈 적이 없으면 어차피 모두 봄
        assert (await today.call("retag"))[0] == jobs.OK and await recorded() == now
        await today.set(extra_law_ids=[A, B])
        assert (await today.sync())[1] == 1 and await recorded() == now
        for excluded in ([B], [], [B]):
            await today.set(excluded_law_ids=excluded)
            assert (await today.sync())[1] == 1 and await recorded() == now  # 같은 사전으로 다시 켠 것도
        await today.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, security_level, allowed_depts)"
                                  " VALUES ('T-NEW', '새 용어', '시험', 'base', 'C', '{ALL_EMP}')")
        assert (await today.sync())[1] == 0 and await recorded() == now  # 아무것도 쓰지 않은 날
        await today.set()
        assert (await today.sync())[1] == 1 and await recorded() == ""  # 다시 켜며 새 사전으로 씀
    run(check)


def test_eval_script_knows_the_new_versions(run):
    """평가 스크립트의 "시행 중인 판"이 옛 번호 · 새 번호 모두 앱의 조건과 같음."""
    async def check(today):
        today.source.worlds[A].items.append(("2027-03-01", "2026-12-20", 101, ""))
        await today.set(extra_law_ids=[A])
        await today.sync()
        assert await laws_in_force(today.conn, day("2026-12-25")) == {(code_of(A), "20261210-100")}
        assert await laws_in_force(today.conn, day("2027-03-01")) == {(code_of(A), "20270301-101")}
    run(check)


# ---- 청크 지우기

def test_purge_removes_only_chunks_that_never_come_back(run, tmp_path):
    async def check(today):
        future = ("2027-03-01", "2026-12-20", 101, "")
        await _install(today, tmp_path, [row | {"title": "시험법100"} for row in _old(1, 2)])
        await today.set(extra_law_ids=[B])
        today.source.worlds[A].items.append(future)
        await today.sync()
        today.source.worlds[A].items.insert(1, ("2027-01-15", "2026-12-24", 90, ""))  # 앞에 끼어든 개정: 101 의 글이 바뀜
        await today.sync()
        await today.set(excluded_law_ids=[B])
        await today.sync()
        everything = ["20261210-100", "20261210-200", "20270115-90", "20270301-101", "20270301-101.2"]
        assert await today.chunks() == [*everything, "v1.0"]
        async with advisory_lock(today.owner, RECONCILE_LOCK, "scheduled-job:law_sync"):
            assert await today.call("purge_law_chunks") == (jobs.OK, 0, 0)  # 동기화가 도는 동안에는 건너뜀
        code, done, failed = await today.call("purge_law_chunks")
        assert (code, failed) == (jobs.OK, 0) and done > 2
        assert await today.chunks() == [v for v in everything if v != "20270301-101"]
        assert await today.owner.fetchval("SELECT count(*) FROM law_reference") == 7
        assert (await today.call("purge_law_chunks"))[1] == 0
        today.source.worlds[A].items.pop(1)  # 끼어든 개정이 취소돼 지운 판의 글이 다시 필요해짐
        assert (await today.sync())[0] == jobs.OK and "20270301-101.3" in await today.chunks()
    run(check)


def test_purge_waits_for_an_unfinished_pack(run, tmp_path):
    """이어서 설치할 때 앞에 넣은 줄과 청크가 그대로여야 함."""
    async def check(today):
        rows = [row | {"title": "시험법100"} for row in _old(1, 2)]
        await _install(today, tmp_path, rows)
        await today.owner.execute("UPDATE law_reference SET status = 'repealed'")
        await today.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"status\": \"installing\"}'")
        assert await today.call("purge_law_chunks") == (jobs.OK, 0, 0)
        await today.owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"status\": \"complete\"}'")
        assert await today.call("purge_law_chunks") == (jobs.OK, 2, 0)
    run(check)

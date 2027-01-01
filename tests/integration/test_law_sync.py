"""법 하나를 맞추는 함수(`rag_pipeline.law.sync`)를 실제 PG 와 `rag_pipeline` 계정으로. 법제처는 가짜(law_common), 마지막 시험만 실제 연결
코드에 가짜 전송을 끼움. 날마다의 답은 검색과 같은 조건(`law_current`)으로 봄."""
import asyncio
import json
import logging
from datetime import timedelta
from itertools import permutations
from pathlib import Path

import asyncpg
import httpx
import pytest
from fakes import tiny_tokenizer_path
from fakes_pack import law as pack_law, write_pack
from integration_common import keep_process_dictionary
from law_common import (
    REPEAL,
    CountingEmbedder,
    RuleWorld,
    World,
    body_text,
    day,
    in_force,
    law_body,
    most_versions_on_a_day,
    snapshot,
)
from storage_fakes import MemoryLawRawStore
from test_api_rate_limits import isolated_db

from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.law.ports import LawSourceError
from rag_pipeline.law.source import LawGoKrSource
from rag_pipeline.law.store import old_laws, stored_versions
from rag_pipeline.law.sync import LawTools, drop_law, identify, sync_law, use_stored
from rag_pipeline.law.versions import LawRejected, version_name
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_store import apply_pack
from rag_pipeline.storage import StorageTransientError
from rag_shared.embed_tokens import load_tokenizer

LAW = "001872"
CODE = f"LAW-API-{LAW}"
RULE_CODE = "LAW-API-ADM-777"
TOKENIZER = load_tokenizer(tiny_tokenizer_path())
__all__ = ["keep_process_dictionary"]


class Bench:
    """`rag_pipeline` 으로 붙은 연결과 가짜 도구."""

    def __init__(self, conn, owner, name):
        self.conn, self.owner, self.name = conn, owner, name
        self.embedder, self.raw = CountingEmbedder(), MemoryLawRawStore()

    async def clear(self):
        await self.owner.execute("DELETE FROM law_reference; DELETE FROM data_sync_log; DELETE FROM pipeline_checkpoint")
        self.embedder, self.raw = CountingEmbedder(), MemoryLawRawStore()

    async def sync(self, world, today=None, law_id=LAW, **kw):
        tools = LawTools(self.conn, world, self.raw, self.embedder, TOKENIZER, today=day(today or world.today))
        return await sync_law(law_id, tools, **kw)

    async def answers(self, on, *codes):
        return [(r["doc_code"], r["law_version"]) for r in await in_force(self.conn, codes or [CODE], on)]

    async def expect(self, items, days):
        """날마다 시행 중인 판이 많아야 하나이고, 그 글이 그날까지의 개정을 모두 담음."""
        for on in days:
            found = await in_force(self.conn, [CODE], on)
            want = body_text(items, on)
            assert [r["content_markdown"].splitlines()[3] for r in found] == ([f"제1조(목적) {want} 을 담은 조문."] if want else []), on
        assert await most_versions_on_a_day(self.conn, CODE) <= 1


@pytest.fixture(scope="module")
def run():
    """`run(async fn(bench))`: 이 파일이 DB 하나를 같이 쓰고 시험마다 법령 줄을 비움."""
    loop = asyncio.new_event_loop()
    context = isolated_db()
    db = loop.run_until_complete(context.__aenter__())

    def call(fn):
        async def go():
            conn = await asyncpg.connect(db.dsn("rag_pipeline"), server_settings={"timezone": "Asia/Seoul"})
            owner = await asyncpg.connect(db.dsn("postgres"))
            try:
                bench = Bench(conn, owner, db.name)
                await bench.clear()
                return await fn(bench)
            finally:
                await conn.close()
                await owner.close()
        return loop.run_until_complete(go())
    yield call
    loop.run_until_complete(context.__aexit__(None, None, None))
    loop.close()


# ---- 판의 기간(계획 3절의 표와 물음 15개)

C, F1, F2, F3 = ("2026-12-10", "2026-06-09", 100, ""), ("2027-01-01", "2026-04-07", 90, ""), ("2027-06-10", "2026-06-09", 101, ""), ("2028-01-01", "2026-06-09", 102, "")
X = ("2027-03-01", "2027-01-15", 200, "")
BASE = [C, F1, F2, F3]
HIDDEN, F9 = ("2027-01-01", "2020-12-29", 224, ""), ("2027-01-01", "2026-12-22", 290, "")  # 같은 날에는 나중에 공포된 F9 만 남음
GONE, AGAIN = ("2027-09-01", "2027-01-09", 230, "타법폐지"), ("2028-03-01", "2027-01-09", 240, "폐지제정")
CASES = {
    "앞날에 끼어든 개정": ([("2026-12-25", BASE), ("2027-01-16", BASE + [X])], ["2027-02-15", "2027-04-01", "2027-07-01", "2028-03-01"]),
    "같은 날 개정이 당일 새벽에 처음 보임": ([("2026-12-25", BASE), ("2027-01-01", BASE + [("2027-01-01", "2026-12-31", 210, "")])],
                               ["2026-12-31", "2027-01-01", "2027-03-01", "2027-07-01"]),
    "공포한 날 바로 폐지": ([("2026-12-25", [C]), ("2027-02-01", [C, ("2027-01-31", "2027-01-31", 220, REPEAL)])],
                   ["2027-01-15", "2027-01-30", "2027-01-31", "2027-02-15"]),
    "앞날의 폐지": ([("2026-12-25", [C]), ("2027-01-10", [C, ("2027-09-01", "2027-01-09", 230, REPEAL)]),
              ("2027-09-15", [C, ("2027-09-01", "2027-01-09", 230, REPEAL)])], ["2027-08-31", "2027-09-01", "2027-10-01"]),
    "폐지 뒤의 새 법, 그 사이에 공포된 개정": ([("2026-12-25", [C]), ("2027-01-10", [C, GONE, AGAIN]), ("2027-10-01", [C, GONE, AGAIN]),
                               ("2027-11-01", [C, GONE, AGAIN, ("2028-06-01", "2027-10-30", 250, "")])],
                              ["2027-08-31", "2027-10-01", "2028-02-29", "2028-03-01", "2028-06-01"]),
    "시행이 뒤로 미뤄짐": ([("2026-12-25", BASE + [X]), ("2027-01-16", BASE + [("2028-06-01", "2027-01-15", 200, "")])],
                  ["2027-04-01", "2027-07-01", "2028-03-01", "2028-07-01"]),
    "시행 예정이 하나뿐인데 미뤄짐": ([("2026-12-25", [C, ("2027-04-28", "2026-11-01", 300, "")]), ("2027-02-01", [C, ("2028-01-01", "2026-11-01", 300, "")])],
                         ["2027-04-28", "2027-06-01", "2027-12-31", "2028-01-01"]),
    "미뤄졌다가 처음 날짜로 돌아옴": ([("2026-12-25", BASE + [X]), ("2027-01-16", BASE), ("2027-01-20", BASE + [X])],
                         ["2027-02-28", "2027-03-01", "2027-07-01", "2028-03-01"]),
    "앞날 판뿐이던 법에 더 이른 판이 끼어듦": ([("2026-12-25", [F1]), ("2026-12-28", [("2026-12-27", "2026-12-26", 80, ""), F1])],
                              ["2026-12-26", "2026-12-27", "2026-12-31", "2027-01-01"]),
    "같은 날에 가려진 판이 미뤄짐": ([("2026-12-25", [C, HIDDEN, F9]), ("2026-12-28", [C, ("2029-01-01", *HIDDEN[1:]), F9])],
                        ["2026-12-31", "2027-01-01", "2028-12-31", "2029-01-01"]),
    "먼저 공포된 판이 같은 날의 목록에 나중에 나타남": ([("2026-12-25", [C, F9]), ("2026-12-28", [C, HIDDEN, F9])], ["2026-12-31", "2027-01-01"]),
    "멈춘 사이 시행됐다가 다시 바뀜": ([("2026-12-25", [C]), ("2027-08-01", [C, ("2027-02-01", "2027-01-20", 110, ""), ("2027-07-01", "2027-05-20", 111, "")])],
                         ["2027-01-31", "2027-02-01", "2027-06-30", "2027-07-01"]),
}


def _tomorrow(today):
    return (day(today) + timedelta(days=1)).isoformat()


@pytest.mark.parametrize("name", CASES)
def test_answer_on_each_day(run, name):
    history, days = CASES[name]

    async def check(bench):
        world = World(LAW, *history[0][::-1])
        for today, items in history:
            await bench.sync(world.on(today, items))
        await bench.expect(items, days)
        before = await snapshot(bench.conn)
        again = await bench.sync(world.on(_tomorrow(today), items))  # 다음 날 한 번 더
        assert (again.added, again.switched) == ((), 0) and await snapshot(bench.conn) == before
        await bench.expect(items, days)
    run(check)


def test_order_of_arrival_does_not_change_the_answer(run):
    """앞날 판이 어느 순서로 하나씩 나타나도 마지막 목록의 답이 같음."""
    async def check(bench):
        for order in permutations([F1, F2, X, F3]):
            await bench.clear()
            items = [C]
            await bench.sync(world := World(LAW, items, "2026-12-25"))
            for n, item in enumerate(order):
                await bench.sync(world.on(f"2026-12-{26 + n}", items := [*items, item]))
            await bench.expect(items, ["2026-12-31", "2027-01-01", "2027-03-01", "2027-06-09", "2027-06-10", "2028-01-01"])
    run(check)


def test_version_changes_at_midnight_without_a_run(run):
    async def check(bench):
        await bench.sync(World(LAW, [C, F1], "2026-12-25"))
        assert await bench.answers("2026-12-31") == [(CODE, "20261210-100")]
        assert await bench.answers("2027-01-01") == [(CODE, "20270101-90")]
    run(check)


def test_text_changed_on_the_eve_is_caught_on_the_day(run):
    """시행일 새벽에 한 번 더 받음. 시행된 뒤에는 다시 받지 않음. 글이 같은 날은 원본도 로그도 늘지 않음."""
    async def check(bench):
        await bench.sync(world := World(LAW, [C, F1], "2026-12-30"))
        before, kept = await snapshot(bench.conn), dict(bench.raw.objects)
        world.asked.clear()
        await bench.sync(world.on("2026-12-31", [C, F1]))
        assert world.asked == [("2027-01-01", 90)]
        assert await snapshot(bench.conn) == before and bench.raw.objects == kept
        world.fail[90] = lambda body: law_body(LAW, "시험법", body.text.effective, "전날 저녁에 바뀐 글")
        assert (await bench.sync(world.on("2027-01-01", [C, F1]))).added == ("20270101-90.2",)
        assert await bench.answers("2027-01-01") == [(CODE, "20270101-90.2")]
        world.asked.clear()
        assert (await bench.sync(world.on("2027-01-02", [C, F1]))).added == () and world.asked == []
    run(check)


def test_only_the_changed_text_is_embedded_and_logged(run):
    async def check(bench):
        first = await bench.sync(world := World(LAW, BASE, "2026-12-25"))
        assert first.added == ("20261210-100", "20270101-90", "20270610-101", "20280101-102")
        assert first.changed_articles == 4 + 3  # 처음 판은 조문 전부, 뒤의 판은 바뀐 제1조만
        assert len(bench.embedder.texts) == len(set(bench.embedder.texts))
        chunks = await bench.conn.fetchval("SELECT count(*) FROM law_chunk") // 4
        bench.embedder.texts.clear()
        second = await bench.sync(world.on("2027-01-16", BASE + [X]))
        assert second.added == ("20270301-200", "20270610-101.2", "20280101-102.2")
        assert 0 < len(bench.embedder.texts) <= 3 and chunks > 1
        assert await bench.conn.fetchval("""
            SELECT count(*) FROM law_chunk a JOIN law_chunk b USING (section_path, content) WHERE a.embedding::text <> b.embedding::text""") == 0
        rows = await bench.conn.fetch("SELECT sync_kind, source_key, sync_version, changed_count, status, raw_uri FROM data_sync_log ORDER BY executed_at, sync_version")
        assert [tuple(r)[:5] for r in rows[-3:]] == [("law_sync", CODE, name, 1, "synced") for name in second.added]
        assert rows[-1]["raw_uri"] == f"store://law/law/{CODE}/20280101-102.2.json" and len(bench.raw.objects) == 7
        stored = await bench.conn.fetchrow("SELECT * FROM law_reference WHERE law_version = '20270610-101.2'")
        assert (stored["source_type"], stored["category"], stored["title"]) == ("api", "company_added", "시험법")
    run(check)


def test_the_short_name_follows_the_list(run):
    async def steps(bench):
        world = World(LAW, [("2026-01-01", "2025-12-01", 10, "제정")], "2026-06-01")
        for alias in ("시험약칭", None, "새 약칭"):
            world.alias = alias
            await bench.sync(world)
            assert await bench.conn.fetchval("SELECT metadata_json ->> $1 FROM pipeline_checkpoint WHERE pipeline_name = 'law-names'", LAW) == alias
    run(steps)


def test_version_whose_chunks_were_removed_is_stored_again(run):
    async def check(bench):
        await bench.sync(world := World(LAW, BASE + [X], "2026-12-25"))
        await bench.sync(world.on("2027-01-16", BASE))
        await bench.owner.execute("DELETE FROM law_chunk c USING law_reference r WHERE r.law_version_id = c.law_version_id AND r.status = 'repealed'")
        again = await bench.sync(world.on("2027-01-17", BASE + [X]))
        assert again.added == ("20270301-200.2", "20270610-101.3", "20280101-102.3")
        await bench.expect(BASE + [X], ["2027-03-01", "2027-07-01", "2028-03-01"])
    run(check)


ONLY = ("2027-04-28", "2026-11-01", 300, "")  # 앞날 판뿐이던 법
REPLACED = {  # 밀려난 판이 저장된 기간만으로는 쓰던 판처럼 보이는 경우
    "폐지 뒤 날짜로 예정됐다가 취소됨": [("2026-12-25", [C, ("2027-10-01", "2026-12-01", 200, "")]),
                          ("2026-12-26", [C, ("2027-09-01", "2026-12-26", 230, REPEAL)])],
    "같은 날의 뒤 판이 취소됨": [("2026-12-25", [C, F1]), ("2026-12-26", [C, F1, ("2027-01-01", "2026-12-25", 210, "")]), ("2026-12-27", [C, F1])],
    "앞날 판뿐이던 법이 미뤄짐": [("2026-12-25", [ONLY]), ("2026-12-26", [("2028-01-01", *ONLY[1:])])],
    "앞날 판뿐이던 법이 시행 전에 폐지됨": [("2026-12-25", [ONLY]), ("2026-12-27", [("2020-01-01", "2019-12-01", 5, ""), ("2026-12-26", "2026-12-26", 230, REPEAL)])],
}


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize("name", REPLACED)
def test_replaced_versions_do_not_come_back_with_the_law(run, name, purged):
    """법제처에 묻지 않고 뺐다가 다시 쓰면 빼기 전과 같음. 밀려난 판의 청크를 아직 지우지 않았어도."""
    async def check(bench):
        world = World(LAW, [], "2026-12-25")
        for today, items in REPLACED[name]:
            await bench.sync(world.on(today, items))
            if purged:
                await bench.owner.fetchval("SELECT fn_purge_law_chunks()")
        rows = "SELECT law_version, status, effective_to FROM law_reference ORDER BY law_version_id"
        before = await bench.owner.fetch(rows)
        assert [r for r in before if r["status"] == "repealed"]
        assert await use_stored(bench.conn, LAW, [], day(today)) == 0  # 뺀 적이 없으면 그대로
        await drop_law(bench.conn, LAW)
        await use_stored(bench.conn, LAW, [], day(today))
        assert await bench.owner.fetch(rows) == before
    run(check)


def test_version_replaced_while_the_company_had_dropped_the_law_does_not_come_back(run):
    """뺀 동안 밀려난 판은 다시 받을 때 이미 꺼져 있음: 그때도 밀려난 것으로 적어야 다음에 뺐다가 켤 때 섞이지 않음."""
    async def check(bench):
        await bench.sync(world := World(LAW, [C, X], "2026-12-25"))
        await drop_law(bench.conn, LAW)
        await bench.sync(world.on("2026-12-27", [C, F1]))
        before = await bench.answers("2027-03-01")
        await drop_law(bench.conn, LAW)
        await use_stored(bench.conn, LAW, [], day("2026-12-27"))
        assert await bench.answers("2027-03-01") == before == [(CODE, "20270101-90")] and await most_versions_on_a_day(bench.conn, CODE) == 1
    run(check)


def test_stored_versions_come_in_the_order_they_were_written(run):
    """판 이름의 글자 순이면 열 번째 글이 두 번째 글보다, 일련번호 1000 이 999 보다 앞에 옴."""
    async def check(bench):
        names = ["20261210-999", "20261210-999.2", "20261210-999.10", "20261210-1000", "20270101-5"]
        await bench.owner.executemany("INSERT INTO law_reference (law_version_id, doc_code, law_version, title, effective_from, content_markdown)"
                                      " VALUES (gen_random_uuid(), $1, $2, '시험법', $3, '글')",
                                      [(CODE, name, day(f"{name[:4]}-{name[4:6]}-{name[6:8]}")) for name in reversed(names)])
        assert [version_name(r.entry, r.revision) for r in await stored_versions(bench.conn, CODE)] == names
    run(check)


def test_version_turned_on_again_uses_the_dictionary_of_that_day(run):
    """꺼진 판은 밤 재표시가 건너뜀: 그 사이 더한 용어로 찾을 수 있어야 함. 켜져 있던 판은 밤 재표시의 몫이라 그대로."""
    async def check(bench):
        await bench.sync(world := World(LAW, [C, X], "2026-12-25"))
        await bench.sync(world.on("2026-12-26", [C]))
        await bench.owner.execute("INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, security_level, allowed_depts)"
                                  " VALUES ('T-LAW-AGAIN', '번째 조문', '시험', 'base', 'C', '{ALL_EMP}')")
        try:
            assert (await bench.sync(world.on("2026-12-27", [C, X]))).added == ()
        finally:
            await bench.owner.execute("DELETE FROM ontology_concept WHERE concept_id = 'T-LAW-AGAIN'")
        found = await bench.conn.fetch("SELECT law_version, bool_and(tsv @@ '번째조문'::tsquery) AS term FROM law_chunk JOIN law_reference USING (law_version_id)"
                                       " WHERE content LIKE '%번째 조문%' GROUP BY 1")
        assert dict(found) == {"20261210-100": False, "20270301-200": True}
    run(check)


def test_dictionary_edit_in_progress_is_waited_for(run):
    """용어를 고치는 트랜잭션이 끝난 뒤의 사전으로 넣어야 함: 기다리지 않으면 옛 용어로 표시한 청크가 남음."""
    async def check(bench):
        edit = bench.owner.transaction()
        await edit.start()
        await lock_dictionary(bench.owner, shared=False)
        task = asyncio.create_task(bench.sync(World(LAW, [C], "2026-12-25")))
        pid = bench.conn.get_server_pid()
        async with asyncio.timeout(10):
            while not await bench.owner.fetchval("SELECT EXISTS (SELECT FROM pg_locks WHERE pid = $1 AND locktype = 'advisory' AND NOT granted)", pid):
                assert not task.done(), "사전 잠금을 기다리지 않고 넣음"
                await asyncio.sleep(0.02)
        await edit.rollback()
        assert (await task).added == ("20261210-100",)
    run(check)


# ---- 받지 못하거나 이상한 답: 있는 것이 그대로이고 다음 날 들어옴

def _broken(change):
    return lambda body: change(body)


SHORT = _broken(lambda b: law_body(LAW, "시험법", b.text.effective, "짧아짐", articles=1))
FAILURES = {
    "시간 초과": (LawSourceError("TimeoutError", "101"), LawSourceError),
    "HTML": (LawSourceError("NOT_LAW_JSON", "101"), LawSourceError),
    "다른 법": (_broken(lambda b: law_body("000001", "다른 법", b.text.effective, "x")), LawRejected),
    "다른 시행일": (_broken(lambda b: law_body(LAW, "시험법", day("2020-01-01"), "x")), LawRejected),
    "조문 없음": (_broken(lambda b: law_body(LAW, "시험법", b.text.effective, "x", articles=0)), LawRejected),
    "절반으로 줄어듦": (SHORT, LawRejected),
}


@pytest.mark.parametrize("name", FAILURES)
def test_one_bad_body_leaves_the_law_as_it_was(run, name):
    change, error = FAILURES[name]

    async def check(bench):
        await bench.sync(world := World(LAW, BASE, "2026-12-25"))
        before = await snapshot(bench.conn)
        world.on("2027-01-16", BASE + [X]).fail[101] = change  # 끼어든 판 뒤의 판 하나가 잘못 옴
        with pytest.raises(error):
            await bench.sync(world)
        assert await snapshot(bench.conn) == before
        world.fail.clear()
        await bench.sync(world.on("2027-01-17", BASE + [X]))
        await bench.expect(BASE + [X], ["2027-02-15", "2027-04-01", "2027-07-01", "2028-03-01"])
    run(check)


def test_shortened_law_is_accepted_by_name(run):
    async def check(bench):
        await bench.sync(world := World(LAW, [C], "2026-12-25"))
        world.on("2027-01-16", [C, X]).fail[200] = SHORT
        with pytest.raises(LawRejected, match=f"^{CODE}@20270301-200: SHRUNK$"):
            await bench.sync(world, accept=["20270101-90"])
        assert (await bench.sync(world, accept=["20270301-200"])).added == ("20270301-200",)
        assert (await bench.sync(world.on("2027-01-17", [C, X]))).added == ()  # 받은 뒤에는 이름이 없어도 됨
        assert world.asked[-2:] == [("2027-03-01", 200)] * 2  # 앞날 판이라 날마다 다시 받지만 걸리지 않음
        earlier = ("2027-02-01", "2027-01-17", 150, "")
        done = await bench.sync(world.on("2027-01-18", [C, earlier, X]))  # 앞에 끼어든 개정 때문에 짧은 판을 다시 받는 날도
        assert done.added == ("20270201-150",) and world.asked[-1] == ("2027-03-01", 200)
    run(check)


@pytest.mark.parametrize("items, code", [([], "EMPTY_LIST"), ([C], "INCOMPLETE_LIST")])
def test_empty_or_cut_list_changes_nothing(run, items, code):
    async def check(bench):
        await bench.sync(world := World(LAW, BASE, "2026-12-25"))
        before = await snapshot(bench.conn)
        world.on("2026-12-26", items)._state = lambda item: "past"
        with pytest.raises(LawRejected, match=code):
            await bench.sync(world)
        assert await snapshot(bench.conn) == before
    run(check)


def test_storage_or_embedding_failure_changes_nothing_and_the_raw_name_moves_on(run):
    async def check(bench):
        world = World(LAW, [C], "2026-12-25")
        bench.embedder.fail = True
        with pytest.raises(InstallError):
            await bench.sync(world)
        assert await snapshot(bench.conn) == [[], [], []] and len(bench.raw.objects) == 1
        bench.embedder.fail = False
        world.title = "이름이 바뀐 시험법"  # 원본만 남은 사이 글이 달라짐: 먼저 쓴 원본은 그대로 두고 다음 번호로
        assert (await bench.sync(world)).added == ("20261210-100.2",)
        assert (await bench.sync(world.on("2026-12-26", [C]))).added == ()

        class Down(MemoryLawRawStore):
            def put_once(self, key, data):
                raise StorageTransientError("down")
        before, bench.raw = await snapshot(bench.conn), Down()
        with pytest.raises(StorageTransientError):
            await bench.sync(world.on("2026-12-27", BASE))
        assert await snapshot(bench.conn) == before
    run(check)


# ---- 옛 번호(팩)의 줄

def _old(*parts, serial="100", start="2026-12-10"):
    codes = [f"LAW-API-{serial}-P{n:02d}" for n in parts]
    return [pack_law(code, "v1.0", start=start, content=f"### 제{n}조 (옛)\n옛 조문 {n}") | {"title": f"[법령 원문] 시험법 ({n}/{len(codes)})"}
            for n, code in enumerate(codes, 1)]


async def _install(bench, root, laws, embedder=None):
    pack = load_pack(write_pack(root, "law", laws=laws), tokenizer=TOKENIZER)
    return await apply_pack(bench.conn, pack, bench.name, embedder_factory=lambda: embedder or CountingEmbedder())


async def _sync_with_old(bench, world):
    found = await old_laws(bench.conn)
    for old in found:
        assert await identify(world, old) == LAW
    return await bench.sync(world, old=found)


OLD_CODES = ["LAW-API-100-P01", "LAW-API-100-P02", CODE]


def test_old_rows_give_way_to_the_new_number(run, tmp_path):
    async def check(bench):
        await _install(bench, tmp_path, _old(1, 2))
        old, = await old_laws(bench.conn)
        assert (old.serial, old.is_rule, old.title, old.category, len(old.doc_codes)) == (100, False, "시험법", "labor_law", 2)
        assert (await _sync_with_old(bench, World(LAW, [C, F1], "2026-12-25"))).old_off == 2
        assert await bench.answers("2026-12-25", *OLD_CODES) == [(CODE, "20261210-100")]
        assert await bench.conn.fetchval("SELECT category FROM law_reference WHERE doc_code = $1 LIMIT 1", CODE) == "labor_law"
        assert await old_laws(bench.conn) == []
    run(check)


def test_first_version_is_compared_with_all_old_rows_together(run, tmp_path):
    async def check(bench):
        await _install(bench, tmp_path, _old(*range(1, 10)))  # 옛 줄 아홉에 조문 아홉, 새 판은 넷
        world = World(LAW, [C], "2026-12-25")
        with pytest.raises(LawRejected, match="SHRUNK"):
            await _sync_with_old(bench, world)
        assert (await bench.sync(world, old=await old_laws(bench.conn), accept=["20261210-100"])).old_off == 9
    run(check)


def test_new_version_that_was_turned_off_does_not_turn_off_old_rows(run, tmp_path):
    async def check(bench):
        await bench.sync(world := World(LAW, [C], "2026-12-25"))
        await _install(bench, tmp_path, _old(1, 2))
        world.on("2026-12-26", [("2027-03-01", "2026-12-10", 100, "")])  # 시행이 시작된 판이 목록에서 사라지고 앞날로 미뤄짐
        done = await _sync_with_old(bench, world)
        assert (done.switched, done.old_off) == (1, 0)
        assert [code for code, _ in await bench.answers("2026-12-26", *OLD_CODES)] == OLD_CODES[:2]
    run(check)


def test_old_rows_stay_while_every_new_version_is_in_the_future(run, tmp_path):
    async def check(bench):
        await _install(bench, tmp_path, _old(1, 2))
        world = World(LAW, [("2027-01-01", "2026-12-01", 100, "")], "2026-12-25")
        assert (await _sync_with_old(bench, world)).old_off == 0
        assert [code for code, _ in await bench.answers("2026-12-25", *OLD_CODES)] == OLD_CODES[:2]
        assert (await _sync_with_old(bench, world.on("2027-01-01", world.items))).old_off == 2
        assert await bench.answers("2027-01-01", *OLD_CODES) == [(CODE, "20270101-100")]
    run(check)


@pytest.mark.parametrize("pack_first", [True, False])
def test_law_repealed_after_the_pack_was_made(run, tmp_path, pack_first):
    """폐지된 법에는 오늘 시행 중인 새 판이 없어도 옛 줄이 꺼짐. 폐지 전 날짜는 새 번호의 옛 조문이 답함."""
    async def check(bench):
        world = World(LAW, [C, ("2026-12-20", "2026-12-20", 220, REPEAL)], "2026-12-25")
        if pack_first:
            await _install(bench, tmp_path, _old(1, 2))
        await _sync_with_old(bench, world)
        if not pack_first:
            await bench.sync(world)
            await _install(bench, tmp_path, _old(1, 2))
            assert (await _sync_with_old(bench, world.on("2026-12-26", world.items))).old_off == 2
        assert await bench.answers("2026-12-19", *OLD_CODES) == [(CODE, "20261210-100")]
        assert await bench.answers("2026-12-20", *OLD_CODES) == await bench.answers("2026-12-25", *OLD_CODES) == []
        await bench.expect(world.items, ["2026-12-19", "2026-12-25"])
    run(check)


def test_unfinished_pack_can_be_resumed_after_a_sync(run, tmp_path):
    async def check(bench):
        class Second(CountingEmbedder):
            def embed_passages(self, texts):
                self.fail = bool(self.texts)
                return super().embed_passages(texts)
        with pytest.raises(InstallError):
            await _install(bench, tmp_path, _old(1, 2), Second())
        world = World(LAW, [C], "2026-12-25")
        assert (await _sync_with_old(bench, world)).old_off == 0
        assert (await _install(bench, tmp_path, _old(1, 2)))["status"] == "installed"
        assert (await _sync_with_old(bench, world.on("2026-12-26", [C]))).old_off == 2  # 동기화 뒤에 들어온 팩도 다음 실행에서
        assert await bench.answers("2026-12-26", *OLD_CODES) == [(CODE, "20261210-100")]
    run(check)


def test_old_row_with_another_title_is_not_matched(run, tmp_path):
    async def check(bench):
        await _install(bench, tmp_path, _old(1))
        with pytest.raises(LawRejected, match="OTHER_TITLE"):
            await identify(World(LAW, [C], "2026-12-25", title="다른 법"), (await old_laws(bench.conn))[0])
    run(check)


# ---- 행정규칙

def _rule_sync(bench, world, today, **kw):
    return bench.sync(world, today, law_id="ADM-777", **kw)


def test_rule_versions_follow_each_other(run):
    async def check(bench):
        world = RuleWorld("777", ("2026-07-15", 500))
        assert (await _rule_sync(bench, world, "2026-12-25")).added == ("20260715-500",)
        assert (await _rule_sync(bench, world, "2026-12-26")).added == ()
        world.now = ("2026-12-27", 501)
        await _rule_sync(bench, world, "2026-12-27")
        assert [await bench.answers(d, RULE_CODE) for d in ("2026-12-26", "2026-12-27")] == [[(RULE_CODE, "20260715-500")], [(RULE_CODE, "20261227-501")]]
        world.now = ("2026-12-27", 499)  # 같은 시행일로 새 일련번호: 뒤에 받은 것만 켬
        await _rule_sync(bench, world, "2026-12-28")
        assert await bench.answers("2026-12-28", RULE_CODE) == [(RULE_CODE, "20261227-499")]
        world.now = ("2026-12-26", 502)  # 시행일이 앞당겨져도 지금 판이 이김
        await _rule_sync(bench, world, "2026-12-29")
        assert await bench.answers("2026-12-29", RULE_CODE) == [(RULE_CODE, "20261226-502")]
        assert await most_versions_on_a_day(bench.conn, RULE_CODE) == 1
    run(check)


def test_missing_rule_ends_once_and_can_come_back(run):
    async def check(bench):
        world = RuleWorld("777", ("2026-07-15", 500))
        await _rule_sync(bench, world, "2026-12-25")
        before = await snapshot(bench.conn)
        world.now = None
        with pytest.raises(LawSourceError):  # 두 번째 물음도 답이 없으면 장애
            await _rule_sync(bench, world, "2026-12-26")
        assert await snapshot(bench.conn) == before
        world.repealed[500], world.still_in_force = "2026-07-15", True
        with pytest.raises(LawSourceError):  # "없음"이라면서 옛 번호로는 현행이라는 답: 믿을 수 없음
            await _rule_sync(bench, world, "2026-12-26")
        assert await snapshot(bench.conn) == before
        world.still_in_force = False
        assert [(await _rule_sync(bench, world, d)).ended for d in ("2026-12-27", "2026-12-28", "2026-12-29")] == [True, False, False]
        assert len(await bench.answers("2026-12-26", RULE_CODE)) == 1 and await bench.answers("2026-12-27", RULE_CODE) == []
        world.now = ("2026-07-15", 500)
        assert (await _rule_sync(bench, world, "2026-12-30")).added == ()
        assert await bench.answers("2026-12-30", RULE_CODE) == [(RULE_CODE, "20260715-500")]
    run(check)


def test_days_without_the_rule_stay_empty_when_it_returns_with_a_new_serial(run):
    async def check(bench):
        world = RuleWorld("777", ("2026-07-15", 500))
        await _rule_sync(bench, world, "2026-12-25")
        world.now, world.repealed[500] = None, "2026-07-15"
        await _rule_sync(bench, world, "2026-12-27")
        for today, version in (("2027-03-01", ("2027-03-01", 600)), ("2027-03-02", ("2027-03-01", 600)), ("2027-05-01", ("2027-05-01", 601))):
            world.now = version
            await _rule_sync(bench, world, today)
        days = ("2026-12-26", "2026-12-27", "2027-02-28", "2027-03-01", "2027-04-30", "2027-05-01")
        assert [[name for _, name in await bench.answers(d, RULE_CODE)] for d in days] == [
            ["20260715-500"], [], [], ["20270301-600"], ["20270301-600"], ["20270501-601"]]
    run(check)


def test_rule_gone_before_the_first_sync(run, tmp_path):
    async def check(bench):
        rows = [row | {"title": "[행정규칙·고시] 시험고시"} for row in _old(1, serial="ADM-500", start="2026-07-15")]
        await _install(bench, tmp_path, rows)
        world = RuleWorld("777", None)
        world.repealed[500] = "2026-07-15"
        old, = await old_laws(bench.conn)
        assert old.is_rule and await identify(world, old) == "ADM-777"
        done = await _rule_sync(bench, world, "2026-12-25", old=[old])
        assert (done.added, done.ended, done.old_off) == (("20260715-500",), True, 1)
        codes = [RULE_CODE, "LAW-API-ADM-500-P01"]
        assert await bench.answers("2026-12-24", *codes) == [(RULE_CODE, "20260715-500")] and await bench.answers("2026-12-25", *codes) == []
    run(check)


# ---- 실제 연결 코드로 끝까지: 인증키가 남지 않음

def test_no_key_in_database_storage_or_logs(run, caplog, capsys):
    key, raw = "zqkeyzq", (Path(__file__).parents[1] / "fixtures" / "law" / "law_labor.json").read_bytes()
    row = {"법령ID": LAW, "시행일자": "20261208", "공포일자": "20260407", "법령일련번호": "285279", "현행연혁코드": "현행", "제개정구분명": "일부개정",
           "법령상세링크": f"/DRF/lawService.do?OC={key}&MST=285279"}
    failing = []

    def answer(request):
        if failing:
            raise httpx.ConnectError(str(request.url))
        if request.url.path.endswith("lawSearch.do"):
            return httpx.Response(200, json={"LawSearch": {"totalCnt": "1", "law": row}})
        return httpx.Response(200, content=raw)

    async def check(bench):
        source = LawGoKrSource(key, interval_s=0, transport=httpx.MockTransport(answer))
        assert (await bench.sync(source, "2026-12-25")).added == ("20261208-285279",)
        failing.append(True)
        with pytest.raises(LawSourceError) as caught:
            await bench.sync(source, "2026-12-26")
        await source.aclose()
        assert key not in repr(caught.value) + json.dumps([[dict(r) for r in rows] for rows in await snapshot(bench.conn)], default=str)
        assert bench.raw.objects == {f"law/{CODE}/20261208-285279.json": raw}
        titles = [r["content_markdown"].count("### 제76조의2 (직장 내 괴롭힘의 금지)") for r in await in_force(bench.conn, [CODE], "2026-12-25")]
        assert titles == [1]
    with caplog.at_level(logging.DEBUG):
        run(check)
    out = capsys.readouterr()
    assert key not in caplog.text + out.out + out.err

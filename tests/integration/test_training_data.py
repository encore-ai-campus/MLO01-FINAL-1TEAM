"""학습 자료 만들기: 실제 `rag_pipeline` 권한으로. A급 · B급 · 모르는 등급은 0줄, 글과 번호는 어디에도 없음."""
import asyncio
import json
from uuid import uuid4

import asyncpg
import pytest
from jobs_common import caller
from test_api_rate_limits import isolated_db
from storage_fakes import prepare_folder
from test_ingest_reservation_recovery import rustfs

import train_model
from rag_pipeline.jobs import __main__ as jobs, training
from rag_pipeline.parquet_file import read_rows
from rag_pipeline.config import Config
from rag_pipeline.storage import StorageContentError, factory
from rag_shared.models import trained_with
from rag_shared.policy_settings import DEFAULTS

EMBED = "kure-test"
LEVELS = {"C1": "C", "C2": "C", "D1": "D", "B1": "B", "A1": "A"}
QUESTIONS = {"외주 대금 정산 기한은 언제인가요": 0, "출장비 한도는 얼마인가요": 1, "외주 대금 정산 기한은 언제인가요?": 0}  # 같은 말은 같은 묶음


def chunk(doc, n=1, grade=..., **numbers):
    return {"chunk_id": f"{doc}::v1.0::c{n:03}", "grade": LEVELS.get(doc) if grade is ... else grade, "bm25": 3.5, "keyword_rank": n, "rrf": 0.01} | numbers


def run_of(*candidates, embedding=EMBED, policy=None, fallback=False, evidence=(), first="C2", **more):
    attempt = {"attempt_no": 0, "query": "question", "strategy": "hybrid", "is_fallback": fallback, "reason_codes": [], "hits": {}, "ms": {}, "judged": {"lacking": False, "chunks": 10, "pieces": []}}
    versions = {"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": "v1", "embedding": embedding, "data": "2026-12-27T10:00:00+09:00", "policy": policy or {}} | more
    return {"attempts": [attempt | {"candidates": [chunk(first)]}, attempt | {"attempt_no": 1, "candidates": list(candidates)}], "evidence": list(evidence), "rewrite": "none", "sentences": None, "llm_error": None,
            "ms": {}, "versions": versions}


@pytest.fixture
def lab(monkeypatch, capsys, tmp_path):
    """`lab(async (owner, call, answer, made))`. `answer` 는 표시된 답변 하나를 넣고, `made` 는 만든 자료를 읽음."""
    monkeypatch.setenv("RAW_BUCKET", "raw")
    monkeypatch.setenv("EMBED_MODEL", EMBED)
    monkeypatch.setenv("TRAINING_STORE", f"file://{prepare_folder(tmp_path / 'store', 'training')}")

    def made():
        (path,) = tmp_path.glob("store/training/ranking/*/manifest.json")
        manifest = json.loads(path.read_text())
        return manifest, [row for rows in read_rows(path.with_name(manifest["file"])) for row in rows], path

    def run(work, *, enabled=True):
        async def go():
            async with isolated_db() as db:
                await db.owner.executemany("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ($1, '비밀 제목', 'official_policy', 'FIN', $2, $3)",
                                           [(doc, level, {"C": ["ALL_EMP"], "D": ["PUBLIC"]}.get(level, ["FIN"])) for doc, level in LEVELS.items()])
                if enabled:
                    await db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('training_data', '{\"enabled\": true}')")

                async def answer(run, question="출장비 한도는 얼마인가요", label="sufficient", useful=None, golden=False):
                    trace = f"qa-{uuid4().hex}"
                    await db.owner.execute("INSERT INTO answer_run VALUES ($1, now(), $2::jsonb)", trace, json.dumps(run))
                    await db.owner.execute("INSERT INTO answer_feedback (query_text, answer_snapshot, feedback_type, trace_id, evidence_label, useful_chunk_ids, labeled_at, is_golden_candidate) VALUES ($1, '비밀 답변', 'like', $2, $3, $4, now(), $5)",
                                           question, trace, label, useful, golden)
                    return trace
                await work(db.owner, caller(db, monkeypatch, capsys), answer, made)
        asyncio.run(go())
    return run


def test_the_labeled_answers_become_numbers_in_groups(lab):
    async def work(owner, call, answer, made):
        for question in QUESTIONS:
            await answer(run_of(chunk("C1", cosine=0.5, vector_rank=1), chunk("D1", 2), evidence=["C1::v1.0::c001"]), question, "partial", ["D1::v1.0::c002"])
        await answer(run_of(chunk("C2")), "전혀 다른 휴가 이야기", "insufficient")
        assert await call("build_training_data") == (jobs.OK, 4, 0)
        manifest, rows, path = made()
        assert (manifest["answers"], manifest["groups"], manifest["rows"], manifest["with_useful_chunks"], manifest["grade_a"]) == (4, 3, 7, 3, 0) and manifest["labels"] == {"insufficient": 1, "partial": 3}
        assert manifest["trained_with"] == {"embedding": trained_with.of_embedding(EMBED), "search_tuning": trained_with.of_tuning(DEFAULTS["search_tuning"]), "dictionary": trained_with.of_dictionary([tuple(r) for r in await owner.fetch(training.TERMS_SQL)])}
        assert manifest["versions"] == {"code": "0123456789abcdef", "prompt": "fedcba9876543210", "dictionary": "v1", "embedding": EMBED, "data": "2026-12-27T10:00:00+09:00", "policy": manifest["versions"]["policy"]}
        assert {(r["handed"], r["useful"], r["cosine"], r["keyword_rank"]) for r in rows if r["label"] == "partial"} == {(True, None, 0.5, 1), (False, True, None, 2)}
        assert {r["useful"] for r in rows if r["label"] == "insufficient"} == {None}
        assert len({r["group"] for r in rows if r["label"] == "partial"}) == 2 and set(rows[0]) == set(training.COLUMNS)
        # 글 · 번호 · 사람이 자료와 설명서에 없음
        whole = json.dumps([manifest, rows], ensure_ascii=False)
        assert not [w for w in ("비밀", "정산", "휴가", "::", "qa-", "C1", "D1") if w in whole]
        assert not [w for w in ("비밀", "정산", "::v1.0") if w.encode() in path.with_name("rows.parquet").read_bytes()]
        await asyncio.sleep(1)  # 폴더 이름의 때가 초까지라 같은 초에 다시 만들면 거절됨
        assert await call("build_training_data") == (jobs.OK, 4, 0)  # 다시 만들면 새 폴더
    lab(work)


def test_answers_that_name_the_llm_and_a_dictionary_with_a_fingerprint_are_used_too(lab):
    async def work(owner, call, answer, made):
        named = {"llm": "compatible/m@0123456789abcdef", "dictionary": f"v1@{'0' * 32}"}
        await answer(run_of(chunk("C1"), **named))
        assert await call("build_training_data") == (jobs.OK, 1, 0)
        manifest, _, path = made()
        versions = manifest["versions"]
        assert versions["dictionary"] == named["dictionary"] and "llm" not in versions  # 순위 모델은 LLM 과 관계없음
        assert train_model.read_data(path).manifest == manifest  # 만든 자료를 학습 명령이 받음
    lab(work)


@pytest.mark.parametrize("why, run", [
    ("grade", run_of(chunk("C1"), chunk("A1"))), ("grade", run_of(chunk("C1"), chunk("D1", grade="A"))), ("grade", run_of(chunk("C1", grade=None))),
    ("grade", run_of(chunk("C1"), chunk("GONE", grade="C"))), ("grade", run_of(chunk("C1"), first="A1")), ("grade", run_of(chunk("C1"), chunk("B1"))), ("grade", run_of(chunk("C1", grade="B"))),
    ("channel_failed", run_of(chunk("C1"), fallback=True)), ("channel_failed", run_of()), ("other_settings", run_of(chunk("C1"), embedding="other")), ("other_settings", run_of(chunk("C1"), policy={"search_tuning": 9}))])
def test_an_answer_that_may_not_or_cannot_teach_is_left_out_whole(lab, capsys, why, run):
    async def work(owner, call, answer, made):
        await answer(run)
        assert await call("build_training_data") == (jobs.OK, 0, 0)
        with pytest.raises(ValueError):  # 자료가 될 것이 없으면 만들지 않음
            made()
        await answer(run_of(chunk("C2")))
        assert await call("build_training_data") == (jobs.OK, 1, 0)
        manifest, rows, _ = made()
        assert manifest["left_out"] == {why: 1} and len(rows) == 1
    lab(work)


def test_a_document_that_became_grade_a_after_the_answer_is_left_out(lab):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1")))
        await answer(run_of(chunk("C2")))
        await owner.execute("UPDATE document SET security_level = 'A', allowed_depts = ARRAY['FIN'] WHERE doc_id = 'C1'")
        assert await call("build_training_data") == (jobs.OK, 1, 0)
        assert made()[0]["left_out"] == {"grade": 1}
    lab(work)


def test_answers_found_with_the_same_values_count_whatever_the_number_of_the_setting(lab):
    """설정의 판은 화면의 칸만 바꿔도 올라감: 감사에 남은 값으로 견줌."""
    async def work(owner, call, answer, made):
        base = DEFAULTS["search_tuning"].model_dump(mode="json")
        values = {1: base | {"min_ms": 300}, 2: base | {"fusion": base["fusion"] | {"rrf_k": 30}}, 3: base | {"min_ms": 400}}
        for version, value in values.items():
            await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) SELECT 'policy_update', user_id, $1::jsonb FROM user_account LIMIT 1",
                                json.dumps({"key": "search_tuning", "after_version": version, "after": value}))
            await answer(run_of(chunk("C1"), policy={"search_tuning": version}))
        await owner.execute("INSERT INTO system_setting (setting_key, setting_value, version) VALUES ('search_tuning', $1::jsonb, 3)", json.dumps(values[3]))
        assert await call("build_training_data") == (jobs.OK, 2, 0) and made()[0]["left_out"] == {"other_settings": 1}
    lab(work)


def test_a_value_in_use_counts_after_its_audit_has_left_the_database(lab):
    async def work(owner, call, answer, made):
        base = DEFAULTS["search_tuning"].model_dump(mode="json")
        await owner.execute("INSERT INTO system_setting (setting_key, setting_value, version) VALUES ('search_tuning', $1::jsonb, 5)", json.dumps(base | {"fusion": base["fusion"] | {"rrf_k": 30}}))
        await answer(run_of(chunk("C1"), policy={"search_tuning": 5}))
        await answer(run_of(chunk("C1"), policy={"search_tuning": 4}))  # 그때의 값을 모름
        assert await call("build_training_data") == (jobs.OK, 1, 0) and made()[0]["left_out"] == {"other_settings": 1}
    lab(work)


@pytest.mark.parametrize("useful, seen", [
    (["C1::v1.0::c001"], [True, None, None]), ([], [False, False, False]), (None, [None, None, None]),
    (["C2::v1.0::c001"], [None, None, None]),  # 앞의 찾기에만 있던 조각
    (["", "C1::v1.0::c001"], [True, None, None])])  # 한 검수자는 고르고, 그것을 못 여는 검수자는 없다고 함
def test_only_what_the_reviewer_said_is_taught(lab, useful, seen):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1"), chunk("D1", 2), chunk("C1", 3)), useful=useful)
        assert await call("build_training_data") == (jobs.OK, 1, 0)
        manifest, rows, _ = made()
        assert [r["useful"] for r in rows] == seen
        assert (manifest["with_useful_chunks"], manifest["rows_not_judged"], manifest["useful_null"]) == (int(seen != [None] * 3), seen.count(None), "not_judged")
    lab(work)


def test_what_is_measured_with_is_not_taught(lab):
    """Golden 후보인 신고의 답변과, 그 질문과 한 묶음인 다른 답변."""
    async def work(owner, call, answer, made):
        trace = await answer(run_of(chunk("C1")), "외주 대금 정산 기한", golden=True)
        await owner.execute("INSERT INTO answer_feedback (query_text, answer_snapshot, feedback_type, trace_id, evidence_label, labeled_at) VALUES ('같은 답변의 다른 신고', '답', 'like', $1, 'partial', now() + interval '1 hour')", trace)
        await answer(run_of(chunk("C1")), "외주 대금 정산 기한")
        await answer(run_of(chunk("C1")), "외주 대금 정산 기한?")  # 글은 다르고 낱말은 같음
        await answer(run_of(chunk("C2")), "휴가")
        assert await call("build_training_data") == (jobs.OK, 1, 0) and made()[0]["left_out"] == {"golden": 3}
    lab(work)


JOIN = """
WITH taught AS (SELECT t.question, to_jsonb(t) - 'question' AS rest FROM fn_training_answers() t),
named AS (SELECT question, (SELECT array_agg(DISTINCT m[1]) FROM regexp_matches(rest::text, '([A-Z0-9-]+)::v', 'g') m) AS docs FROM taught)
SELECT question, a.actor_user_id FROM named JOIN auth_audit_log a ON a.action = 'qa_answer'
    AND named.docs @> (SELECT array_agg(d ->> 'doc_id') FROM jsonb_array_elements(a.detail_json -> 'docs') d)
"""


BY_ORDER = """
WITH taught AS (SELECT question, row_number() OVER () AS n FROM fn_training_answers()),
seen AS (SELECT actor_user_id, row_number() OVER (ORDER BY {order}) AS n FROM auth_audit_log WHERE action = 'qa_answer')
SELECT question, actor_user_id::text AS who FROM taught JOIN seen USING (n)
"""


def test_the_job_account_cannot_join_a_question_to_a_person(lab):
    """이 계정은 감사를 읽음: 답변마다의 문서 묶음이 있으면 누가 물었는지 나옴."""
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1"), chunk("D1"), evidence=["C1::v1.0::c001"]), useful=["C1::v1.0::c001"])
        await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) SELECT 'qa_answer', user_id, $1::jsonb FROM user_account LIMIT 1", json.dumps({
            "trace_id": f"qa-{uuid4().hex}", "answered_at": "2026-12-27T10:00:00.000+09:00", "result": "answered", "llm": "local",
            "docs": [{"doc_id": "C1", "version_id": str(uuid4()), "security_level": "C", "shown": True, "sent": True}]}))
        await owner.execute("SET ROLE rag_pipeline")
        assert await owner.fetch(JOIN) == []
        given = await owner.fetchval("SELECT to_jsonb(t)::text FROM fn_training_answers() t")
        await owner.execute("RESET ROLE")
        assert not [w for w in ("::", "C1", "D1", "qa-", "chunk_id") if w in given]
        # 표시한 답변이 감사의 답변 전부일 때: 감사로 만들 수 있는 차례와 줄 번호로 이음
        await owner.execute("DELETE FROM auth_audit_log WHERE action = 'qa_answer'; TRUNCATE answer_run, answer_feedback")
        people = [str(r["user_id"]) for r in await owner.fetch("SELECT user_id FROM user_account ORDER BY user_id LIMIT 4")]
        truth = {f"질문 {n} 은 무엇인가요": people[n % len(people)] for n in range(20)}
        for question, who in truth.items():
            trace = await answer(run_of(chunk("C1"), chunk("D1")), question)
            await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('qa_answer', $1, $2::jsonb)", who, json.dumps({
                "trace_id": trace, "answered_at": "2026-12-27T10:00:00.000+09:00", "result": "answered", "llm": "local",
                "docs": [{"doc_id": "C1", "version_id": str(uuid4()), "security_level": "C", "shown": True, "sent": True}]}))
        await owner.execute("SET ROLE rag_pipeline")
        for order in ("md5(detail_json ->> 'trace_id')", "detail_json ->> 'trace_id'", "created_at, log_id"):
            found = {r["question"]: r["who"] for r in await owner.fetch(BY_ORDER.format(order=order))}
            assert len(found) == 20 and found != truth, order
        assert await owner.fetch("SELECT question FROM fn_training_answers()") == await owner.fetch("SELECT question FROM fn_training_answers()")
        await owner.execute("RESET ROLE")
    lab(work)


def test_nothing_is_made_unless_the_company_turned_it_on(lab):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1")))
        assert await call("build_training_data") == (jobs.MISCONFIGURED, 0, 0)
    lab(work, enabled=False)


def test_a_missing_or_wrong_place_is_a_setting_to_fix(lab, monkeypatch, tmp_path):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1")))
        (tmp_path / "store" / ".rag-store").write_text("original\n")  # 다른 공간의 폴더
        assert await call("build_training_data") == (jobs.MISCONFIGURED, 0, 0)
        monkeypatch.delenv("TRAINING_STORE")
        assert await call("build_training_data") == (jobs.MISCONFIGURED, 0, 0)
        assert not list(tmp_path.glob("store/training/*"))
    lab(work)


def test_the_job_account_reads_neither_table(lab):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1")))
        await owner.execute("SET ROLE rag_pipeline")
        for table in ("answer_run", "answer_feedback"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await owner.fetch(f"SELECT 1 FROM {table}")
        assert [dict(r).keys() for r in await owner.fetch("SELECT * FROM fn_training_answers()")] == [{"question", "evidence_label", "golden", "strategy", "is_fallback", "levels", "candidates", "versions"}]
        await owner.execute("RESET ROLE")
    lab(work)


def test_labeled_answers_outlive_the_purge_only_while_it_is_on(lab):
    async def work(owner, call, answer, made):
        await answer(run_of(chunk("C1")))
        await owner.execute("INSERT INTO answer_run SELECT 'qa-' || md5('x'), now(), run FROM answer_run")
        await owner.execute("UPDATE answer_run SET answered_at = now() - interval '91 days'")
        assert await call("purge_answer_runs") == (jobs.OK, 1, 0)
        assert await call("build_training_data") == (jobs.OK, 1, 0)
        await owner.execute("UPDATE system_setting SET setting_value = '{\"enabled\": false}' WHERE setting_key = 'training_data'")
        assert await call("purge_answer_runs") == (jobs.OK, 1, 0)
    lab(work)


def test_what_was_made_once_is_never_written_over(monkeypatch, tmp_path):
    """실제 S3 저장소."""
    with rustfs() as (s3, bucket):
        for name, value in {"DATABASE_URL": "x", "RAW_BUCKET": "raw", "S3_ENDPOINT_URL": s3.meta.endpoint_url, "TRAINING_STORE": f"s3://{bucket}", "AWS_DEFAULT_REGION": "us-east-1"}.items():
            monkeypatch.setenv(name, value)
        store, rows = factory.build_training_store(Config.from_env()), tmp_path / "rows.parquet"
        rows.write_bytes(b"first")
        assert store.put("training/ranking/a", rows, b"{}") == f"s3://{bucket}/training/ranking/a"
        rows.write_bytes(b"second")
        with pytest.raises(StorageContentError):
            store.put("training/ranking/a", rows, b"{}")
        assert s3.get_object(Bucket=bucket, Key="training/ranking/a/rows.parquet")["Body"].read() == b"first"
        assert [v["Key"].rpartition("/")[2] for v in s3.list_object_versions(Bucket=bucket)["Versions"]] == ["manifest.json", "rows.parquet"]
        store.close()

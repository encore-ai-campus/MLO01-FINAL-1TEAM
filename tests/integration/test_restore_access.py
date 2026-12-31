"""되돌리기 · 되살리기가 열람 값을 문서의 지금 값과 그 판 머리말 가운데 더 좁은 쪽으로 맞춤(6.1 · 6.2, 증분 20261226_03)."""
import asyncio
import itertools
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import UUID

import asyncpg
import pytest
from fakes import real_tokenizer_path, settings_snapshot
from integration_common import MIGRATIONS, apply_increment
from requester import headers, install
from test_api_documents_admin import DOCS, _as, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_documents_restore import _apply_pr6_increments, _full_header
from test_api_rate_limits import http, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, PURGE, archived_fixture, buckets, one, shift_to_middle
from test_pipeline_worker import CountingEmbedder

from rag_pipeline.worker import Worker
from rag_shared.current_version import KST
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy import narrower_access
from rag_shared.policy_settings import DEFAULTS, parse_setting

ROLLBACK = MIGRATIONS.parents[1] / "proposals" / "v2.4" / "narrow-document-access.rollback.sql"
NARROW = "SELECT public.fn_narrow_document_access($1, $2, $3)"
ACCESS = "SELECT security_level, allowed_depts, is_discoverable FROM document WHERE doc_id = $1"
SECRET = "고래자리비밀합병단가"
SCOPES = [(level, depts) for level in "AB" for depts in (["HR"], ["LGL"], ["HR", "LGL"])] + [("C", ["ALL_EMP"]), ("D", ["PUBLIC"])]


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


def _worker(pool, tokenizer):
    return Worker(pool, None, CountingEmbedder(), tokenizer, archive_store=None)


async def _seed(conn, doc_id, now, then, *, head=None, shown=False, current=True, extra=None):
    """문서 하나: 옛 판(v1.0, 머리말 열람 값 `then`)과 지금 판(v1.1), 문서의 지금 열람 값 `now`."""
    made = datetime.now(KST)
    text = head if head is not None else _full_header(doc_id, title=doc_id, dept="HR", level=then[0], allowed=then[1], **(extra or {}))
    await _insert_doc(conn, doc_id, doc_id, dept="HR", level=now[0], allowed=now[1], discoverable=shown)
    old = await _insert_ver(conn, doc_id, "v1.0", "archived", head=text, body=f"## 제1조\n{SECRET} 옛 판\n", end=date(2026, 5, 31),
                            created_at=made - timedelta(days=20), chunk_table="chunk_history")
    cur = await _insert_ver(conn, doc_id, "v1.1", "active" if current else "archived", head=_full_header(doc_id, title=doc_id, dept="HR"),
                            body="## 제1조\n일반 안내\n", start=date(2026, 6, 1), created_at=made - timedelta(days=10), current=current,
                            chunk_table="chunk" if current else "chunk_history")
    return old, cur


def _restore(client, kind, doc_id, old, cur, who="company_admin"):
    body = {"current_version_id": str(cur)} if kind == "rollback" else {"version_id": str(old), "effective_to": None}
    return client.post(f"{DOCS}/{doc_id}/{kind}", json=body, headers=_as(who))


async def _audits(owner, action, doc_id):
    return [json.loads(r["d"]) for r in await owner.fetch(
        "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = $1 AND detail_json->>'doc_id' = $2", action, doc_id)]


def _old_worker_goes_on(payload: dict, doc) -> bool:
    """이 규칙이 없던 워커(64dd4096 의 `RestoreRequest.allows`)가 열람 값을 견주는 식 그대로. 모르는 칸은 보지 않음."""
    return ((doc["security_level"], sorted(doc["allowed_depts"]), doc["is_discoverable"])
            == (payload["security_level"], sorted(payload["allowed_depts"]), payload["is_discoverable"]))


def test_database_function_accepts_exactly_what_the_python_rule_calls_narrower():
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=1) as pipe:
            await _insert_doc(db.owner, "NAR-1", "좁히기", dept="HR")

            async def narrow(now, new, shown):
                await db.owner.execute("UPDATE document SET security_level = $2, allowed_depts = $3, is_discoverable = $4 WHERE doc_id = $1", "NAR-1", *now, shown)
                try:
                    await pipe.execute(NARROW, "NAR-1", *new)
                except asyncpg.CheckViolationError:
                    assert tuple(await db.owner.fetchrow(ACCESS, "NAR-1")) == (*now, shown)
                    return None
                return dict(await db.owner.fetchrow(ACCESS, "NAR-1"))

            odd = [("A", ["ALL_EMP"]), ("A", ["PUBLIC"]), ("B", ["ALL_EMP"]), ("C", ["HR"]), ("D", ["ALL_EMP"]), ("Z", ["HR"]), ("a", ["HR"]), ("", ["HR"]),
                   (None, ["HR"]), ("A", None), ("A", []), ("A", [None]), ("A", ["HR", None]),
                   ("A", [""]), ("B", ["  "]), ("B", ["HR", ""]), ("A", ["HR", "\u3000"]), ("B", [" HR "])]
            taken = 0
            for now, new, shown in itertools.product(SCOPES, SCOPES + odd, (False, True)):
                if shown and now[0] == "A":  # DB CHECK 가 막는 문서
                    continue
                wanted = narrower_access({"security_level": now[0], "allowed_depts": now[1], "is_discoverable": shown},
                                         {"security_level": new[0], "allowed_depts": new[1]})
                narrower = wanted is not None and (wanted["security_level"], sorted(wanted["allowed_depts"])) == (new[0], sorted(new[1]))
                got = await narrow(now, new, shown)
                if narrower and now != new:
                    assert got == wanted, (now, new)
                assert (got is not None) is narrower, (now, new)
                taken += narrower
            assert taken > 40
            for space in (c for c in map(chr, range(0x110000)) if c.isspace()):  # 파이썬이 빈 이름으로 보는 글자는 DB 도
                assert await narrow(("C", ["ALL_EMP"]), ("B", ["HR", f"{space} {space}"]), False) is None, hex(ord(space))
            with pytest.raises(asyncpg.CheckViolationError):
                await pipe.execute(NARROW, "NO-SUCH", "A", ["HR"])
            # 이 계정은 여전히 열을 직접 못 쓰고, 다른 계정은 함수를 못 부름
            for column, value in (("security_level", "'A'"), ("allowed_depts", "'{HR}'"), ("is_discoverable", "false")):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await pipe.execute(f"UPDATE document SET {column} = {value} WHERE doc_id = 'NAR-1'")
            for role in ("rag_app", "rag_batch"):
                async with role_pool(db, role, max_size=1) as other:
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await other.execute(NARROW, "NAR-1", "A", ["HR"])
    asyncio.run(run())


FINGERPRINT = """SELECT md5(string_agg(line, E'\\n' ORDER BY line COLLATE "C")) FROM (
    SELECT p.oid::regprocedure || coalesce(p.proacl::text, '-') || p.proowner || md5(p.prosrc) AS line FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
    UNION ALL SELECT c.oid::regclass || c.relkind::text || c.relowner || coalesce(c.relacl::text, '-') FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
    UNION ALL SELECT a.attrelid::regclass || a.attname || a.atttypid || coalesce(a.attacl::text, '-') FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        WHERE c.relnamespace = 'public'::regnamespace AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL SELECT conrelid::regclass || conname || pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'public'::regnamespace
    UNION ALL SELECT tgrelid::regclass || pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal) AS lines"""


def test_undoing_the_increment_leaves_the_database_as_it_was():
    async def run():
        async with isolated_db() as db:
            async def role_sql(path: Path):
                async with db.owner.transaction():
                    await db.owner.execute("SET LOCAL ROLE rag_db_migrator")
                    await db.owner.execute(path.read_text(encoding="utf-8"))
            forward = MIGRATIONS / "20261226_03_narrow_document_access.sql"
            await role_sql(ROLLBACK)
            before = await db.owner.fetchval(FINGERPRINT)
            await role_sql(forward)
            added = await db.owner.fetchval(FINGERPRINT)
            await role_sql(forward)
            assert added != before and await db.owner.fetchval(FINGERPRINT) == added
            await role_sql(ROLLBACK)
            await role_sql(ROLLBACK)
            assert await db.owner.fetchval(FINGERPRINT) == before
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["rollback", "reactivate"])
def test_every_pair_of_values_ends_no_wider_than_either(tokenizer, kind):
    """APP(rag_app)이 받고 워커(rag_pipeline)가 처리. 겹치는 부서가 없으면 409 이고 작업 · 감사가 없음."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            worker, seen = _worker(pipe, tokenizer), {"좁아짐": 0, "그대로": 0, "409": 0}
            async with http(_make_app(app_pool)) as client:
                for n, (now, then) in enumerate(itertools.product(SCOPES, SCOPES)):
                    if "LGL" in (now[1] + then[1]) and "HR" not in now[1] and now[0] == "A" or then == ("A", ["LGL"]):
                        continue  # 요청자(HR)가 소속 밖인 A급: 아래 시험이 봄
                    doc_id, shown = f"PAIR-{n:03}", now[0] == "B"
                    old, cur = await _seed(owner, doc_id, now, then, shown=shown, current=kind == "rollback")
                    before = {"security_level": now[0], "allowed_depts": now[1], "is_discoverable": shown}
                    after = narrower_access(before, {"security_level": then[0], "allowed_depts": then[1]})
                    r = await _restore(client, kind, doc_id, old, cur, "company_admin")
                    if after is None:
                        assert (r.status_code, r.json()["error"]["detail"]) == (409, {"reason": "RESTORE_ACL_CONFLICT"}), (now, then)
                        assert await _audits(owner, f"doc_{kind}", doc_id) == [] and dict(await owner.fetchrow(ACCESS, doc_id)) == before
                        assert not await owner.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_id = $1", doc_id)
                        seen["409"] += 1
                        continue
                    assert r.status_code == 202, (now, then, r.text)
                    change = None if after == before else {"before": before, "after": after}
                    assert r.json()["access_change"] == change
                    again = await _restore(client, kind, doc_id, old, cur, "company_admin")  # 같은 요청은 같은 작업
                    assert (again.status_code, again.json()["job_id"], again.json()["access_change"]) == (202, r.json()["job_id"], change)
                    assert dict(await owner.fetchrow(ACCESS, doc_id)) == before  # 처리 전에는 그대로
                    payload = json.loads(await owner.fetchval("SELECT restore_payload::text FROM pipeline_job WHERE doc_id = $1", doc_id))
                    assert {k: payload[k] for k in after} == after and payload["before"] == before
                    assert _old_worker_goes_on(payload, before) is (change is None)  # 옛 워커는 좁아지는 작업을 건너뜀
                    await one(worker, pipe)
                    done = (await client.get(r.json()["status_url"], headers=_as("admin"))).json()
                    assert (done["state"], done["result_code"], done["access_change"]) == ("done", None, change), (now, then)
                    assert dict(await owner.fetchrow(ACCESS, doc_id)) == after
                    assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id) == old
                    line, = await _audits(owner, f"doc_{kind}", doc_id)  # 기록은 한 줄, 앞뒤 열람 값이 함께
                    assert {k: line["before"][k] for k in after} == before and line["after"] == after and line["deferred"] is True
                    assert await _audits(owner, "doc_acl_update", doc_id) == []
                    seen["그대로" if change is None else "좁아짐"] += 1
            assert seen["좁아짐"] >= 15 and seen["그대로"] >= 10 and seen["409"] >= 2, seen
    asyncio.run(run())


def test_refusals_before_a_job_is_made(tokenizer):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            wide, hr = ("B", ["HR", "LGL"]), ("A", ["HR"])
            async with http(_make_app(app_pool)) as client:
                for kind in ("rollback", "reactivate"):
                    live = kind == "rollback"
                    tag = kind[:3].upper()
                    # 그 판이 A급이고 요청자(COMMON ADMIN)가 소속 밖: 지금 문서가 A급일 때와 같은 404 + acl_denied
                    old, cur = await _seed(owner, f"{tag}-OUT", wide, hr, current=live)
                    r = await _restore(client, kind, f"{tag}-OUT", old, cur, "admin")
                    assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND") and "A급" not in r.text
                    await asyncio.sleep(0.2)
                    denied, = await _audits(owner, "acl_denied", f"{tag}-OUT")
                    assert (denied["via"], denied["reason"]) == (kind, "dept_forbidden")
                    # 머리말에 등급 · 부서가 없거나, 머리말이 없거나, 다른 문서의 머리말
                    good = _full_header("X", title="제목", dept="HR", level="B", allowed=["HR"])
                    for n, head in enumerate((good.replace("security_level: B", "security_level: null"), good.replace("allowed_depts: [HR]", "allowed_depts: null"),
                                              good.replace("doc_id: X", "doc_id: OTHER-1"), "")):
                        doc_id = f"{tag}-HEAD-{n}"
                        old, cur = await _seed(owner, doc_id, wide, hr, head=head.replace("doc_id: X", f"doc_id: {doc_id}"), current=live)
                        r = await _restore(client, kind, doc_id, old, cur, "company_admin")
                        assert (r.status_code, r.json()["error"]["detail"]) == (409, {"reason": "RESTORE_ACL_UNREADABLE"}), n
                    # 증분 전 DB: 좁아져야 하는 요청만 접수에서 막고, 그대로인 요청은 받음
                    async with owner.transaction():
                        await owner.execute(ROLLBACK.read_text(encoding="utf-8"))
                    old, cur = await _seed(owner, f"{tag}-OLDDB", wide, hr, current=live)
                    r = await _restore(client, kind, f"{tag}-OLDDB", old, cur)
                    assert (r.status_code, r.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
                    old, cur = await _seed(owner, f"{tag}-SAME", wide, wide, current=live)
                    assert (await _restore(client, kind, f"{tag}-SAME", old, cur)).status_code == 202
                    assert await apply_increment(owner, "20261226_03_narrow_document_access")
            assert await owner.fetchval("SELECT array_agg(doc_id ORDER BY doc_id) FROM pipeline_job") == ["REA-SAME", "ROL-SAME"]
            assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action IN ('doc_rollback', 'doc_reactivate')") == 2
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["rollback", "reactivate"])
def test_a_job_stops_when_the_access_or_the_answer_changed_in_between(tokenizer, kind):
    """요청과 처리 사이에 열람 값이 바뀜 · 알린 값과 다시 정한 값이 다름 · 좁힌다고 알리지 않은 옛 APP 의 작업 · 함수가 없어짐: 문서는 그대로."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            worker = _worker(pipe, tokenizer)
            set_job = "UPDATE pipeline_job SET restore_payload = restore_payload::jsonb "
            cases = {
                "ACL": ("UPDATE document SET allowed_depts = '{HR,FIN}' WHERE doc_id = $1", "skipped", "SKIP:STATE_CHANGED"),
                "WIDER": (set_job + """|| '{"security_level": "B", "allowed_depts": ["HR", "LGL"], "is_discoverable": true}' WHERE doc_id = $1""",
                          "skipped", "SKIP:STATE_CHANGED"),
                "OLDAPP": ("UPDATE pipeline_job SET restore_payload = (restore_payload::jsonb - 'before') || (restore_payload::jsonb -> 'before') WHERE doc_id = $1", "skipped", "SKIP:STATE_CHANGED"),
                "HEADER": ("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'security_level: A', 'security_level: null') WHERE doc_id = $1",
                           "skipped", "SKIP:STATE_CHANGED"),
                "NOFUNC": (None, "failed", "OPS:UNEXPECTED"),
            }
            async with http(_make_app(app_pool)) as client:
                for name, (between, state, code) in cases.items():
                    old, cur = await _seed(owner, name, ("B", ["HR", "LGL"]), ("A", ["HR"]), shown=True, current=kind == "rollback")
                    r = await _restore(client, kind, name, old, cur)
                    assert r.status_code == 202, r.text
                    if between:
                        await owner.execute(between, name)
                    else:
                        await owner.execute(ROLLBACK.read_text(encoding="utf-8"))
                    look = "SELECT security_level, allowed_depts, is_discoverable, current_version_id FROM document WHERE doc_id = $1"
                    chunks = "SELECT (SELECT array_agg(version_id) FROM chunk WHERE doc_id = $1), (SELECT array_agg(version_id ORDER BY chunk_id) FROM chunk_history WHERE doc_id = $1)"
                    held = (await owner.fetchrow(look, name), await owner.fetchrow(chunks, name))
                    await one(worker, pipe)
                    done = (await client.get(r.json()["status_url"], headers=_as("admin"))).json()
                    assert (done["state"], done["result_code"]) == (state, code), name
                    assert (await owner.fetchrow(look, name), await owner.fetchrow(chunks, name)) == held, name
    asyncio.run(run())


def test_terms_tags_and_edges_follow_the_narrowed_access_and_7_2_keeps_its_rule(tokenizer):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            worker = _worker(pipe, tokenizer)
            await _insert_doc(owner, "TERM-TGT", "다음 절차", dept="HR")
            async with http(_make_app(app_pool)) as client:
                for kind, then in itertools.product(("rollback", "reactivate"), (("A", ["HR"]), ("B", ["HR"]))):
                    doc_id = f"TERM-{kind[:3].upper()}-{then[0]}"
                    old, cur = await _seed(owner, doc_id, ("B", ["HR", "LGL"]), then, shown=True, extra={"step_next": ["TERM-TGT"]})
                    await owner.execute(
                        "INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, source_doc_id, security_level, allowed_depts,"
                        " status, is_active) VALUES ($1, $2, 'd', 'it_service', $3, 'B', '{HR,LGL}', 'approved', TRUE)", f"T-{doc_id}", f"{SECRET} 옛", doc_id)
                    if kind == "reactivate":
                        assert (await client.post(f"{DOCS}/{doc_id}/unpublish", json={"reason": "내림"}, headers=_as("admin"))).status_code == 200
                    r = await _restore(client, kind, doc_id, old, cur)
                    assert r.status_code == 202, r.text
                    await one(worker, pipe)
                    term = tuple(await owner.fetchrow("SELECT is_active, security_level, allowed_depts FROM ontology_concept WHERE concept_id = $1", f"T-{doc_id}"))
                    tags = await owner.fetchval("SELECT concept_ids FROM chunk WHERE doc_id = $1 AND version_id = $2", doc_id, old)
                    edges = [tuple(e) for e in await owner.fetch(
                        "SELECT object_key, security_level, allowed_depts FROM knowledge_assertion WHERE source_doc_id = $1 AND is_active", doc_id)]
                    if then[0] == "A":
                        assert term[0] is False and tags == [] and edges == []
                        assert tuple(await owner.fetchrow(ACCESS, doc_id)) == ("A", ["HR"], False)
                    else:
                        assert term == (True, "B", ["HR"]) and edges == [("TERM-TGT", "B", ["HR"])]
                        assert tuple(await owner.fetchrow(ACCESS, doc_id)) == ("B", ["HR"], True)
                    # 7.2 는 되돌리기 · 되살리기 기록을 받지 않음: 다시 넓히려면 7.1
                    log_id = await owner.fetchval("SELECT log_id FROM auth_audit_log WHERE action = $1 AND detail_json->>'doc_id' = $2", f"doc_{kind}", doc_id)
                    back = await client.post(f"{DOCS}/{doc_id}/acl/rollback", json={"log_id": str(log_id), "reason": "되돌림"}, headers=_as("admin"))
                    assert (back.status_code, back.json()["error"]["field"]) == (422, "log_id")
                # 앞선 7.1 기록으로는 그 기록에 있는 열만 옛 값이 되고 나머지는 좁아진 값이 남음(명세에 적은 동작)
                old, cur = await _seed(owner, "TERM-ACL", ("B", ["HR", "LGL"]), ("A", ["HR"]))
                patched = await client.patch(f"{DOCS}/TERM-ACL/acl", json={"security_level": "B", "allowed_depts": ["HR"], "reason": "좁힘"}, headers=_as("admin"))
                assert patched.status_code == 200, patched.text
                assert (await _restore(client, "rollback", "TERM-ACL", old, cur)).status_code == 202
                await one(worker, pipe)
                back = await client.post(f"{DOCS}/TERM-ACL/acl/rollback", json={"log_id": patched.json()["audit_log_id"], "reason": "되돌림"}, headers=_as("admin"))
                assert back.status_code == 200 and tuple(await owner.fetchrow(ACCESS, "TERM-ACL")) == ("A", ["HR", "LGL"], False)
    asyncio.run(run())


def test_a_version_rebuilt_from_its_archive_narrows_the_document_too(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe, role_pool(db, "rag_app") as app_pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await apply_increment(owner, "20261208_02_document_archive_pin")
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            task, rows, _ = await archived_fixture(owner, pipe, s3, raw, bucket, tokenizer)
            assert await batch.fetchval(PURGE, DOC)
            await shift_to_middle(owner, rows)
            low, mid = rows["v1.0"]["version_id"], rows["v1.1"]["version_id"]
            await owner.execute("UPDATE document_version SET raw_markdown = replace(replace(raw_markdown, 'security_level: B', 'security_level: A'),"
                                " 'allowed_depts: [FIN]', 'allowed_depts: [HR]') WHERE version_id = $1", low)
            await owner.execute("UPDATE document SET allowed_depts = '{FIN,HR}' WHERE doc_id = $1", DOC)
            async with http(_make_app(app_pool)) as client:
                r = await _restore(client, "rollback", DOC, low, mid)
                assert r.status_code == 202, r.text
                await one(task, pipe)
                assert (await client.get(r.json()["status_url"], headers=_as("admin"))).json()["state"] == "done"
            assert tuple(await owner.fetchrow(ACCESS, DOC)) == ("A", ["HR"], False)
            assert await owner.fetchval("SELECT bool_and(concept_ids = '{}') FROM chunk WHERE version_id = $1", low)
            assert not await owner.fetchval("SELECT count(*) FROM knowledge_assertion WHERE source_doc_id = $1 AND is_active", DOC)
    with rustfs() as fixture:
        asyncio.run(go(*fixture))


@pytest.mark.parametrize("kind", ["rollback", "reactivate"])
def test_lowered_document_is_closed_again_everywhere_after_going_back_to_its_grade_a_version(api, monkeypatch, test_dsn, tokenizer, kind):
    """A급 [HR] 문서를 B급 [HR, LGL] 로 내린 뒤 A급 옛 판으로 되돌림: 법무팀 직원과 소속 밖 ADMIN 에게 원문 · 검색 · 답변 어디에도 없음."""
    install(monkeypatch)
    doc_id = "NAR-SEE"

    async def run(client, conn):
        for name in ("20261209_01_review_task_update_grant", "20261209_02_pipeline_job_result_select_grant"):
            await apply_increment(conn, name)
        old, cur = await _seed(conn, doc_id, ("B", ["HR", "LGL"]), ("A", ["HR"]))

        async def sees(who):
            view = await client.get(f"/api/v1/documents/{doc_id}", headers=headers(who))
            past = await client.get(f"/api/v1/documents/{doc_id}", params={"doc_version": "v1.0"}, headers=headers(who))
            found = await client.post("/api/v1/search/documents", json={"query": SECRET, "limit": 30}, headers=headers(who))
            answer = await client.post("/api/v1/qa/answers", json={"question": f"{SECRET} 알려줘"}, headers=headers(who))
            assert (found.status_code, answer.status_code) == (200, 200)
            return view.status_code, past.status_code, doc_id in found.text, doc_id in answer.text
        try:
            assert (await sees("lgl"))[:2] == (200, 404) and (await sees("admin"))[:2] == (404, 404)  # COMMON ADMIN 은 HR·LGL B급도 못 봄(12-31 사용자)
            if kind == "rollback":
                body = {"current_version_id": str(cur)}
            else:
                assert (await client.post(f"{DOCS}/{doc_id}/unpublish", json={"reason": "내림"}, headers=headers("admin"))).status_code == 200
                body = {"version_id": str(old), "effective_to": None}
            assert (await client.post(f"{DOCS}/{doc_id}/{kind}", json=body, headers=headers("admin"))).status_code == 404  # 소속 밖 A급 판
            await conn.execute("UPDATE user_account SET dept_code = 'HR' WHERE login_id = 'admin'")
            assert (await client.post(f"{DOCS}/{doc_id}/{kind}", json=body, headers=headers("admin"))).status_code == 404  # 기본 ADMIN 은 자기 부서 A급 판도 404
            await conn.execute("UPDATE user_account SET role = 'company_admin' WHERE login_id = 'admin'")
            r = await client.post(f"{DOCS}/{doc_id}/{kind}", json=body, headers=headers("admin"))
            await conn.execute("UPDATE user_account SET dept_code = 'COMMON', role = 'admin' WHERE login_id = 'admin'")
            assert r.status_code == 202 and r.json()["access_change"]["after"] == {"security_level": "A", "allowed_depts": ["HR"], "is_discoverable": False}
            # 함께 쓰는 DB 라 다른 시험이 남긴 대기 작업보다 먼저 집히게
            await conn.execute("UPDATE pipeline_job SET created_at = '2000-01-01+09' WHERE job_id = $1", UUID(r.json()["job_id"]))
            async with asyncpg.create_pool(test_dsn, min_size=1, max_size=2) as pool, pool.acquire() as c:
                assert await _worker(pool, tokenizer).run_once(c)
            assert await conn.fetchval("SELECT outcome FROM pipeline_job_result WHERE job_id = $1", UUID(r.json()["job_id"])) == "done"
            assert await sees("lgl") == await sees("admin") == (404, 404, False, False)
            assert (await sees("hr"))[:3] == (200, 200, True)
        finally:
            await conn.execute("UPDATE user_account SET dept_code = 'COMMON', role = 'admin' WHERE login_id = 'admin'")
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)
            for table in ("chunk", "chunk_history", "document_version", "document"):
                await conn.execute(f"DELETE FROM {table} WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM pipeline_job_result WHERE doc_lineage_key = $1", doc_id)
    api(run)


def test_the_old_access_values_are_shown_only_to_who_may_change_them(tokenizer):
    """22차 78줄 "이전 ACL 값 … `ADMIN` 에게만". 회사가 부서 관리자에게 되돌리기를 열어도 이전 열람 값은 `null`, 되돌리기는 그대로 됨."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            app = _make_app(app_pool)
            default = DEFAULTS["document_permissions"].model_dump(mode="json")
            manager = {"who": {"roles": ["DEPT_MANAGER"]}, "actions": ["browse", "rollback"], "scope": "own_dept"}
            app.state.settings_snapshot = settings_snapshot(departments={}, document_permissions=parse_setting(
                "document_permissions", default | {"rules": [*default["rules"], manager]}))
            old, cur = await _seed(owner, "SEE-1", ("C", ["ALL_EMP"]), ("B", ["HR"]), shown=False, current=True)
            change = {"before": {"security_level": "C", "allowed_depts": ["ALL_EMP"], "is_discoverable": False},
                      "after": {"security_level": "B", "allowed_depts": ["HR"], "is_discoverable": False}}
            async with http(app) as client:
                asked = await _restore(client, "rollback", "SEE-1", old, cur, who="hr")
                assert asked.status_code == 202 and asked.json()["access_change"] is None, asked.text
                await one(_worker(pipe, tokenizer), pipe)
                for who, shown in (("hr", None), ("admin", change)):
                    done = (await client.get(asked.json()["status_url"], headers=_as(who))).json()
                    assert (done["state"], done["access_change"]) == ("done", shown), who
            assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'SEE-1'") == old
    asyncio.run(run())

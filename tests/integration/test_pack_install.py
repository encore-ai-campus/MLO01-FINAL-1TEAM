"""External pack install against the disposable v2.3 fixture and its login role."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import asyncpg
import pytest

from fakes import tiny_tokenizer_path
from fakes_pack import concept, law, write_pack
from rag_api.settings import ontology
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_law import PRIVILEGES as LAW_PRIVILEGES
from rag_pipeline.pack_ontology import CONCEPT
from rag_pipeline.pack_ontology import PRIVILEGES as ONTOLOGY_PRIVILEGES
from rag_pipeline.pack_checkpoint import CONTROL_PRIVILEGES, checkpoint_name
from rag_pipeline.pack_database import InstallError, insert_rows
from rag_pipeline.pack_store import apply_pack
from rag_shared import tokenize
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import render_header

ROLE = "rag_pipeline"
CHUNK_COLUMNS = ("tsv", "concept_ids", "applied_dict_version", "content", "embedding")
ONTOLOGY_TEST_PRIVILEGES = ONTOLOGY_PRIVILEGES | {("document", "UPDATE"): ("current_version_id",)}


@pytest.fixture(scope="module")
def test_dsn(test_dsn):
    """이 파일은 세션 DB 의 사본에서 돎: 남기는 행 · rag_pipeline 권한 · 함수 · 트리거가 뒤 시험(검색 등)에 섞이지 않게
    하고, 끝나면 사본째 지움. DB 설정(enable_seqscan 등)은 사본에 따라가지 않아 옮겨 담음."""
    url, shared = os.environ["RAG_TEST_DATABASE_URL"], urlsplit(test_dsn).path[1:]
    name = f"{shared}_pack"

    async def admin(copy):
        conn = await asyncpg.connect(url)
        try:
            if not copy:
                return await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{name}" TEMPLATE "{shared}"')
            for setting in await conn.fetchval("""
                SELECT setconfig FROM pg_db_role_setting
                WHERE setrole = 0 AND setdatabase = (SELECT oid FROM pg_database WHERE datname = $1)
            """, shared) or ():
                key, value = setting.split("=", 1)
                await conn.execute(f"ALTER DATABASE \"{name}\" SET {key} = '{value}'")
        finally:
            await conn.close()

    asyncio.run(admin(True))
    yield urlsplit(test_dsn)._replace(path=f"/{name}").geturl()
    asyncio.run(admin(False))


@pytest.fixture(autouse=True)
def keep_process_dictionary(monkeypatch):
    """IndexDictionary.load · ontology 재적재가 바꾸는 프로세스 전역 사전을 시험 뒤 되돌림(같은 프로세스의 tsv · 용어 통계 시험이 씀)."""
    for module, name in ((tokenize, "_state"), (tokenize, "_loaded_key"), (ontology, "_current")):
        monkeypatch.setattr(module, name, getattr(module, name))


async def pack_login(owner, test_dsn, privileges):
    if not await owner.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1 AND rolcanlogin)", ROLE):
        pytest.skip("disposable cluster must create the rag_pipeline login before applying v2.3")
    for (table, action), columns in (CONTROL_PRIVILEGES | privileges).items():
        await owner.execute(f"GRANT {action} ({', '.join(columns)}) ON {table} TO {ROLE}")
    role_dsn = urlsplit(test_dsn)
    return await asyncpg.connect(role_dsn._replace(netloc=f"{ROLE}@127.0.0.1:{role_dsn.port}").geturl())


async def effective_chunk_updates(conn):
    return dict(await conn.fetch("""
        SELECT col, has_column_privilege('public.chunk',col,'UPDATE') AS allowed
        FROM unnest($1::text[]) cols(col)
    """, list(CHUNK_COLUMNS)))


async def history(conn, pack):
    state = await conn.fetchval("SELECT metadata_json FROM pipeline_checkpoint WHERE pipeline_name=$1", checkpoint_name(pack))
    logged = await conn.fetchval("SELECT count(*) FROM data_sync_log WHERE source_key=$1", pack.manifest.pack_id)
    return json.loads(state) if state else None, logged


class FakeEmbed:
    def __init__(self):
        self.calls = []

    def embed_passages(self, texts):
        self.calls.extend(texts)
        return [[1.0] + [0.0] * 1023 for _ in texts]


def read_law_pack(root, laws, pack_id):
    return load_pack(write_pack(root, "law", pack_id, laws=laws), tokenizer=load_tokenizer(tiny_tokenizer_path()))


def test_law_apply_resume_duplicate_overlap_and_completion_atomicity(with_pool, test_dsn, tmp_path):
    laws = [law("LAW-API-FIX-A"), law("LAW-API-FIX-B")]
    pack = read_law_pack(tmp_path / "law", laws, "fixture-law-atomic")
    fake = FakeEmbed()

    async def run(pool):
        async with pool.acquire() as owner:
            login = await pack_login(owner, test_dsn, LAW_PRIVILEGES)
            try:
                target = await owner.fetchval("SELECT current_database()")
                await owner.execute("""
                    CREATE FUNCTION pack_fixture_fail_law() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        IF NEW.doc_code = 'LAW-API-FIX-B' THEN RAISE EXCEPTION 'synthetic unit failure'; END IF;
                        RETURN NEW;
                    END $$;
                    CREATE TRIGGER pack_fixture_fail_law BEFORE INSERT ON law_reference
                    FOR EACH ROW EXECUTE FUNCTION pack_fixture_fail_law();
                """)
                with pytest.raises(asyncpg.RaiseError):
                    await apply_pack(login, pack, target, embedder_factory=lambda: fake)
                state, count = await history(owner, pack)
                assert state["completed"] == 1 and count == 0
                assert await owner.fetchval("SELECT count(*) FROM law_chunk WHERE doc_code LIKE 'LAW-API-FIX-%'") == 1
                distinct = read_law_pack(tmp_path / "changed", [*laws[:1], law("LAW-API-FIX-B", content="바뀐 합성")],
                                         "fixture-law-atomic")
                with pytest.raises(InstallError, match="different.*hash"):
                    await apply_pack(login, distinct, target)
                assert await history(owner, pack) == (state, count)

                await owner.execute("""
                    DROP TRIGGER pack_fixture_fail_law ON law_reference;
                    CREATE FUNCTION pack_fixture_fail_complete() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        IF NEW.metadata_json->>'pack_id' = 'fixture-law-atomic'
                           AND NEW.metadata_json->>'status' = 'complete' THEN RAISE EXCEPTION 'synthetic final failure'; END IF;
                        RETURN NEW;
                    END $$;
                    CREATE TRIGGER pack_fixture_fail_complete BEFORE UPDATE ON pipeline_checkpoint
                    FOR EACH ROW EXECUTE FUNCTION pack_fixture_fail_complete();
                """)
                with pytest.raises(asyncpg.RaiseError):
                    await apply_pack(login, pack, target, embedder_factory=lambda: fake)
                incomplete, logs = await history(owner, pack)
                assert incomplete["status"] == "installing" and incomplete["completed"] == 2 and logs == 0
                assert await owner.fetchval("SELECT count(*) FROM law_chunk WHERE doc_code LIKE 'LAW-API-FIX-%'") == 2
                await owner.execute("DROP TRIGGER pack_fixture_fail_complete ON pipeline_checkpoint")
                result = await apply_pack(login, pack, target)
                assert (result["changed_count"], result["status"]) == (4, "installed") and len(fake.calls) == 3
                completed, logs = await history(owner, pack)
                assert completed["status"] == "complete" and logs == 1
                assert (await apply_pack(login, pack, target))["status"] == "skipped"
                assert await history(owner, pack) == (completed, logs)

                overlap = read_law_pack(tmp_path / "overlap", [law("LAW-API-FIX-A", version="future", start="2027-01-01")],
                                        "fixture-law-overlap")
                with pytest.raises(InstallError, match="overlapping active"):
                    await apply_pack(login, overlap, target)
                assert await history(owner, overlap) == (None, 0)
                changed = read_law_pack(tmp_path / "collision", [law("LAW-API-FIX-A", content="different content")],
                                        "fixture-law-collision")
                with pytest.raises(InstallError, match="conflict"):
                    await apply_pack(login, changed, target)
                assert await history(owner, changed) == (None, 0)
                await owner.execute("""
                    UPDATE law_reference SET effective_to='2027-01-01' WHERE doc_code='LAW-API-FIX-A'
                """)
                await owner.execute("""
                    REVOKE SELECT, INSERT ON law_reference, law_chunk FROM rag_pipeline;
                    REVOKE INSERT, UPDATE ON pipeline_checkpoint, data_sync_log FROM rag_pipeline;
                """)
                skipped = await apply_pack(login, pack, target, slots="unused",
                                           embedder_factory=lambda: pytest.fail("requested embedding on completed pack"))
                assert (skipped["status"], skipped["changed_count"]) == ("skipped", 0)
                assert await history(owner, pack) == (completed, logs)
                assert await owner.fetchval("""
                    SELECT effective_to::text FROM law_reference WHERE doc_code='LAW-API-FIX-A'
                """) == "2027-01-01"
                await owner.execute("UPDATE data_sync_log SET changed_count=5 WHERE source_key=$1", pack.manifest.pack_id)
                try:
                    with pytest.raises(InstallError, match="completed history disagree"):
                        await apply_pack(login, pack, target)
                finally:
                    await owner.execute("UPDATE data_sync_log SET changed_count=4 WHERE source_key=$1", pack.manifest.pack_id)
                print(json.dumps({"completed_lifecycle_law": skipped["changed_count"], "date": "2027-01-01",
                                  "logs": logs, "history_read_only": True}))
                print("law: committed unit resumed, hash preflight and overlap zero writes, completion rolled back together")
            finally:
                await login.close()

    with_pool(run)


def test_same_pack_serializes_and_shares_embedding_budget(with_pool, test_dsn, tmp_path):
    pack = read_law_pack(tmp_path / "law", [law("LAW-API-LOCKED-PACK")], "fixture-law-lock")

    async def run(pool):
        async with pool.acquire() as owner:
            a = await pack_login(owner, test_dsn, LAW_PRIVILEGES)
            b = await pack_login(owner, test_dsn, LAW_PRIVILEGES)
            fake = FakeEmbed()
            tasks = []
            try:
                target = await owner.fetchval("SELECT current_database()")
                await owner.execute("SELECT pg_advisory_lock(3,1)")
                tasks.append(asyncio.create_task(apply_pack(a, pack, target, embedder_factory=lambda: fake)))
                async def wait_held():
                    async with asyncio.timeout(5):
                        while (await history(owner, pack))[0] is None:
                            await asyncio.sleep(.02)
                await wait_held()
                tasks.append(asyncio.create_task(apply_pack(b, pack, target, embedder_factory=lambda: fake)))
                await asyncio.sleep(.05)
                assert fake.calls == [] and not any(task.done() for task in tasks)
                await owner.execute("SELECT pg_advisory_unlock(3,1)")
                results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
                assert [(r["status"], r["changed_count"]) for r in results] == [("installed", 2), ("skipped", 0)]
                assert len(fake.calls) == 1 and (await history(owner, pack))[1] == 1
                print("same pack: one installer, one skip, embedding waits for shared worker slot")
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await owner.execute("SELECT pg_advisory_unlock(3,1)")
                await a.close()
                await b.close()

    with_pool(run)


async def seed_index_doc(owner, doc_id, grade, readers, title, section, content):
    await owner.execute("""
        INSERT INTO document (doc_id,title,doc_type,source_tier,knowledge_pack,dept_owner,allowed_depts,security_level)
        VALUES ($1,$2,'official_policy',1,'base','FIN',$3,$4)
    """, doc_id, title, readers, grade)
    vid = await owner.fetchval("""
        INSERT INTO document_version (doc_id,doc_version,raw_markdown,content_hash,version_status)
        VALUES ($1,'v1.0',$2,$3,'active') RETURNING version_id
    """, doc_id, render_header({"title": title, "allowed_depts": readers, "security_level": grade}) + content, "0" * 64)
    await owner.execute("UPDATE document SET current_version_id=$2 WHERE doc_id=$1", doc_id, vid)
    cid = f"{doc_id}::v1.0::c001"
    await owner.execute("""
        INSERT INTO chunk (chunk_id,doc_id,version_id,chunk_index,section_path,content,tsv,embedding)
        VALUES ($1,$2,$3,1,$4,$5,to_tsvector('simple',$6),$7::halfvec)
    """, cid, doc_id, vid, section, content, tsv_source(title, section, content), str([1.0] + [0.0] * 1023))
    return cid


async def seed_index_law(owner, code, content):
    law_id = await owner.fetchval("""
        INSERT INTO law_reference (doc_code,law_version,title,effective_from,content_markdown)
        VALUES ($1,'1','합성 법령','2026-01-01','가상 원문') RETURNING law_version_id
    """, code)
    await owner.execute("""
        INSERT INTO law_chunk (law_chunk_id,law_version_id,doc_code,chunk_index,section_path,content,tsv,embedding)
        VALUES ($1,$2,$3,1,'제1조',$4,to_tsvector('simple',$5),$6::halfvec)
    """, f"{code}::1::c001", law_id, code, content, tsv_source("합성 법령", "제1조", content),
        str([1.0] + [0.0] * 1023))
    return law_id


def test_ontology_apply_acl_retag_and_effective_column_rights(with_pool, test_dsn, tmp_path):
    term = "공유 검증표식"
    allowed = concept(term=term)
    root = write_pack(tmp_path / "ontology", "knowledge", "fixture-ontology", concepts=[allowed])
    pack = load_pack(root)
    missing = load_pack(write_pack(tmp_path / "missing", "knowledge", "fixture-ontology-missing",
                                   concepts=[concept("FIX-MISSING", "빠진개념", source_doc_id="NOWHERE-1", related_doc_ids=["NOWHERE-2", "PACK-PRIVATE"])]))

    async def run(pool):
        async with pool.acquire() as owner:
            target = await owner.fetchval("SELECT current_database()")
            await ontology.reload_if_changed(owner)
            cid = await seed_index_doc(owner, "PACK-INDEX", "C", ["ALL_EMP"], "공유\t검증표식", "제1조", "합성 본문")
            unrelated = await seed_index_doc(owner, "PACK-OTHER", "C", ["ALL_EMP"], "다른 용어", "제1조", "다른 본문")
            private_id = await seed_index_doc(owner, "PACK-PRIVATE", "B", ["FIN"], "제한 문서", "제1조", term)
            law_id = await seed_index_law(owner, "LAW-API-RETAG-FIX", "＊ 공유\t검증표식 ·")
            old_law = await owner.fetchrow("SELECT content,embedding::text FROM law_chunk WHERE law_version_id=$1", law_id)
            before_grants = await owner.fetchrow("""
                SELECT has_table_privilege('rag_pipeline','public.chunk','UPDATE') AS direct_or_inherited_table,
                       has_column_privilege('rag_pipeline','public.chunk','tsv','UPDATE') AS tsv,
                       has_column_privilege('rag_pipeline','public.chunk','concept_ids','UPDATE') AS concept_ids,
                       has_column_privilege('rag_pipeline','public.chunk','applied_dict_version','UPDATE') AS applied_dict_version,
                       has_column_privilege('rag_pipeline','public.chunk','content','UPDATE') AS content,
                       has_column_privilege('rag_pipeline','public.chunk','embedding','UPDATE') AS embedding
            """)
            assert not before_grants["direct_or_inherited_table"]
            assert not before_grants["content"] and not before_grants["embedding"]
            login = await pack_login(owner, test_dsn, ONTOLOGY_TEST_PRIVILEGES)
            try:
                inserted_before = await owner.fetchval("SELECT count(*) FROM ontology_concept")
                await owner.execute("REVOKE UPDATE ON chunk FROM rag_pipeline")
                updates_before = await effective_chunk_updates(login)
                assert not any(updates_before.values())
                await owner.execute("GRANT UPDATE (tsv) ON chunk TO rag_pipeline")
                direct = await effective_chunk_updates(login)
                await owner.execute("REVOKE UPDATE ON chunk FROM rag_pipeline")
                revoked = await effective_chunk_updates(login)
                assert direct["tsv"] and revoked == updates_before
                print(json.dumps({"direct_tsv_granted": direct["tsv"], "after_table_revoke": revoked["tsv"]}))
                with pytest.raises(InstallError, match=r"chunk\.tsv UPDATE"):
                    await apply_pack(login, pack, target)
                assert await history(owner, pack) == (None, 0)
                assert await owner.fetchval("SELECT count(*) FROM ontology_concept") == inserted_before
                await owner.execute(f"GRANT UPDATE ({', '.join(ONTOLOGY_PRIVILEGES[('chunk', 'UPDATE')])}) ON chunk TO {ROLE}")
                after_grants = await effective_chunk_updates(login)
                assert after_grants == {"tsv": True, "concept_ids": True, "applied_dict_version": True,
                                        "content": False, "embedding": False}
                for col in ("content", "embedding"):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc:
                        await login.execute(f"UPDATE chunk SET {col}=NULL WHERE chunk_id=$1", cid)
                    assert exc.value.sqlstate == "42501"
                with pytest.raises(InstallError, match="^FIX-MISSING: missing source or related documents: NOWHERE-1, NOWHERE-2$"):
                    await apply_pack(login, missing, target)
                assert await history(owner, missing) == (None, 0)
                before = await owner.fetchrow("""
                    SELECT c.tsv::text,c.content,c.embedding::text,v.raw_markdown,d.current_version_id
                    FROM chunk c JOIN document_version v USING(version_id) JOIN document d ON d.doc_id=c.doc_id WHERE c.chunk_id=$1
                """, cid)
                other = await owner.fetchrow("SELECT tsv::text,concept_ids,applied_dict_version FROM chunk WHERE chunk_id=$1", unrelated)

                # The resident publisher/restore lock must hold before the installer starts its first write.
                async with owner.transaction():
                    await lock_dictionary(owner)
                    task = asyncio.create_task(apply_pack(login, pack, target))
                    await asyncio.sleep(.05)
                    assert not task.done() and await history(owner, pack) == (None, 0)
                installed = await asyncio.wait_for(task, 15)
                assert installed["retagged_chunks"] == 2 and installed["retagged_law_chunks"] == 1
                assert old_law == await owner.fetchrow("SELECT content,embedding::text FROM law_chunk WHERE law_version_id=$1", law_id)
                after = await owner.fetchrow("""
                    SELECT c.tsv::text,c.content,c.embedding::text,v.raw_markdown,d.current_version_id
                    FROM chunk c JOIN document_version v USING(version_id) JOIN document d ON d.doc_id=c.doc_id WHERE c.chunk_id=$1
                """, cid)
                tags = await owner.fetchrow("SELECT concept_ids,applied_dict_version FROM chunk WHERE chunk_id=$1", cid)
                assert tags["concept_ids"] == [allowed["concept_id"]] and "v-test" in tags["applied_dict_version"]
                for key in ("content", "embedding", "raw_markdown", "current_version_id"):
                    assert before[key] == after[key]
                assert other == await owner.fetchrow("SELECT tsv::text,concept_ids,applied_dict_version FROM chunk WHERE chunk_id=$1", unrelated)
                async with owner.transaction(readonly=True):
                    dictionary = await IndexDictionary.load(owner)
                    initial = tsv_source("공유\t검증표식", "제1조", "합성 본문")
                    assert after["tsv"] == await owner.fetchval("SELECT to_tsvector('simple',$1)::text", initial)
                    assert tags["concept_ids"] == dictionary.concepts(initial, "base", ["ALL_EMP"], "C")
                    law_source = tsv_source("합성 법령", "제1조", "＊ 공유\t검증표식 ·")
                    assert await owner.fetchval("SELECT tsv::text FROM law_chunk WHERE law_version_id=$1", law_id) == (
                        await owner.fetchval("SELECT to_tsvector('simple',$1)::text", law_source))
                assert await ontology.reload_if_changed(owner)
                assert allowed["concept_id"] in {c.concept_id for c in ontology.current().concepts}
                assert (await apply_pack(login, pack, target))["status"] == "skipped"
                private = concept("FIX-PRIVATE", term, dict_version="v-private", dept_owner="FIN",
                                  security_level="B", allowed_depts=["FIN"], source_doc_id="PACK-PRIVATE")
                extra = load_pack(write_pack(tmp_path / "private", "knowledge", "fixture-private", concepts=[private]))
                assert (await apply_pack(login, extra, target))["changed_count"] == 1
                assert (await apply_pack(login, extra, target))["status"] == "skipped"
                both = await owner.fetch("""
                    SELECT concept_id,security_level,allowed_depts FROM ontology_concept
                    WHERE canonical_term=$1
                """, term)
                assert {tuple((r["concept_id"], r["security_level"], tuple(r["allowed_depts"]))) for r in both} == {
                    (allowed["concept_id"], "C", ("ALL_EMP",)), (private["concept_id"], "B", ("FIN",))}
                assert await owner.fetchval("SELECT concept_ids FROM chunk WHERE chunk_id=$1", cid) == [allowed["concept_id"]]
                assert set(await owner.fetchval("SELECT concept_ids FROM chunk WHERE chunk_id=$1", private_id)) == {
                    allowed["concept_id"], private["concept_id"]}
                collision = load_pack(write_pack(tmp_path / "same-id", "knowledge", "fixture-same-id",
                    concepts=[allowed | {"dict_version": "v-other", "description": "합성 충돌"}]))
                kept = await apply_pack(login, collision, target)
                assert (kept["status"], kept["changed_count"], kept["skipped_terms"], kept["overlapping_terms"]) == ("skipped", 0, 1, [])
                assert await owner.fetchval("SELECT description FROM ontology_concept WHERE concept_id=$1", allowed["concept_id"]) == allowed["description"]
                await owner.execute("UPDATE ontology_concept SET description='합성 운영 변경' WHERE concept_id=$1",
                                    allowed["concept_id"])
                finished = await history(owner, pack)
                skipped = await apply_pack(login, pack, target)
                assert (skipped["status"], skipped["changed_count"]) == ("skipped", 0)
                assert await history(owner, pack) == finished
                assert await owner.fetchval("SELECT description FROM ontology_concept WHERE concept_id=$1",
                                            allowed["concept_id"]) == "합성 운영 변경"
                print(json.dumps({"completed_lifecycle_ontology": skipped["changed_count"], "logs": finished[1]}))
                print(json.dumps({"received": dict(before_grants), "role_before": updates_before,
                                  "role_after": after_grants, "content_embedding_sqlstate": "42501",
                                  "denied_first_writes": 0, "retagged_chunks": installed["retagged_chunks"]}))
            finally:
                await login.close()

    with_pool(run)


def test_pack_apply_cli_uses_named_login_and_validated_bytes(with_pool, test_dsn, tmp_path, monkeypatch, capsys):
    from fakes import tiny_tokenizer_sha256
    from rag_pipeline import install_pack, pack_store

    pack = read_law_pack(tmp_path / "cli", [law("LAW-API-CLI-FIX")], "fixture-law-cli")

    async def grant(pool):
        async with pool.acquire() as owner:
            conn = await pack_login(owner, test_dsn, LAW_PRIVILEGES)
            await conn.close()

    with_pool(grant)
    parsed = urlsplit(test_dsn)
    for key, value in {
        "RAG_PACK_DATABASE_URL": parsed._replace(netloc=f"{ROLE}@127.0.0.1:{parsed.port}").geturl(),
        "RAG_PACK_TARGET_DATABASE": parsed.path.removeprefix("/"),
        "RAG_PACK_TOKENIZER_PATH": tiny_tokenizer_path(),
        "RAG_PACK_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "RAG_PACK_EMBED_BASE_URL": "http://unreachable.invalid/v1",
    }.items():
        monkeypatch.setenv(key, str(value))
    fake = FakeEmbed()
    monkeypatch.setattr(pack_store, "OpenAIEmbeddingClient", lambda *args, **kwargs: fake)
    args = ["--pack-dir", str(tmp_path / "cli")]
    assert install_pack.main(["--check", *args]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["sha256"] == pack.sha256 and not fake.calls
    assert install_pack.main(["--apply", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["sha256"] == summary["sha256"] and result["status"] == "installed"
    assert len(fake.calls) == 1 and install_pack.main(["--apply", *args]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "skipped" and len(fake.calls) == 1
    monkeypatch.setenv("RAG_PACK_TARGET_DATABASE", "different-target")
    assert install_pack.main(["--apply", *args]) == 1
    assert "named pack target" in capsys.readouterr().err


def test_retag_uses_proposed_pending_acl_and_stamps_the_installed_pack(with_pool, test_dsn, tmp_path):
    from rag_pipeline.chunk_history import promote_version_chunks
    from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary
    from rag_pipeline.publish import ChunkOwner, insert_chunks
    from rag_shared.chunking import Chunk

    term, alias = "공유 판표식", "독립 묶음 이름"
    private = concept("ACL-B", term, dict_version="rv1", knowledge_pack="ecommerce",
                      security_level="B", dept_owner="FIN", allowed_depts=["FIN"])
    public = concept("ACL-C", term, dict_version="rv2", knowledge_pack="it_service", synonyms=[alias])
    initial = load_pack(write_pack(tmp_path / "b", "knowledge", "acl-variant-private", concepts=[private]))
    update = load_pack(write_pack(tmp_path / "c", "knowledge", "acl-variant-public", concepts=[public]))
    body = f"{term} · {alias}"

    async def run(pool):
        async with pool.acquire() as owner:
            target = await owner.fetchval("SELECT current_database()")
            login = await pack_login(owner, test_dsn, ONTOLOGY_TEST_PRIVILEGES)
            try:
                await apply_pack(login, initial, target)
                await ontology.reload_if_changed(owner)
                current = await seed_index_doc(owner, "PACK-ACL-CASE", "C", ["ALL_EMP"], "합성 제목", "제1조", body)
                untouched = await seed_index_doc(owner, "PACK-ACL-OTHER", "C", ["ALL_EMP"], "무관", "제1조", "무관")
                await owner.execute("UPDATE document SET knowledge_pack='it_service' WHERE doc_id='PACK-ACL-CASE'")
                await owner.execute(
                    "GRANT SELECT, INSERT, DELETE ON chunk_history TO rag_pipeline;"
                    "GRANT INSERT ON chunk TO rag_pipeline;"
                )
                head = {"title": "합성 제목", "security_level": "B", "allowed_depts": ["FIN"], "knowledge_pack": "ecommerce"}
                version = await owner.fetchval("""
                    INSERT INTO document_version (doc_id,doc_version,raw_markdown,content_hash,version_status)
                    VALUES ('PACK-ACL-CASE','v2.0',$1,$2,'pending_review') RETURNING version_id
                """, render_header(head) + body, "0" * 64)
                pending = "PACK-ACL-CASE::v2.0::c001"
                async with login.transaction():
                    await lock_dictionary(login)
                    await insert_chunks(login, ChunkOwner("PACK-ACL-CASE", version, head, head, pending=True),
                                        [Chunk(pending, "제1조", body, "synthetic")], [[1.0] + [0.0] * 1023])

                async def snapshot():
                    rows = await owner.fetch("""
                        SELECT c.chunk_id,c.tsv::text AS tsv,c.concept_ids,c.applied_dict_version AS stamp,
                               md5(v.raw_markdown) AS raw_hash,md5(c.embedding::text) AS vector_hash,'chunk' AS src
                        FROM chunk c JOIN document_version v USING(version_id) WHERE c.chunk_id=ANY($1)
                        UNION ALL
                        SELECT c.chunk_id,c.tsv::text AS tsv,c.concept_ids,c.applied_dict_version AS stamp,
                               md5(v.raw_markdown) AS raw_hash,md5(c.embedding::text) AS vector_hash,'chunk_history' AS src
                        FROM chunk_history c JOIN document_version v USING(version_id) WHERE c.chunk_id=ANY($1)
                    """, [current, pending, untouched])
                    return {r["chunk_id"]: {k: r[k] for k in r.keys() if k != "chunk_id"} for r in rows}

                before = await snapshot()
                assert before[pending]["src"] == "chunk_history"
                assert before[pending]["concept_ids"] == ["ACL-B"] and "rv1" in before[pending]["stamp"]
                result = await apply_pack(login, update, target)
                after = await snapshot()
                # 1단계 동기 재태깅은 현행 chunk 만 대상; chunk_history 의 검수 대기 판은 그대로 둔다.
                assert result["retagged_chunks"] == 1
                assert after[current]["concept_ids"] == ["ACL-C"] and after[current]["stamp"] == "rv2"
                assert after[current]["tsv"] != before[current]["tsv"]
                assert after[pending] == before[pending]
                assert after[untouched] == before[untouched]
                for key in after:
                    for field in ("raw_hash", "vector_hash"):
                        assert before[key][field] == after[key][field]

                # 승격(A) 시 현행 사전과 현행 문서 ACL 로 세 열이 다시 계산된다.
                doc_row = await owner.fetchrow(
                    "SELECT title, knowledge_pack, allowed_depts, security_level FROM document WHERE doc_id='PACK-ACL-CASE'"
                )
                async with login.transaction():
                    await lock_dictionary(login)
                    await login.fetchval("SELECT 1 FROM document WHERE doc_id='PACK-ACL-CASE' FOR UPDATE")
                    assert await promote_version_chunks(login, "PACK-ACL-CASE", version, head, doc_row) == 1
                promoted = await snapshot()
                expected_version = (await IndexDictionary.load(owner)).version
                assert promoted[pending]["src"] == "chunk"
                assert promoted[pending]["concept_ids"] == ["ACL-C"]
                assert promoted[pending]["stamp"] == expected_version
                assert promoted[pending]["stamp"] != before[pending]["stamp"]
                assert promoted[pending]["tsv"] != before[pending]["tsv"]
                assert promoted[pending]["vector_hash"] == before[pending]["vector_hash"]
                print(json.dumps({"version_comparison": after}, ensure_ascii=False, sort_keys=True))
            finally:
                await login.close()

    with_pool(run)


@pytest.mark.parametrize("case", ["unaffected", "identical", "chunk", "law_chunk", "race"])
def test_terms_need_the_index_update_rights_and_change_only_matching_rows(with_pool, test_dsn, tmp_path, case):
    color, version = {"unaffected": ("초록", "u"), "identical": ("보라", "i"), "chunk": ("노랑", "c"),
                      "law_chunk": ("주황", "l"), "race": ("파랑", "r")}[case]
    term = f"{color} 정합표식"
    matched = f"＊ {color}\t정합표식 ·"
    acl = {"dept_owner": "FIN", "security_level": "B", "allowed_depts": ["FIN"]} if case == "identical" else {}
    entry = concept(f"RT-{case}", term, dict_version=version, **acl)
    pack = load_pack(write_pack(tmp_path / "retag", "knowledge", f"retag-{case}", concepts=[entry]))

    async def run(pool):
        async with pool.acquire() as owner:
            target = await owner.fetchval("SELECT current_database()")
            login = await pack_login(owner, test_dsn, ONTOLOGY_TEST_PRIVILEGES)
            label = f"RETAG-{case}"
            try:
                await owner.execute("REVOKE UPDATE ON chunk, law_chunk FROM rag_pipeline")
                missing = [f"{table}.{column} UPDATE" for table in ("chunk", "law_chunk") for column in ONTOLOGY_PRIVILEGES[(table, "UPDATE")]]
                with pytest.raises(InstallError) as error:
                    await apply_pack(login, pack, target)
                assert str(error.value).endswith(": " + ", ".join(missing)) and await history(owner, pack) == (None, 0)
                assert not await owner.fetchval("SELECT EXISTS (SELECT FROM ontology_concept WHERE concept_id=$1)", entry["concept_id"])
                assert await login.fetchval("SELECT session_user=current_user AND current_user='rag_pipeline'")
                assert not any((await effective_chunk_updates(login)).values())
                assert not await login.fetchval("SELECT has_column_privilege('public.law_chunk','tsv','UPDATE')")
                # For the identical case both index lexeme sets are already normalized. The B concept is
                # outside the C document's ACL, and changing only its recorded dictionary version is a no-op.
                async with owner.transaction():
                    if case == "identical":
                        await insert_rows(owner, "ontology_concept", CONCEPT, pack.concepts)
                    await IndexDictionary.load(owner)
                    await owner.execute("DELETE FROM ontology_concept WHERE concept_id=$1", entry["concept_id"])
                cid = await seed_index_doc(owner, label, "C", ["ALL_EMP"], "합성 문서", "제1조",
                                           matched if case in ("identical", "chunk") else "다른 내용")
                law_id = await seed_index_law(owner, f"LAW-{label}",
                                              matched if case in ("identical", "law_chunk") else "다른 내용")

                async def snapshot():
                    return (
                        await owner.fetchrow("""
                            SELECT tsv::text AS tsv, concept_ids, applied_dict_version AS stamp, content, embedding::text
                            FROM chunk WHERE chunk_id=$1
                        """, cid),
                        await owner.fetchrow("SELECT tsv::text AS tsv, content, embedding::text FROM law_chunk WHERE law_version_id=$1", law_id),
                    )

                before = await snapshot()

                class RacingLogin:
                    def __getattr__(self, key):
                        return getattr(login, key)

                    async def execute(self, query, *args):
                        nonlocal cid, before
                        result = await login.execute(query, *args)
                        if query.startswith("INSERT INTO pipeline_checkpoint"):
                            # A cooperating publisher arrives after the read preflight releases the lock.
                            async with owner.transaction():
                                await lock_dictionary(owner)
                                await IndexDictionary.load(owner)
                                cid = await seed_index_doc(owner, f"{label}-late", "C", ["ALL_EMP"],
                                                           "합성 문서", "제1조", matched)
                                before = await snapshot()
                        return result

                needed = {"chunk": "chunk", "law_chunk": "law_chunk", "race": "chunk"}.get(case)
                for table in ("chunk", "law_chunk"):
                    await owner.execute(f"GRANT UPDATE ({', '.join(ONTOLOGY_PRIVILEGES[(table, 'UPDATE')])}) ON {table} TO rag_pipeline")
                result = await apply_pack(RacingLogin() if case == "race" else login, pack, target)
                assert (result["status"], result["changed_count"]) == ("installed", 1)
                assert (result["retagged_chunks"], result["retagged_law_chunks"]) == (int(needed == "chunk"), int(needed == "law_chunk"))
                after = await snapshot()
                if needed == "chunk":
                    assert after[0]["concept_ids"] == [entry["concept_id"]] and after[0]["stamp"] == version
                    assert after[1] == before[1]
                elif needed == "law_chunk":
                    assert after[0] == before[0] and after[1]["tsv"] != before[1]["tsv"]
                else:
                    assert after == before
                for old, new in zip(before, after):
                    assert (old["content"], old["embedding"]) == (new["content"], new["embedding"])
                finished = await history(owner, pack)
                assert finished[0]["status"] == "complete" and finished[1] == 1
                await owner.execute("REVOKE UPDATE ON chunk, law_chunk FROM rag_pipeline")
                again = await apply_pack(login, pack, target)
                assert (again["status"], again["changed_count"]) == ("skipped", 0)
                assert await snapshot() == after and await history(owner, pack) == finished
                print(json.dumps({"case": case, "required_update_table": needed,
                                  "retagged_chunks": result["retagged_chunks"], "retagged_law_chunks": result["retagged_law_chunks"],
                                  "applied_history_rows": finished[1], "repeat_writes": again["changed_count"]}))
            finally:
                await login.close()
                await owner.execute("DELETE FROM ontology_concept WHERE concept_id=$1", entry["concept_id"])

    with_pool(run)


def test_packs_that_share_a_dictionary_version_add_to_the_company_dictionary(with_pool, test_dsn, tmp_path):
    """한 사전(같은 판)을 나눈 두 팩. 회사가 같은 판으로 더한 용어가 있고, 그 표기가 팩의 용어와 겹침."""
    first = load_pack(write_pack(tmp_path / "first", "knowledge", "split-first", concepts=[
        concept("SPLIT-A", "나눔갑표식"), concept("SPLIT-B", "나눔을표식", synonyms=["나눔 병 표식"]),
        concept("SPLIT-B1", "나눔정표식", parent_concept_id="SPLIT-B"), concept("SPLIT-A1", "나눔무표식", parent_concept_id="SPLIT-A")]))
    second = load_pack(write_pack(tmp_path / "second", "knowledge", "split-second", concepts=[
        concept("SPLIT-A", "나눔갑표식", description="다른 설명"), concept("SPLIT-C", "나눔기표식", parent_concept_id="SPLIT-A")]))
    orphan = load_pack(write_pack(tmp_path / "orphan", "knowledge", "split-orphan", concepts=[concept("SPLIT-X", "나눔경표식", parent_concept_id="NOWHERE")]))

    async def run(pool):
        async with pool.acquire() as owner:
            target = await owner.fetchval("SELECT current_database()")
            login = await pack_login(owner, test_dsn, ONTOLOGY_TEST_PRIVILEGES)
            try:
                await owner.execute("INSERT INTO ontology_concept (concept_id, dict_version, canonical_term, description, allowed_depts, security_level)"
                                    " VALUES ('COMPANY-1', 'v-test', '나눔병 표식', '회사가 더한 용어', '{ALL_EMP}', 'C')")
                done = await apply_pack(login, first, target)
                assert (done["changed_count"], done["skipped_terms"], done["overlapping_terms"]) == (3, 1, ["SPLIT-B"])
                done = await apply_pack(login, second, target)
                assert (done["changed_count"], done["skipped_terms"], done["overlapping_terms"]) == (1, 1, [])
                rows = await owner.fetch("SELECT concept_id, parent_concept_id, description FROM ontology_concept"
                                         " WHERE concept_id LIKE 'SPLIT-%' OR concept_id = 'COMPANY-1' ORDER BY concept_id")
                assert [(r["concept_id"], r["parent_concept_id"]) for r in rows] == [
                    ("COMPANY-1", None), ("SPLIT-A", None), ("SPLIT-A1", "SPLIT-A"), ("SPLIT-B1", None), ("SPLIT-C", "SPLIT-A")]
                assert [r["description"] for r in rows][:2] == ["회사가 더한 용어", "합성 사전 항목"]
                with pytest.raises(InstallError, match="^SPLIT-X: concept parent is absent .*: NOWHERE$"):
                    await apply_pack(login, orphan, target)
                assert await history(owner, orphan) == (None, 0)
            finally:
                await login.close()

    with_pool(run)

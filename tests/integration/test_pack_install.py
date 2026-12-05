"""External pack install against the disposable v2.3 fixture and its login role."""
import asyncio
import json
from urllib.parse import urlsplit

import asyncpg
import pytest

from fakes import tiny_tokenizer_path
from fakes_pack import concept, law, write_pack
from rag_api.settings import ontology
from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary
from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_law import PRIVILEGES as LAW_PRIVILEGES
from rag_pipeline.pack_ontology import PRIVILEGES as ONTOLOGY_PRIVILEGES
from rag_pipeline.pack_store import CONTROL_PRIVILEGES, InstallError, apply_pack, checkpoint_name
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import render_header

ROLE = "rag_pipeline"
CHUNK_COLUMNS = ("tsv", "concept_ids", "applied_dict_version", "content", "embedding")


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
                assert state["completed"] == [laws[0]["law_version_id"]] and count == 0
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
                assert incomplete["status"] == "installing" and len(incomplete["completed"]) == 2 and logs == 0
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


def test_ontology_apply_acl_retag_and_effective_column_rights(with_pool, test_dsn, tmp_path):
    term = "공유 검증표식"
    allowed = concept(term=term)
    root = write_pack(tmp_path / "ontology", "ontology", "fixture-ontology", concepts=[allowed])
    pack = load_pack(root)
    denied = load_pack(write_pack(tmp_path / "wider", "ontology", "fixture-ontology-wider",
                                  concepts=[concept("FIX-WIDE", "넓어진개념", source_doc_id="PACK-PRIVATE")]))
    too_long = load_pack(write_pack(tmp_path / "long", "ontology", "fixture-ontology-long",
                                    concepts=[concept("FIX-LONG", "긴버전개념", dict_version="v" * 32)]))

    async def run(pool):
        async with pool.acquire() as owner:
            target = await owner.fetchval("SELECT current_database()")
            await ontology.reload_if_changed(owner)
            cid = await seed_index_doc(owner, "PACK-INDEX", "C", ["ALL_EMP"], "공유\t검증표식", "제1조", "합성 본문")
            unrelated = await seed_index_doc(owner, "PACK-OTHER", "C", ["ALL_EMP"], "다른 용어", "제1조", "다른 본문")
            private_id = await seed_index_doc(owner, "PACK-PRIVATE", "B", ["FIN"], "제한 문서", "제1조", term)
            law_id = await owner.fetchval("""
                INSERT INTO law_reference (doc_code,law_version,title,effective_from,content_markdown)
                VALUES ('LAW-API-RETAG-FIX','1','합성 법령','2026-01-01','가상 원문') RETURNING law_version_id
            """)
            await owner.execute("""
                INSERT INTO law_chunk (law_chunk_id,law_version_id,doc_code,chunk_index,section_path,content,tsv,embedding)
                VALUES ('LAW-API-RETAG-FIX::1::c001',$1,'LAW-API-RETAG-FIX',1,'제1조',$2,to_tsvector('simple',$3),$4::halfvec)
            """, law_id, "＊ 공유\t검증표식 ·", tsv_source("합성 법령", "제1조", "＊ 공유\t검증표식 ·"), str([1.0] + [0.0] * 1023))
            old_law = await owner.fetchrow("SELECT content,embedding::text FROM law_chunk WHERE law_version_id=$1", law_id)
            before_grants = await owner.fetchrow("""
                SELECT has_table_privilege('rag_pipeline','public.chunk','UPDATE') AS direct_or_inherited_table,
                       has_column_privilege('rag_pipeline','public.chunk','tsv','UPDATE') AS tsv,
                       has_column_privilege('rag_pipeline','public.chunk','concept_ids','UPDATE') AS concept_ids,
                       has_column_privilege('rag_pipeline','public.chunk','applied_dict_version','UPDATE') AS applied_dict_version
            """)
            assert not any(before_grants.values())
            fixture = {k: v for k, v in ONTOLOGY_PRIVILEGES.items() if k[1] != "UPDATE"}
            login = await pack_login(owner, test_dsn, fixture)
            try:
                inserted_before = await owner.fetchval("SELECT count(*) FROM ontology_concept")
                updates_before = await effective_chunk_updates(login)
                assert not any(updates_before.values())
                with pytest.raises(InstallError, match=r"chunk\.tsv UPDATE"):
                    await apply_pack(login, pack, target)
                assert await history(owner, pack) == (None, 0)
                assert await owner.fetchval("SELECT count(*) FROM ontology_concept") == inserted_before
                for (table, action), columns in ONTOLOGY_PRIVILEGES.items():
                    if action == "UPDATE":
                        await owner.execute(f"GRANT UPDATE ({', '.join(columns)}) ON {table} TO {ROLE}")
                await owner.execute("GRANT UPDATE (current_version_id) ON document TO rag_pipeline")
                after_grants = await effective_chunk_updates(login)
                assert after_grants == {"tsv": True, "concept_ids": True, "applied_dict_version": True,
                                        "content": False, "embedding": False}
                for col in ("content", "embedding"):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc:
                        await login.execute(f"UPDATE chunk SET {col}=NULL WHERE chunk_id=$1", cid)
                    assert exc.value.sqlstate == "42501"
                for candidate, expected in ((denied, "current source document grade or ACL"),
                                            (too_long, "32 characters")):
                    with pytest.raises(InstallError, match=expected):
                        await apply_pack(login, candidate, target)
                    assert await history(owner, candidate) == (None, 0)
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
                extra = load_pack(write_pack(tmp_path / "private", "ontology", "fixture-private", concepts=[private]))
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
                collision = load_pack(write_pack(tmp_path / "same-id", "ontology", "fixture-same-id",
                    concepts=[allowed | {"dict_version": "v-other", "description": "합성 충돌"}]))
                with pytest.raises(InstallError, match="concept identifier already exists with different content"):
                    await apply_pack(login, collision, target)
                assert await history(owner, collision) == (None, 0)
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

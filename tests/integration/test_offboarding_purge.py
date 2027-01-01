"""퇴사자 폐기 `purge_offboarded` 를 실제 `rag_pipeline` 계정과 실제 저장소로: 지우면 안 되는 것이 그대로이고, 지워야 하는 것이 세 곳에서 모두 사라지며, 어디서 끊겨도 이어짐."""
import asyncio
import json
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest
from convert_files import docx, lines, p, pdf
from fakes import real_tokenizer_path
from formats_common import site
from job_logs import job_logs
from jobs_common import caller
from reading_server import reading_server
from offboarding_common import EMAIL, LEAVER, NUMBER, WORDS, Scene, connect
from test_api_documents_admin import ADMIN_UID
from test_ingest_reservation_recovery import rustfs
from test_pii_review import findings

from rag_pipeline import batch_import
from rag_pipeline.offboarding.values import MARK
from rag_pipeline.storage import S3Storage, StorageAccessError, StorageTransientError
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import DEFAULTS

__all__ = ["job_logs"]
CLEAN = "## 제1조 (정산)\n출장비는 영수증을 붙여 정산한다. 문의: akim@example.com\n"
OTHER = UUID(int=9002)


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture
def scene(tokenizer, monkeypatch, capsys, job_logs):
    """`scene(async fn(Scene))`."""
    def run(fn):
        async def go(s3, raw):
            bucket = raw + "-archive"
            s3.create_bucket(Bucket=bucket)
            s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
            monkeypatch.setenv("RAW_BUCKET", raw)
            monkeypatch.setenv("CHUNK_ARCHIVE_BUCKET", bucket)
            async with site(s3, raw, tokenizer, limit_s=120) as s:
                got = Scene(s, caller(_Db(s), monkeypatch, capsys), bucket, S3Storage(s3, raw), S3Storage(s3, bucket))
                connect(got, monkeypatch)
                await fn(got)
                assert await s.advisory_locks() == 0
        with rustfs() as fixture:
            asyncio.run(go(*fixture))
    return run


class _Db:
    """`caller` 가 쓰는 접속 주소."""

    def __init__(self, s) -> None:
        self.dsns = {"rag_pipeline": s.pipe_pool._connect_args[0]}

    def dsn(self, role):
        return self.dsns[role]


WORD = docx(p("<w:r><w:t>제1조(문의) 담당은 Kim@Example.com 이다.</w:t></w:r>"))


async def full(k: Scene) -> dict:
    """값이 여러 모양 · 여러 자리에 든 문서들과, 값이 없는 문서 하나."""
    await k.publish("IT-FIN-701", f"## 제1조 (문의 {NUMBER})\n{EMAIL}으로 보낸다.\n", title=f"안내 {EMAIL}", extra=f'source_org: "총무 {EMAIL}"\nsource_url: "https://example.com/{NUMBER}"\n')
    old = await k.current("IT-FIN-701")
    await k.publish("IT-FIN-701", f"## 제1조 (문의)\nKIM@EXAMPLE.COM에게 묻는다.\n\n## 제2조 (기한)\n14일 안에 한다.\n", mode="new_version")
    await k.keep_archive(old["version_id"])
    await k.publish("IT-FIN-702", f"<!-- {EMAIL} -->\n## 제1조 (기한)\n14일 안에 한다.\n")  # 올릴 때 주석을 빼므로 원본에만
    await k.publish("IT-FIN-703", CLEAN)
    word = await k.s.accepted("규정.docx", WORD, "admin")
    paper = await k.s.accepted("규정.pdf", pdf(lines("제1조(문의) 담당은 kim@example.com 이다.")), "admin")
    await k.s.run(2)
    await k.owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE doc_id = $1", word["doc_id"])
    again = await k.s.accepted("규정.docx", WORD, "admin", mode="new_version", doc_id=word["doc_id"])  # 게시되지 않은 접수
    await k.s.run()
    assert (await k.s.result(again["job_id"]))["result_code"] == "SKIP:UNCHANGED"
    assert EMAIL in await k.everything() and EMAIL not in (await k.current("IT-FIN-702"))["raw_markdown"]
    return {"old": old["version_id"], "docs": ["IT-FIN-701", "IT-FIN-702", word["doc_id"], paper["doc_id"]]}


@pytest.mark.parametrize("place", ["s3", "folder"])
def test_everything_of_a_person_who_left_is_removed_and_nothing_else(scene, monkeypatch, tmp_path, place):
    async def go(k: Scene):
        made = await full(k)
        connect(k, monkeypatch, folders=tmp_path if place == "folder" else None)
        await k.leaves()
        before = await k.current("IT-FIN-703"), [(i["object_version_id"], k.original("IT-FIN-703", i["object_version_id"])) for i in await k.intakes("IT-FIN-703")]
        assert await k.purge() == (0, 6, 0)  # 701 의 두 판, 702, Word 의 판과 접수, PDF

        text = await k.everything()
        assert not [w for w in (EMAIL, *WORDS[1:]) if w in text] and MARK in text and "<다른 사람>" in text
        assert not await k.owner.fetchval("SELECT EXISTS (SELECT FROM (SELECT tsv FROM chunk UNION ALL SELECT tsv FROM chunk_history) c"
                                          " WHERE c.tsv @@ to_tsquery('simple', $1))", " | ".join(WORDS))
        await k.assert_searchable_as_it_reads()
        for doc_id in made["docs"]:
            for intake in await k.intakes(doc_id):
                assert k.original(doc_id, intake["object_version_id"]) is None and intake["original_gone_at"] is not None
        assert list(k.archives.versions(f"content/{made['old']}.json")) == []
        assert await k.owner.fetchval("SELECT count(*) FROM document_version WHERE pii_purged_at IS NOT NULL AND chunk_archive_uri IS NULL") == 5

        now = await k.current("IT-FIN-703"), [(i["object_version_id"], k.original("IT-FIN-703", i["object_version_id"])) for i in await k.intakes("IT-FIN-703")]
        assert now == before and now[1][0][1] and (await k.intakes("IT-FIN-703"))[0]["original_gone_at"] is None

        assert await k.redactions() == 5  # 판마다 한 줄. 판이 아닌 접수는 문서 이력에만
        events = await k.owner.fetch("SELECT doc_id, version_id, metrics_json::text AS m FROM doc_lineage_event WHERE stage = 'redacted' AND outcome = 'ok'")
        assert len(events) == 6 and {e["doc_id"] for e in events} == set(made["docs"])
        record = await k.record()
        assert record["state"] == "done" and record["first_done_at"] and record["left_ids"] == [] and set(record["searched"]) == {"email", "employee_no"}

        audit = await k.owner.fetch("SELECT detail_json::text AS d, actor_user_id, target_user_id FROM auth_audit_log WHERE detail_json->>'trigger' = 'offboarding_pii_redact'")
        kept = json.dumps([dict(record), *map(dict, audit), *map(dict, events)], default=str).lower().replace(str(LEAVER), "", 1)
        assert not [w for w in (EMAIL, "e01234", str(LEAVER)) if w in kept]
        assert await k.purge() == (0, 0, 0) and await k.redactions() == 5
    scene(go)


def test_the_output_shows_documents_and_numbers_only(scene, capsys, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        await k.leaves()
        await k.person(OTHER, email=None, number=None, login="finance")
        await k.account_event(40, user=OTHER)
        k.remover = None
        from rag_pipeline.jobs import __main__ as jobs
        monkeypatch.setenv("DATABASE_URL", _Db(k.s).dsn("rag_pipeline"))
        capsys.readouterr()
        assert await asyncio.to_thread(jobs.main, ["purge_offboarded"]) == 1
        out = capsys.readouterr().out.lower()
        assert "it-fin-701" in out and "purge_key_missing" in out and "찾지 않은 값 1개" in out, out
        assert not [w for w in ("kim", "e01234", "finance", "leaver01", str(LEAVER), str(OTHER)) if w in out]
    scene(go)


# --- 지우면 안 되는 것 ------------------------------------------------------------------------------------------
async def _leave_of_absence(k):
    await k.person()
    await k.account_event(40, reason="휴직")


async def _still_waiting(k):
    await k.person()
    await k.account_event(29)


async def _came_back(k):
    await k.person(status="active")
    await k.account_event(40)
    await k.account_event(35, action="reactivate", reason=None)


async def _hired_again(k):
    await k.person(number=None)
    await k.account_event(40)
    await k.person(OTHER, number=None, login="again001", status="active")


async def _on_leave_with_the_same_address(k):
    await k.person(number=None)
    await k.account_event(40)
    await k.person(OTHER, number=None, login="again001")
    await k.account_event(40, user=OTHER, reason="휴직")


async def _left_before(k):
    await k.person()
    await k.account_event(101)


async def _ordinary_words(k):
    await k.person(email=None, number="1024", login="finance")
    await k.account_event(40)


async def _named_like_a_document(k):
    await k.person(email=None, number="it-fin-701", login="finance")
    await k.account_event(40)


@pytest.mark.parametrize("who", [_leave_of_absence, _still_waiting, _came_back, _hired_again, _on_leave_with_the_same_address, _left_before,
                                 _ordinary_words, _named_like_a_document])
def test_an_unsure_person_changes_nothing(scene, who):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}, finance 1024 it-fin-701\n")
        await k.enabled()
        await who(k)
        before = await k.current("IT-FIN-701")
        assert await k.purge() == (0, 0, 0)
        assert await k.current("IT-FIN-701") == before and k.original("IT-FIN-701", (await k.intakes("IT-FIN-701"))[0]["object_version_id"])
        assert (await k.record() or {"state": "open"})["state"] != "done"  # 끝났다고 적지 않음
    scene(go)


def test_the_first_night_takes_nobody_and_a_switched_off_setting_forgets_its_start(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.person()
        await k.account_event(40)
        started = "SELECT (metadata_json->>'enabled_since')::timestamptz FROM pipeline_checkpoint WHERE pipeline_name = 'offboarding-purge'"
        assert await k.purge() == (0, 0, 0) and await k.owner.fetchval(started) is not None and await k.record() is None
        await k.setting(enabled=False)
        assert await k.purge() == (0, 0, 0) and await k.owner.fetchval(started) is None
        await k.setting()
        assert await k.purge() == (0, 0, 0) and EMAIL in await k.everything()
        day = await k.owner.fetchval("SELECT (now() - interval '41 days')::date::text")
        assert await k.purge("--since", day, "--dry-run") == (0, 1, 0)
        assert EMAIL in await k.everything() and await k.record() is None and await k.redactions() == 0
        assert (await k.intakes("IT-FIN-701"))[0]["original_gone_at"] is None
        assert await k.purge("--since", day) == (0, 1, 0) and EMAIL not in await k.everything()
    scene(go)


# --- 폐기한 뒤 --------------------------------------------------------------------------------------------------
def test_a_run_out_of_time_goes_on_the_next_night(scene, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.leaves()
        from rag_pipeline.jobs import offboarding
        with monkeypatch.context() as patched:
            patched.setattr(offboarding, "LONGEST_S", -1.0)
            assert await k.purge() == (1, 0, 1) and await k.record() is None  # 세기도 못 함
        assert await k.purge() == (0, 1, 0) and (await k.record())["state"] == "done"
    scene(go)


def test_after_the_purge_new_uploads_are_published_and_cleaned_the_next_night(scene):
    async def go(k: Scene):
        body = f"## 제1조 (문의)\n{EMAIL}으로 보낸다.\n"
        await k.publish("IT-FIN-701", body)
        await k.leaves()
        assert (await k.purge())[:2] == (0, 1)
        await k.owner.execute("DELETE FROM auth_audit_log WHERE action = 'deactivate'")  # 보관 분기가 지나 떼어짐
        first = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", body, mode="new_version")  # 같은 원본을 다시
        second = await k.current("IT-FIN-701")
        assert second["version_id"] != first["version_id"] and EMAIL in second["raw_markdown"]
        res = await k.s.call("POST", "/IT-FIN-701/rollback", json={"current_version_id": str(second["version_id"])})
        assert (res.status_code, res.json()["error"]["detail"]["reason"]) == (409, "PII_PURGED")
        assert (await k.purge())[:2] == (0, 1) and EMAIL not in await k.everything()
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n총무팀에 묻는다.\n", mode="new_version")
        assert "총무팀" in (await k.current("IT-FIN-701"))["raw_markdown"]
        assert await k.purge() == (0, 0, 0) and await k.redactions() == 2
    scene(go)


def test_a_person_who_came_back_is_left_alone_from_then_on(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.leaves()
        assert (await k.purge())[:2] == (0, 1)
        await k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER)
        await k.account_event(0, action="reactivate", reason=None)
        await k.publish("IT-FIN-702", f"## 제1조 (문의)\n{EMAIL}\n")
        assert await k.purge() == (0, 0, 0) and (await k.record())["state"] == "reactivated"
        await k.owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", LEAVER)  # 감사 없이는 다시 고르지 않음
        assert await k.purge() == (0, 0, 0) and EMAIL in await k.everything()
    scene(go)


def test_a_person_who_comes_back_during_the_run_stops_it(scene, monkeypatch):
    async def go(k: Scene):
        for n in (1, 2):
            await k.publish(f"IT-FIN-70{n}", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.leaves()
        from rag_pipeline.offboarding import walk
        loop, real = asyncio.get_running_loop(), walk.Run._one

        async def comes_back(self, item):
            await real(self, item)
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER), loop))
        monkeypatch.setattr(walk.Run, "_one", comes_back)
        assert await k.purge() == (1, 1, 1)
        assert (await k.current("IT-FIN-702"))["pii_purged_at"] is None and (await k.record())["state"] == "open"
    scene(go)


@pytest.mark.parametrize("by_hand", [False, True], ids=["밤에 고름", "사람이 짚음"])
@pytest.mark.parametrize(("was", "to", "told"), [("resigned", "on_leave", None), ("access_end_date_expired", "resigned", 31)])
def test_a_cause_corrected_during_the_run_stops_it(scene, monkeypatch, was, to, told, by_hand):
    """화면이 "지우지 않음" · "31일 뒤"라고 답한 뒤에는 한 건도 더 지우지 않고, 다음 밤도 그 말대로."""
    async def go(k: Scene):
        for n in (1, 2, 3):
            await k.publish(f"IT-FIN-70{n}", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.person()
        await k.account_event(40, reason=was)
        await k.setting(reasons=[was, "resigned"] if was != "resigned" else [was])
        await k.enabled()
        from rag_pipeline.offboarding import walk
        loop, real, answers = asyncio.get_running_loop(), walk.Run._one, []

        async def corrected(self, item):
            await real(self, item)
            if not answers:
                r = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                    k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/deactivate", json={"cause": to}, headers={"x-actor": "company_admin"}), loop))
                answers.append((r.status_code, r.json().get("personal_data_removal_on")))
        with monkeypatch.context() as patched:
            patched.setattr(walk.Run, "_one", corrected)
            assert (await (k.pick(LEAVER) if by_hand else k.purge()))[1] == 1
        assert answers == [(200, told and (today_kst() + timedelta(days=told)).isoformat())]
        assert [bool((await k.current(f"IT-FIN-70{n}"))["pii_purged_at"]) for n in (1, 2, 3)] == [True, False, False]
        assert await k.purge() == (0, 0, 0) and [bool((await k.current(f"IT-FIN-70{n}"))["pii_purged_at"]) for n in (2, 3)] == [False, False]
    scene(go)


def test_an_original_still_being_processed_waits(scene):
    async def go(k: Scene):
        got = await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n", run=False)
        await k.leaves()
        await k.owner.execute("UPDATE document_intake SET created_at = now() - interval '5 days'")
        assert await k.purge() == (0, 0, 0)
        assert (await k.record())["seen_until"] < await k.owner.fetchval("SELECT now() - interval '4 days'")
        await k.owner.execute("UPDATE pipeline_job SET created_at = now()")
        await k.s.run()
        assert (await k.s.result(got["job_id"]))["outcome"] == "done"
        assert (await k.purge())[:2] == (0, 1) and EMAIL not in await k.everything()
    scene(go)


# --- 끊김 -----------------------------------------------------------------------------------------------------
class Killed(BaseException):
    """프로세스가 그 자리에서 죽음."""


@pytest.mark.parametrize("where", ["after_database", "after_archive", "after_mark", "after_original", "before_progress"])
def test_a_killed_run_is_finished_by_the_next_one(scene, monkeypatch, where):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}으로 보낸다.\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n총무팀에 묻는다.\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.leaves()
        from rag_pipeline.offboarding import walk
        from rag_pipeline.storage import ArchiveStore, OriginalStore

        def die(*args, **kwargs):
            raise Killed

        def then_die(real):
            def run(*args, **kwargs):
                real(*args, **kwargs)
                raise Killed
            return run
        place = {"after_database": (ArchiveStore, "remove", die), "after_archive": (ArchiveStore, "remove", then_die(ArchiveStore.remove)),
                 "after_mark": (OriginalStore, "remove", die), "after_original": (OriginalStore, "remove", then_die(OriginalStore.remove)),
                 "before_progress": (walk.Run, "_save_lap", die)}[where]
        with monkeypatch.context() as patched:
            patched.setattr(*place)
            with pytest.raises(Killed):
                await k.purge()
        assert (await k.record())["state"] == "open"
        # 끊긴 채로도 새 판은 게시됨
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n인사팀에 묻는다.\n", mode="new_version")
        assert "인사팀" in (await k.current("IT-FIN-701"))["raw_markdown"]
        code, _, failed = await k.purge()
        assert (code, failed) == (0, 0) and (await k.record())["state"] == "done"
        assert EMAIL not in await k.everything() and list(k.archives.versions(f"content/{old['version_id']}.json")) == []
        first = (await k.intakes("IT-FIN-701"))[0]
        assert k.original("IT-FIN-701", first["object_version_id"]) is None and first["original_gone_at"] and await k.redactions() == 1
        assert (await k.record())["removed_originals"] == [first["intake_id"]]
        told = await k.owner.fetch("SELECT metrics_json->>'original' AS original FROM doc_lineage_event WHERE stage = 'redacted' AND intake_id = $1", first["intake_id"])
        assert [row["original"] for row in told] == ["true"]  # 지운 바로 뒤에 끊겨도 한 줄
    scene(go)


def test_without_the_embedding_server_the_text_waits_and_originals_go(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.publish("IT-FIN-702", f"<!-- {EMAIL} -->\n{CLEAN}")
        await k.leaves()
        k.embedder.fail_passages = ConnectionError("down")
        assert await k.purge() == (1, 1, 1)
        assert EMAIL in (await k.current("IT-FIN-701"))["raw_markdown"] and (await k.current("IT-FIN-701"))["pii_purged_at"] is None
        assert k.original("IT-FIN-701", (await k.intakes("IT-FIN-701"))[0]["object_version_id"])
        assert (await k.record())["state"] == "open" and len((await k.record())["left_ids"]) == 1
        k.embedder.fail_passages = None
        assert await k.purge() == (0, 1, 0) and (await k.record())["state"] == "done" and EMAIL not in await k.everything()
    scene(go)


@pytest.mark.parametrize("key", ["none", "not_allowed"])
def test_without_the_deleting_key_the_original_stays_and_the_account_is_not_done(scene, key):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.leaves()
        allowed = k.remover

        class Denied(S3Storage):
            def delete(self, versions):
                raise StorageAccessError("denied")
        k.remover = None if key == "none" else Denied(k.s.s3, k.s.raw)
        for _ in range(2):
            assert await k.purge() == (1, 0, 1)
            assert EMAIL not in await k.everything() and (await k.record())["state"] == "open" and (await k.record())["first_done_at"] is None
            assert k.original("IT-FIN-701", (await k.intakes("IT-FIN-701"))[0]["object_version_id"])
        await k.publish("IT-FIN-701", CLEAN, mode="new_version")
        assert "영수증" in (await k.current("IT-FIN-701"))["raw_markdown"]
        k.remover = allowed
        assert await k.purge() == (0, 1, 0) and await k.redactions() == 1 and (await k.record())["state"] == "done"
        assert k.original("IT-FIN-701", (await k.intakes("IT-FIN-701"))[0]["object_version_id"]) is None
    scene(go)


class Unsure:
    """HEAD 가 `sure` 번 뒤부터 물은 판이 아닌 답(`version`)을 하는 S3. 지우라는 것은 적기만 하고 지우지 않음."""

    def __init__(self, s3, version: str | None, sure: int) -> None:
        self.s3, self.version, self.sure, self.deleted = s3, version, sure, []

    def __getattr__(self, name):
        return getattr(self.s3, name)

    def head_object(self, **asked):
        self.sure -= 1
        return self.s3.head_object(**asked) | ({} if self.sure >= 0 else {"VersionId": self.version})

    def delete_objects(self, *, Delete, **_):
        self.deleted += [item["VersionId"] for item in Delete["Objects"]]
        return {}


@pytest.mark.parametrize("version", [None, "another-version"], ids=["missing", "other"])
@pytest.mark.parametrize("sure", [1, 2], ids=["before_removing", "after_removing"])
def test_an_original_the_store_does_not_confirm_is_neither_removed_nor_called_gone(scene, sure, version):
    """지우기 앞에 물은 판이라고 확인되지 않으면 아무것도 지우지 않고, 지운 뒤에 확인되지 않으면 끝난 것으로 적지 않음."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        await k.leaves()
        original = (await k.intakes("IT-FIN-701"))[0]["object_version_id"]
        real, store = k.originals, Unsure(k.s.s3, version, sure)
        k.originals = k.remover = S3Storage(store, k.s.raw)
        for _ in range(2):  # 다음 밤에도 확인되지 않으면 그대로
            assert await k.purge() == (1, 0, 1)
            assert store.deleted == [original] * (sure - 1) and real.read("IT-FIN-701.md", original)
            assert (await k.record())["state"] == "open" and (await k.record())["first_done_at"] is None
            assert not await k.owner.fetchval("SELECT count(*) FROM doc_lineage_event WHERE stage = 'redacted'")
        k.originals = k.remover = real
        assert await k.purge() == (0, 1, 0) and (await k.record())["state"] == "done" and k.original("IT-FIN-701", original) is None
    scene(go)


def test_a_store_that_does_not_answer_stops_the_run(scene, monkeypatch):
    async def go(k: Scene):
        for n in range(7):
            await k.publish(f"IT-FIN-70{n}", f"## 제1조 (문의)\n{EMAIL} {n}\n")
        await k.leaves()

        def down(*args, **kwargs):
            raise StorageTransientError("down")
        with monkeypatch.context() as patched:
            patched.setattr(S3Storage, "find", down)
            assert await k.purge() == (1, 0, 6)  # 다섯 번 답이 없으면 멈춤
        assert await k.purge() == (0, 7, 0) and EMAIL not in await k.everything()
    scene(go)


def test_a_waiting_version_is_looked_at_again_after_its_text_changed(scene):
    """값의 길이가 달라져 뒤의 자리가 밀림: 걸린 자리를 새 글에서 다시 찾아 넣음. 그래서 반려하면 그 자리가 가려짐."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}에게 묻는다. 연락처는 010-2345-6789 이다.\n\n홍길동 과장의 연봉은 5,200만 원이다.\n", title=f"안내 {EMAIL}")
        waiting = await k.s.version("IT-FIN-701")
        found = [("phone_number", "010-2345-6789"), ("salary", "5,200만 원")]
        places = "SELECT array_agg(start_at ORDER BY start_at) FROM document_pii_finding"
        assert waiting["version_status"] == "pending_review" and await findings(k.owner, waiting["version_id"]) == found
        before = await k.owner.fetchval(places)
        await k.leaves()
        assert (await k.purge())[0] == 0 and EMAIL not in await k.everything()
        now = await k.s.version("IT-FIN-701")
        assert now["version_status"] == "pending_review" and await findings(k.owner, now["version_id"]) == found and await k.owner.fetchval(places) != before
        res = await k.s.call("POST", f"/IT-FIN-701/versions/{now['version_id']}/reject", "admin", json={"reason": "번호를 지움"})
        assert res.status_code == 200, res.text
        gone = (await k.s.version("IT-FIN-701"))["raw_markdown"]
        assert "●●●-●●●●-●●●●" in gone and "5,200" not in gone
    scene(go)


def test_a_version_published_meanwhile_is_computed_again(scene, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL}\n")
        old = await k.current("IT-FIN-701")
        await k.leaves()
        from rag_pipeline.offboarding import embedding
        loop, real, seen = asyncio.get_running_loop(), embedding.Embedding.__call__, []

        async def publish_first(self, texts):
            if not seen:
                seen.append(1)
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                    k.publish("IT-FIN-701", "## 제1조 (문의)\n총무팀에 묻는다.\n", mode="new_version"), loop))
            return await real(self, texts)
        monkeypatch.setattr(embedding.Embedding, "__call__", publish_first)
        assert await k.purge() == (0, 1, 0)
        now = await k.current("IT-FIN-701")
        assert now["version_id"] != old["version_id"] and "총무팀" in now["raw_markdown"] and now["pii_purged_at"] is None
        assert EMAIL not in await k.everything()
        assert await k.owner.fetchval("SELECT count(*) FROM chunk_history WHERE version_id = $1 AND content LIKE '%' || $2 || '%'", old["version_id"], MARK) == 1
    scene(go)


def test_a_file_that_cannot_be_read_is_counted_and_not_removed(scene):
    async def go(k: Scene):
        got = await k.s.accepted("규정.docx", WORD, "admin")
        await k.s.run()
        await k.owner.execute("UPDATE document_version SET raw_markdown = replace(raw_markdown, 'Kim@Example.com', '-')")
        await k.owner.execute("UPDATE chunk_history SET content = replace(content, 'Kim@Example.com', '-')")
        await k.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('upload_formats', $1::jsonb)",
                              json.dumps({"allowed": ["md", "docx"], "max_pages": 300, "timeout_seconds": 60}))
        await k.leaves()
        from rag_pipeline.convert.errors import ConvertError
        from rag_pipeline.offboarding import places

        async def broken(*args):
            raise ConvertError("BROKEN")
        real, places.convert = places.convert, broken
        try:
            assert await k.purge() == (0, 0, 0)
        finally:
            places.convert = real
        assert k.original(got["doc_id"], (await k.intakes(got["doc_id"]))[0]["object_version_id"])
        assert (await k.record())["state"] == "open" and len((await k.record())["left_ids"]) == 1
        assert await k.purge() == (0, 1, 0) and (await k.record())["state"] == "done"
    scene(go)


def test_a_scanned_original_is_read_like_any_other(scene, monkeypatch):
    """읽는 서버가 없거나 멈추면 값이 있는지 몰라 남기고, 읽히면 지움. 그림에서 읽은 글은 틀릴 수 있어 건수로 알림."""
    async def go(k: Scene):
        got = await k.s.accepted("규정.pdf", pdf(("", (595, 842), [])), "admin")
        await k.s.run()
        version = (await k.intakes(got["doc_id"]))[0]["object_version_id"]
        await k.leaves()
        assert await k.purge() == (0, 0, 0) and k.original(got["doc_id"], version)
        with reading_server() as reader:
            monkeypatch.setenv("TEXT_READING_ORIGIN", reader.url)
            reader.status = 500
            assert await k.purge() == (1, 0, 1) and k.original(got["doc_id"], version)
            assert len((await k.record())["left_ids"]) == 1
            reader.status = 200
            reader.says(f"담당은 {EMAIL} 이다.", top=600)
            assert await k.purge() == (0, 1, 0) and k.original(got["doc_id"], version) is None
    scene(go)


# --- 권한 -----------------------------------------------------------------------------------------------------
def test_only_the_pipeline_account_sees_the_record_and_the_password_stays_unreadable(scene):
    async def go(k: Scene):
        await k.leaves()
        assert await k.purge() == (0, 0, 0)
        for role in ("rag_app", "rag_batch"):
            async with k.owner.transaction():
                await k.owner.execute(f"SET LOCAL ROLE {role}")
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with k.owner.transaction():
                        await k.owner.fetch("SELECT * FROM offboarding_purge")
        async with k.s.pipe_pool.acquire() as conn:
            for refused in ("SELECT password_hash FROM user_account", "DELETE FROM offboarding_purge", "UPDATE document_intake SET file_hash = ''",
                            "UPDATE document_version SET raw_markdown = ''"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.fetch(refused)
        await k.owner.execute("REVOKE SELECT (email) ON user_account FROM rag_pipeline")
        assert (await k.purge())[0] == 2
    scene(go)


def test_an_imported_document_is_purged_like_any_other(scene, tmp_path, monkeypatch):
    """이관한 문서의 접수도 문서 번호로 찾으므로 원본까지 지워짐."""
    async def go(k):
        (tmp_path / "문의.md").write_text(f"# 배포 안내\n\n## 제1조 (문의)\n{EMAIL}으로 보낸다.\n", encoding="utf-8")
        await k.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('auto_classify', $1::jsonb)", DEFAULTS["auto_classify"].model_dump_json())
        monkeypatch.setenv("DATABASE_URL", k.s.pipe_pool._connect_args[0])
        monkeypatch.setenv("S3_ENDPOINT_URL", k.s.s3.meta.endpoint_url)
        assert await batch_import.main([str(tmp_path), "--share", "자료실", "--by", str(ADMIN_UID), "--apply"]) == 0
        await k.s.run()
        [intake] = await k.owner.fetch("SELECT * FROM document_intake")
        doc_id, version = intake["doc_lineage_key"], intake["object_version_id"]
        assert intake["via"] == "batch_import" and EMAIL.encode() in k.original(doc_id, version)
        await k.leaves()
        await k.setting()
        assert await k.purge() == (0, 1, 0)
        assert k.original(doc_id, version) is None and (await k.intakes(doc_id))[0]["original_gone_at"] is not None
    scene(go)


def test_reactivation_during_embedding_keeps_document_archive_and_original(scene, monkeypatch):
    """임베딩 대기 중 두 번째 연결로 계정을 되살리면 문서 · 보관본 · 원본이 모두 남고 삭제 표시와 완료 기록이 없으며, 정상 퇴사자 폐기는 유지됨."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} 재안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.publish("IT-FIN-704", "## 제1조 (문의)\nother@example.com E09999\n")
        await k.leaves()
        await k.person(OTHER, email="other@example.com", number="E09999", login="leaver02")
        await k.account_event(40, user=OTHER)

        from rag_pipeline.offboarding import embedding
        loop, real, fired = asyncio.get_running_loop(), embedding.Embedding.__call__, []

        async def reactivate_mid_embed(self, texts):
            if not fired:
                fired.append(1)

                async def wake():
                    res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/reactivate", json={"access_end_date": None, "reason": "복직"}, headers={"x-actor": "company_admin"})
                    assert res.status_code == 200, res.text

                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(wake(), loop))
            return await real(self, texts)

        with monkeypatch.context() as patched:
            patched.setattr(embedding.Embedding, "__call__", reactivate_mid_embed)
            assert await k.purge() == (1, 0, 1)

        assert fired == [1]
        # 되살아난 사람의 문서 · 보관본 · 원본이 모두 그대로이고 삭제 표시와 완료 기록이 없음
        assert EMAIL in (await k.current("IT-FIN-701"))["raw_markdown"]
        assert await k.owner.fetchval("SELECT count(*) FROM document_version WHERE doc_id = 'IT-FIN-701' AND pii_purged_at IS NOT NULL") == 0
        assert len(list(k.archives.versions(f"content/{old['version_id']}.json"))) == 1
        for intake in await k.intakes("IT-FIN-701"):
            assert k.original("IT-FIN-701", intake["object_version_id"]) is not None and intake["original_gone_at"] is None
        rec = await k.record(LEAVER)
        assert rec["state"] != "done" and rec["first_done_at"] is None and rec["removed_originals"] == []
        assert await k.owner.fetchval("SELECT count(*) FROM doc_lineage_event WHERE doc_id = 'IT-FIN-701' AND stage = 'redacted'") == 0

        # 다음 실행에서 되살아난 사람은 제외되고 정상 퇴사자(OTHER)는 그대로 폐기됨
        assert await k.purge() == (0, 1, 0)
        assert EMAIL in (await k.current("IT-FIN-701"))["raw_markdown"]
        assert (await k.record(LEAVER))["state"] == "reactivated"
        assert "other@example.com" not in (await k.current("IT-FIN-704"))["raw_markdown"]
        assert (await k.record(OTHER))["state"] == "done"
    scene(go)


def test_reactivation_before_external_delete_keeps_archive_and_original(scene, monkeypatch):
    """DB 가리기 뒤 보관본 · 원본 삭제 직전에 계정이 되살아나면 외부 저장소를 지우지 않고 중단함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n개정 안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.leaves()

        from rag_pipeline.offboarding import places
        loop, real_redact, fired = asyncio.get_running_loop(), places.redact_in_database, []

        async def redact_then_reactivate(conn, item, how):
            await real_redact(conn, item, how)
            if not fired:
                fired.append(1)

                async def wake():
                    res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/reactivate", json={"access_end_date": None, "reason": "복직"}, headers={"x-actor": "company_admin"})
                    assert res.status_code == 200, res.text

                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(wake(), loop))

        with monkeypatch.context() as patched:
            patched.setattr(places, "redact_in_database", redact_then_reactivate)
            assert await k.purge() == (1, 0, 1)

        assert fired == [1]
        assert len(list(k.archives.versions(f"content/{old['version_id']}.json"))) == 1
        intakes = await k.intakes("IT-FIN-701")
        assert k.original("IT-FIN-701", intakes[0]["object_version_id"]) is not None
        assert intakes[0]["original_gone_at"] is None
        assert (await k.record(LEAVER))["removed_originals"] == []
    scene(go)


def test_reactivation_is_blocked_during_external_delete_and_reconciles_marks_on_restart(scene, monkeypatch):
    """보관본 · 원본 삭제 직전에 멈춰 두 번째 연결로 복직을 시도하면 409 PURGE_IN_PROGRESS 로 막혀 복직 성공 뒤 뒤늦은 삭제가 없고,
    중단 뒤 복직 · 재시작 시 DB 삭제 표시와 실제 저장소 보존 여부가 일치함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n개정 안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.leaves()

        from rag_pipeline.storage import ArchiveStore, OriginalStore
        loop = asyncio.get_running_loop()
        real_archive_remove, real_original_remove = ArchiveStore.remove, OriginalStore.remove
        archive_blocked, original_blocked = [], []

        async def try_reactivate():
            res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/reactivate", json={"access_end_date": None, "reason": "복직"}, headers={"x-actor": "company_admin"})
            return res.status_code, res.json().get("error", {}).get("detail", {}).get("reason")

        def pause_archive_remove(self, version_id):
            status, reason = asyncio.run_coroutine_threadsafe(try_reactivate(), loop).result(timeout=10)
            archive_blocked.append((status, reason))
            return real_archive_remove(self, version_id)

        def pause_and_abort_original_remove(self, lineage, version_id, remover):
            status, reason = asyncio.run_coroutine_threadsafe(try_reactivate(), loop).result(timeout=10)
            original_blocked.append((status, reason))
            raise StorageTransientError("simulated stop before original delete")

        with monkeypatch.context() as patched:
            patched.setattr(ArchiveStore, "remove", pause_archive_remove)
            patched.setattr(OriginalStore, "remove", pause_and_abort_original_remove)
            assert await k.purge() == (1, 0, 1)

        # 1. 보관본 · 원본 삭제 진행 중 복직 시도는 모두 409 PURGE_IN_PROGRESS 로 거부됨
        assert archive_blocked == [(409, "PURGE_IN_PROGRESS")]
        assert original_blocked == [(409, "PURGE_IN_PROGRESS")]
        # 원본 삭제가 중단되어 파일은 실제 저장소에 남아 있음
        intake = (await k.intakes("IT-FIN-701"))[0]
        assert k.original("IT-FIN-701", intake["object_version_id"]) is not None
        assert intake["original_gone_at"] is not None

        # 2. 삭제 작업이 멈추고 잠금이 풀린 뒤 복직 성공 → 재시작 시 실제 저장소와 대조해 표시를 되돌림
        assert await try_reactivate() == (200, None)
        assert await k.purge() == (0, 0, 0)
        reconciled = (await k.intakes("IT-FIN-701"))[0]
        assert k.original("IT-FIN-701", reconciled["object_version_id"]) is not None
        assert reconciled["original_gone_at"] is None
        rec = await k.record(LEAVER)
        assert rec["state"] == "reactivated" and rec["removed_originals"] == []
        # 복직 이후 뒤늦은 삭제가 일어나지 않음
        assert real_original_remove is OriginalStore.remove
    scene(go)


@pytest.mark.parametrize("target", ["archive", "original", "original_failed"])
def test_cancelling_purge_during_external_delete_holds_lock_until_thread_finishes(scene, monkeypatch, target):
    """보관본 · 원본 삭제 중 대기 작업이 취소돼도 스레드가 끝날 때까지 잠금을 유지해 복직을 409 로 막고,
    종료 후에는 실제 저장소와 DB 표시가 일치하며 복직 후 추가 삭제는 0건."""
    import threading
    from datetime import time as clock_time
    from rag_pipeline.jobs import Tally
    from rag_pipeline.jobs.offboarding import NIGHTLY_AT, purge_offboarded
    from rag_pipeline.storage import ArchiveStore, OriginalStore

    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n개정 안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.leaves()

        entered, release = threading.Event(), threading.Event()
        reactivated = False
        late_deletes = 0
        real_archive_remove, real_original_remove = ArchiveStore.remove, OriginalStore.remove

        def hooked_archive(self, version_id):
            nonlocal late_deletes
            if target == "archive":
                entered.set()
                assert release.wait(timeout=10)
            if reactivated:
                late_deletes += 1
            return real_archive_remove(self, version_id)

        def hooked_original(self, lineage, version_id, remover):
            nonlocal late_deletes
            if target in ("original", "original_failed"):
                entered.set()
                assert release.wait(timeout=10)
            if reactivated:
                late_deletes += 1
            if target == "original_failed":
                raise StorageTransientError("simulated cancel+failure")
            return real_original_remove(self, lineage, version_id, remover)

        async def try_reactivate():
            res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/reactivate", json={"access_end_date": None, "reason": "복직"}, headers={"x-actor": "company_admin"})
            return res.status_code, res.json().get("error", {}).get("detail", {}).get("reason")

        with monkeypatch.context() as patched:
            patched.setattr(ArchiveStore, "remove", hooked_archive)
            patched.setattr(OriginalStore, "remove", hooked_original)
            monkeypatch.setenv("DATABASE_URL", k.s.pipe_pool._connect_args[0])
            conn = await asyncpg.connect(k.s.pipe_pool._connect_args[0])
            try:
                opts = {"since": None, "account": None, "by": None, "nightly_at": NIGHTLY_AT, "dry_run": False}
                purge_task = asyncio.create_task(purge_offboarded(conn, Tally(), **opts))
                async with asyncio.timeout(10):
                    while not entered.is_set():
                        assert not purge_task.done()
                        await asyncio.sleep(0.01)

                # 대기 작업 취소: 스레드가 아직 도는 동안 잠금이 풀리지 않고 복직은 409
                purge_task.cancel()
                await asyncio.sleep(0.05)
                assert not purge_task.done()
                assert await try_reactivate() == (409, "PURGE_IN_PROGRESS")

                # 스레드 종료 허용 → 취소 완료 및 잠금 해제 → 복직 성공
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await purge_task
            finally:
                await conn.close()

        assert await try_reactivate() == (200, None)
        reactivated = True
        assert late_deletes == 0

        intake = (await k.intakes("IT-FIN-701"))[0]
        if target == "archive":
            assert list(k.archives.versions(f"content/{old['version_id']}.json")) == []
            assert await k.owner.fetchval("SELECT chunk_archive_uri FROM document_version WHERE version_id = $1", old["version_id"]) is None
            assert k.original("IT-FIN-701", intake["object_version_id"]) is not None and intake["original_gone_at"] is None
        elif target == "original":
            assert k.original("IT-FIN-701", intake["object_version_id"]) is None
            assert intake["original_gone_at"] is not None
            assert (await k.record(LEAVER))["removed_originals"] == [intake["intake_id"]]
        else:
            assert k.original("IT-FIN-701", intake["object_version_id"]) is not None
            assert intake["original_gone_at"] is None
            assert (await k.record(LEAVER))["removed_originals"] == []
    scene(go)


def test_managed_accounts_unlock_is_blocked_during_manual_purge_and_works_normally_after(scene, monkeypatch):
    """선택형 LOCAL 관리의 lock → 수동 폐기 지정 → 삭제 대기 중 unlock 거부(EnrollmentBlocked) → 삭제 종료 후 정상 unlock 회귀."""
    import threading
    from datetime import date
    from types import SimpleNamespace
    from uuid import uuid4
    from rag_api.auth import managed_accounts
    from rag_api.auth.reviewed_enrollment import EnrollmentBlocked
    from rag_pipeline.storage import OriginalStore

    async def go(k: Scene):
        await k.owner.execute("""
            CREATE SCHEMA IF NOT EXISTS upmutok_accounts;
            CREATE TABLE IF NOT EXISTS upmutok_accounts.current_personnel (
                company uuid NOT NULL, recipient uuid PRIMARY KEY, version uuid NOT NULL,
                login text NOT NULL, name text NOT NULL, employee text NOT NULL,
                department text NOT NULL, position text NOT NULL, manager uuid,
                hire_date date NOT NULL, role text NOT NULL, active boolean NOT NULL
            );
            CREATE TABLE IF NOT EXISTS upmutok_accounts.account_lock (
                user_id uuid PRIMARY KEY REFERENCES public.user_account(user_id),
                locked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                actor uuid NOT NULL REFERENCES public.user_account(user_id)
            );
        """)
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        await k.enabled()
        await k.person(status="active")
        await k.owner.execute("UPDATE user_account SET auth_provider = 'local' WHERE user_id = $1", LEAVER)
        company = uuid4()
        await k.owner.execute(
            "INSERT INTO upmutok_accounts.current_personnel VALUES ($1,$2,$3,'leaver01','가상',$4,'FIN','사원',NULL,$5,'employee',true)",
            company, LEAVER, uuid4(), NUMBER, date(2026, 1, 1),
        )
        admin_uid = await k.owner.fetchval("SELECT user_id FROM user_account WHERE role = 'admin' LIMIT 1")
        ctl, actor = SimpleNamespace(company=company), {"user_id": admin_uid, "role": "admin"}

        # 1. 일시 잠금(lock) → inactive
        async with k.owner.transaction():
            assert await managed_accounts.transition(k.owner, ctl, actor, LEAVER, "lock") == {"status": "locked"}
        assert await k.owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", LEAVER) == "inactive"

        # 2. 수동 폐기(--account) 실행 중 원본 삭제 직전 멈춤 → 두 번째 연결의 unlock 은 EnrollmentBlocked 로 거부
        entered, release = threading.Event(), threading.Event()
        real_remove = OriginalStore.remove

        def pause_remove(self, lineage, version_id, remover):
            entered.set()
            assert release.wait(timeout=10)
            return real_remove(self, lineage, version_id, remover)

        with monkeypatch.context() as patched:
            patched.setattr(OriginalStore, "remove", pause_remove)
            pick_task = asyncio.create_task(k.pick(LEAVER))
            async with asyncio.timeout(10):
                while not entered.is_set():
                    assert not pick_task.done()
                    await asyncio.sleep(0.01)

            conn2 = await asyncpg.connect(k.owner._addr and k.s.pipe_pool._connect_args[0].replace("rag_pipeline", "postgres"))
            try:
                with pytest.raises(EnrollmentBlocked):
                    async with conn2.transaction():
                        await managed_accounts.transition(conn2, ctl, actor, LEAVER, "unlock")
                assert await conn2.fetchval("SELECT status FROM user_account WHERE user_id = $1", LEAVER) == "inactive"
            finally:
                await conn2.close()

            release.set()
            assert await pick_task == (0, 1, 0)

        # 3. 삭제가 끝나 잠금이 풀린 뒤에는 정상 unlock 회귀 통과
        async with k.owner.transaction():
            assert await managed_accounts.transition(k.owner, ctl, actor, LEAVER, "unlock") == {"status": "active"}
        assert await k.owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", LEAVER) == "active"
        assert not await k.owner.fetchval("SELECT EXISTS (SELECT FROM upmutok_accounts.account_lock WHERE user_id = $1)", LEAVER)
        assert await k.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE target_user_id = $1 AND action = 'reactivate' AND detail_json->>'event' = 'unlock'", LEAVER) == 1
    scene(go)


def test_cause_correction_during_external_delete_is_blocked_and_same_cause_stays_idempotent(scene, monkeypatch):
    """보관본 · 원본 삭제 중 비활성 계정의 까닭 변경은 409 PURGE_IN_PROGRESS 로 막히고 감사가 남지 않으며, 같은 까닭 재요청은 200 멱등을 유지함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n개정 안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.person()
        await k.account_event(40, reason="resigned")
        await k.enabled()
        before_audits = await k.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE target_user_id = $1 AND action = 'deactivate'", LEAVER)

        from rag_pipeline.storage import ArchiveStore, OriginalStore
        loop = asyncio.get_running_loop()
        real_archive_remove, real_original_remove = ArchiveStore.remove, OriginalStore.remove
        archive_change, archive_same, original_change, original_same = [], [], [], []

        async def post_cause(cause: str, note: str):
            res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/deactivate", json={"cause": cause, "reason": note}, headers={"x-actor": "company_admin"})
            return res.status_code, res.json().get("error", {}).get("detail", {}).get("reason")

        def hooked_archive(self, version_id):
            archive_change.append(asyncio.run_coroutine_threadsafe(post_cause("on_leave", "휴직 정정"), loop).result(timeout=10))
            archive_same.append(asyncio.run_coroutine_threadsafe(post_cause("resigned", "재확인"), loop).result(timeout=10))
            return real_archive_remove(self, version_id)

        def hooked_original(self, lineage, version_id, remover):
            original_change.append(asyncio.run_coroutine_threadsafe(post_cause("on_leave", "휴직 정정"), loop).result(timeout=10))
            original_same.append(asyncio.run_coroutine_threadsafe(post_cause("resigned", "재확인"), loop).result(timeout=10))
            return real_original_remove(self, lineage, version_id, remover)

        with monkeypatch.context() as patched:
            patched.setattr(ArchiveStore, "remove", hooked_archive)
            patched.setattr(OriginalStore, "remove", hooked_original)
            assert await k.purge() == (0, 1, 0)

        assert archive_change == [(409, "PURGE_IN_PROGRESS")]
        assert original_change == [(409, "PURGE_IN_PROGRESS")]
        assert archive_same == [(200, None)]
        assert original_same == [(200, None)]
        assert await k.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE target_user_id = $1 AND action = 'deactivate'", LEAVER) == before_audits
        assert await k.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE target_user_id = $1 AND action = 'deactivate' AND detail_json->>'reason' = 'on_leave'", LEAVER) == 0
    scene(go)


def test_cause_correction_before_external_delete_keeps_archive_and_original(scene, monkeypatch):
    """DB 가리기 뒤 보관본 · 원본 삭제 직전에 퇴사 까닭을 휴직으로 고치면 외부 저장소를 지우지 않고 중단함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        old = await k.current("IT-FIN-701")
        await k.publish("IT-FIN-701", "## 제1조 (문의)\n개정 안내\n", mode="new_version")
        await k.keep_archive(old["version_id"])
        await k.person()
        await k.account_event(40, reason="resigned")
        await k.enabled()

        from rag_pipeline.offboarding import places
        from rag_pipeline.storage import ArchiveStore, OriginalStore
        loop, real_redact, fired = asyncio.get_running_loop(), places.redact_in_database, []
        real_archive_remove, real_original_remove = ArchiveStore.remove, OriginalStore.remove
        archive_calls, original_calls = 0, 0

        async def redact_then_correct(conn, item, how):
            await real_redact(conn, item, how)
            if not fired:
                fired.append(1)

                async def correct():
                    res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/deactivate", json={"cause": "on_leave", "reason": "휴직 정정"}, headers={"x-actor": "company_admin"})
                    assert res.status_code == 200, res.text

                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(correct(), loop))

        def count_archive(self, version_id):
            nonlocal archive_calls
            archive_calls += 1
            return real_archive_remove(self, version_id)

        def count_original(self, lineage, version_id, remover):
            nonlocal original_calls
            original_calls += 1
            return real_original_remove(self, lineage, version_id, remover)

        with monkeypatch.context() as patched:
            patched.setattr(places, "redact_in_database", redact_then_correct)
            patched.setattr(ArchiveStore, "remove", count_archive)
            patched.setattr(OriginalStore, "remove", count_original)
            assert await k.purge() == (1, 0, 1)

        assert fired == [1]
        assert archive_calls == 0 and original_calls == 0
        assert len(list(k.archives.versions(f"content/{old['version_id']}.json"))) == 1
        intakes = await k.intakes("IT-FIN-701")
        assert k.original("IT-FIN-701", intakes[0]["object_version_id"]) is not None
        assert intakes[0]["original_gone_at"] is None
        assert (await k.record(LEAVER))["removed_originals"] == []
    scene(go)


def test_cause_correction_after_failed_original_delete_reconciles_solo_and_preserves_shared_mark(scene, monkeypatch):
    """원본 삭제 직전 실패 뒤 비활성 계정을 휴직으로 정정하면 재시작 · 반복 실행에서 단독 원본 표시는 복구하고 공유 원본의 다른 대상 표시는 유지함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-701", f"## 제1조 (문의)\n{EMAIL} {NUMBER}\n")
        await k.publish("IT-FIN-704", f"## 제1조 (문의)\n{EMAIL} other@example.com\n")
        await k.person()
        await k.account_event(40, reason="resigned")
        await k.person(OTHER, email="other@example.com", number="E09999", login="leaver02")
        await k.account_event(40, user=OTHER, reason="resigned")
        await k.enabled()

        from rag_pipeline.storage import OriginalStore

        def abort_original_remove(self, lineage, version_id, remover):
            raise StorageTransientError("simulated stop before original delete")

        with monkeypatch.context() as patched:
            patched.setattr(OriginalStore, "remove", abort_original_remove)
            assert await k.purge() == (1, 0, 2)

        solo = (await k.intakes("IT-FIN-701"))[0]
        shared = (await k.intakes("IT-FIN-704"))[0]
        assert k.original("IT-FIN-701", solo["object_version_id"]) is not None and solo["original_gone_at"] is not None
        assert k.original("IT-FIN-704", shared["object_version_id"]) is not None and shared["original_gone_at"] is not None
        assert set((await k.record(LEAVER))["removed_originals"]) == {solo["intake_id"], shared["intake_id"]}
        assert (await k.record(OTHER))["removed_originals"] == [shared["intake_id"]]

        # LEAVER 만 휴직으로 정정(계정은 여전히 inactive)하고, OTHER 는 대기 기간 안으로 두어 공유 원본을 바로 지우지 않게 함
        res = await k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/deactivate", json={"cause": "on_leave", "reason": "휴직 정정"}, headers={"x-actor": "company_admin"})
        assert res.status_code == 200, res.text
        assert await k.owner.fetchval("SELECT status FROM user_account WHERE user_id = $1", LEAVER) == "inactive"
        await k.account_event(5, user=OTHER, reason="resigned")

        delete_calls = 0
        real_original_remove = OriginalStore.remove

        def count_original_remove(self, lineage, version_id, remover):
            nonlocal delete_calls
            delete_calls += 1
            return real_original_remove(self, lineage, version_id, remover)

        with monkeypatch.context() as patched:
            patched.setattr(OriginalStore, "remove", count_original_remove)
            assert await k.purge() == (0, 0, 0)
            solo_after = (await k.intakes("IT-FIN-701"))[0]
            shared_after = (await k.intakes("IT-FIN-704"))[0]
            assert k.original("IT-FIN-701", solo_after["object_version_id"]) is not None and solo_after["original_gone_at"] is None
            assert (await k.record(LEAVER))["removed_originals"] == []
            assert (await k.record(LEAVER))["state"] == "reactivated"
            assert k.original("IT-FIN-704", shared_after["object_version_id"]) is not None and shared_after["original_gone_at"] is not None
            assert (await k.record(OTHER))["removed_originals"] == [shared["intake_id"]]

            # 반복 실행에서도 재삭제 없이 동일 상태를 유지함
            assert await k.purge() == (0, 0, 0)
            assert delete_calls == 0
            assert k.original("IT-FIN-701", solo_after["object_version_id"]) is not None
            assert (await k.intakes("IT-FIN-701"))[0]["original_gone_at"] is None
            assert (await k.intakes("IT-FIN-704"))[0]["original_gone_at"] is not None
            assert (await k.record(OTHER))["removed_originals"] == [shared["intake_id"]]
    scene(go)

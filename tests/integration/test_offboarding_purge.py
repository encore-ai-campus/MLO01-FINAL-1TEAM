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
            patched.setattr(offboarding, "time_left", lambda *args: -1.0)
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
                    k.s.admin.post(f"/admin/v1/accounts/{LEAVER}/deactivate", json={"cause": to}, headers={"x-actor": "admin"}), loop))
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

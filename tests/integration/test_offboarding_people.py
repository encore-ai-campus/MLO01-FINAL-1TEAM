"""퇴사자 폐기의 재검토(2026-12-27)가 찾은 실패 보기: 멈춘 사람의 원본, 모르는 이메일, 쌓인 문서 수, 멈출 시각, 누가 짚었는지. 사람과 값은 모두 지어낸 것."""
import asyncio
import hashlib
import json
from uuid import UUID

import pytest
from offboarding_common import BY, EMAIL, LEAVER, LEFT, Scene
from test_offboarding_purge import CLEAN, WORD, _Db, job_logs, scene, tokenizer  # noqa: F401
from test_offboarding_review import A, ASK, B, removed, state, untouched

from rag_pipeline.jobs import job_lock, offboarding
from rag_pipeline.reservation_locks import RECONCILE_LOCK
from rag_pipeline.offboarding.places import CannotPurge, Places
from rag_pipeline.storage import OriginalStore, S3Storage, StorageAccessError, StorageTransientError
from rag_pipeline.store_gone import MoveError
from rag_pipeline.store_move import check_recent_originals

__all__ = ["job_logs", "scene", "tokenizer"]
TEL = f"## 제1조 (담당)\nTel. {EMAIL} 이다.\n"
PICKED = "SELECT actor_user_id, target_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action = 'offboarding_purge' ORDER BY created_at"


def events(caplog, name: str) -> list:
    return [record for record in caplog.records if getattr(record, "event", "") == name]


async def original_is_there(k: Scene, doc_id: str) -> bool:
    return k.original(doc_id, (await k.intakes(doc_id))[0]["object_version_id"]) is not None


# --- 멈춘 사람 -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["reason_taken_back", "came_back"])
@pytest.mark.parametrize("shared", [False, True], ids=["his_document", "a_document_of_both"])
def test_what_is_left_of_a_stopped_person_is_not_removed_by_the_night_of_another(scene, caplog, how, shared):
    """DB 의 글이 이미 가려졌으면 원본이 마지막 사본."""
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK + ("문의: lee@example.com\n" if shared else ""))
        await k.enabled()
        await k.person()
        await k.account_event(40, reason="휴직")
        await k.setting(reasons=[LEFT, "휴직"])
        keep, k.remover = k.remover, None  # 글은 가렸는데 원본은 지우지 못한 밤
        assert await k.purge() == (1, 0, 1) and await original_is_there(k, "IT-FIN-801")
        k.remover = keep
        if how == "came_back":
            await k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER)
        else:
            await k.setting()
        await k.person(A, email="lee@example.com", number="E77777", login="lee00001")
        await k.account_event(31, user=A)
        for _ in range(2):  # 밤마다 알림
            caplog.clear()
            assert await k.purge() == (0, 0, 0)
            assert await original_is_there(k, "IT-FIN-801") and await state(k) == ("reactivated" if how == "came_back" else "stopped")
            [notice] = events(caplog, "offboarding.paused")
            assert notice.args[0] == 1 and "IT-FIN-801" in notice.getMessage()
            assert await state(k, A) == ("open" if shared else "done")
        await k.owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", LEAVER)
        await k.account_event(31, reason="휴직")
        await k.setting(reasons=[LEFT, "휴직"], wait_days=0)
        assert await k.purge() == (0, 1, 0) and await removed(k, "IT-FIN-801")
        assert await state(k) == await state(k, A) == "done"
    scene(go)


# --- 모르는 이메일 ----------------------------------------------------------------------------------------------
def test_an_address_that_may_be_of_another_person_keeps_the_account_open_until_it_is_checked(scene, caplog):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", f"{ASK}\n## 제2조 (담당)\nTel. {EMAIL} 이다.\n")  # 확실한 것과 함께
        await k.publish("IT-FIN-802", TEL)
        await k.leaves()
        await k.owner.execute("UPDATE document_version SET created_at = created_at - interval '9 days'")
        for night in range(3):
            caplog.clear()
            assert await k.purge() == (0, int(night == 0), 0) and await state(k) == "open" and (await k.record())["first_done_at"] is None
            assert events(caplog, "offboarding.unsure_total")[0].args == (2,) and len(events(caplog, "offboarding.unsure")) == 2
            assert await original_is_there(k, "IT-FIN-802") and not await original_is_there(k, "IT-FIN-801")
            assert EMAIL in (await k.current("IT-FIN-801"))["raw_markdown"] and EMAIL in (await k.current("IT-FIN-802"))["raw_markdown"]
        for doc_id in ("IT-FIN-801", "IT-FIN-802"):
            await k.owner.execute(k.guide("넘기기", raw_id=(await k.current(doc_id))["version_id"]))
        caplog.clear()
        assert await k.purge() == (0, 0, 0) and await state(k) == "done" and not events(caplog, "offboarding.unsure")
        await k.person(A, email="m@example.com", number="E77777", login="lee00001")  # 새 사람의 바퀴도 넘긴 것을 다시 알리지 않음
        await k.account_event(31, user=A)
        assert await k.purge() == (0, 0, 0) and await state(k) == await state(k, A) == "done"
    scene(go)


# --- 쌓인 문서 수 -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("hand", [False, True], ids=["nightly", "by_hand"])
def test_a_closed_mailbox_that_goes_on_being_used_is_stopped(scene, hand):
    async def go(k: Scene):
        await k.setting(max_documents=2)
        for n in (1, 2, 3)[:3 if hand else 2]:
            await k.publish(f"IT-FIN-80{n}", ASK)
        await k.leaves()
        first = await (k.pick(LEAVER) if hand else k.purge())
        assert first == (0, 3 if hand else 2, 0)
        for n in (4, 5):
            await k.publish(f"IT-FIN-80{n}", ASK)
        if hand:  # 짚은 뒤에 생긴 것은 0 부터 셈
            assert await k.purge() == (0, 2, 0)
            await k.publish("IT-FIN-806", ASK)
        last = 6 if hand else 5
        assert await k.purge() == (0, 0, 0) and await state(k) == "too_many" and await untouched(k, f"IT-FIN-80{last}")
        assert await k.pick(LEAVER) == (0, 1 if hand else 2, 0) and await removed(k, f"IT-FIN-80{last}") and await state(k) == "done"
    scene(go)


def test_documents_with_the_value_only_in_the_original_count_when_they_are_removed(scene, caplog):
    async def go(k: Scene):
        await k.setting(max_documents=2)
        for n in (1, 2, 3):
            await k.publish(f"IT-FIN-80{n}", f"<!-- {EMAIL} -->\n## 제1조 (기한)\n14일 안에 한다.\n")
        await k.leaves()
        assert await k.purge() == (0, 2, 0) and await original_is_there(k, "IT-FIN-803") and await state(k) == "open"
        assert [r.code for r in events(caplog, "offboarding.left")] == ["HELD:TOO_MANY"]
        assert await k.pick(LEAVER) == (0, 1, 0) and await state(k) == "done"
    scene(go)


# --- 멈출 시각 -------------------------------------------------------------------------------------------------
def test_counting_is_inside_the_time_limit(scene, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.leaves()
        real = offboarding.count_documents

        async def slow(*args):
            await asyncio.sleep(0.6)
            return await real(*args)
        with monkeypatch.context() as patched:
            patched.setattr(offboarding, "count_documents", slow)
            patched.setattr(offboarding, "time_left", lambda *args: 0.5)
            assert await k.purge() == (1, 0, 1) and await untouched(k, "IT-FIN-801")
        assert await k.purge() == (0, 1, 0)
    scene(go)


# --- 증분 앞의 DB ----------------------------------------------------------------------------------------------
def test_the_worker_starts_before_the_increment(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", CLEAN)
        await k.owner.execute("ALTER TABLE document_intake DROP COLUMN original_gone_at")
        await check_recent_originals(k.s.pipe_pool, OriginalStore(k.originals), timeout_s=10)
    scene(go)


# --- 누가 짚었는지 ----------------------------------------------------------------------------------------------
def test_who_picked_an_account_is_written_before_anything_is_removed(scene, capsys, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.enabled()
        await k.person()
        await k.person(A, email="lee@example.com", number="E77777", login="lee00001")
        await k.person(B, email="park@example.com", number="E88888", login="park0001")
        for by in ((), ("--by", str(A)), ("--by", str(UUID(int=1)))):  # 적지 않음 · 막힌 계정 · 없는 계정
            assert await k.purge("--account", str(LEAVER), *by) == (2, 0, 0)
        assert await k.pick(LEAVER, "--dry-run") == (0, 1, 0)
        assert await k.owner.fetch(PICKED) == [] and await untouched(k, "IT-FIN-801")
        with monkeypatch.context() as patched:
            async def refuse(*args):
                raise RuntimeError("no audit")
            patched.setattr(offboarding.audit, "record", refuse)
            assert (await k.pick(LEAVER))[0] == 1
        assert await untouched(k, "IT-FIN-801") and await k.record() is None

        monkeypatch.setenv("DATABASE_URL", _Db(k.s).dsn("rag_pipeline"))
        from rag_pipeline.jobs import __main__ as jobs
        capsys.readouterr()
        assert await asyncio.to_thread(jobs.main, ["purge_offboarded", "--account", str(LEAVER), "--account", str(A), "--by", str(BY)]) == 0
        out = capsys.readouterr()
        assert not [w for w in (LEAVER, A, BY) if str(w) in out.out + out.err]
        got = {row["target_user_id"]: (row["actor_user_id"], json.loads(row["detail"])) for row in await k.owner.fetch(PICKED)}
        assert got == {LEAVER: (BY, {"via": "cli", "documents": 1}), A: (BY, {"via": "cli", "documents": 0})}  # 지울 것이 없어도 남음
        assert await k.purge() == (0, 0, 0) and len(await k.owner.fetch(PICKED)) == 2  # 밤 작업은 남기지 않음
    scene(go)


# --- 운영 글의 SQL ---------------------------------------------------------------------------------------------
def test_the_guide_undoes_a_wrong_pick_and_passes_a_lost_original(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", CLEAN)
        await k.enabled()
        await k.person()
        lost = (await k.intakes("IT-FIN-801"))[0]
        k.s.s3.delete_object(Bucket=k.s.raw, Key="IT-FIN-801.md", VersionId=lost["object_version_id"])
        assert await k.pick(LEAVER) == (1, 0, 1) and await state(k) == "open"
        await k.gone("IT-FIN-801")
        assert await k.purge() == (0, 0, 0) and await state(k) == "done"
        await k.owner.execute(k.guide("무르기", user_id=LEAVER))
        await k.publish("IT-FIN-802", ASK)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-802") and await state(k) == "reactivated"
    scene(go)


# --- 저장소에 없다고 적은 원본 ---------------------------------------------------------------------------------------
def test_a_person_with_a_lost_original_is_finished(scene, caplog):
    """잃은 원본은 지울 것이 없는 것. DB 의 글은 가리고, 이력에 원본을 지웠다고 적지 않음."""
    async def go(k: Scene):
        async def lose(doc_id: str) -> None:
            k.s.s3.delete_object(Bucket=k.s.raw, Key=f"{doc_id}.md", VersionId=(await k.intakes(doc_id))[0]["object_version_id"])
        await k.publish("IT-FIN-802", CLEAN)
        await lose("IT-FIN-802")
        await k.leaves()
        assert await k.purge() == (1, 0, 1) and await state(k) == "open"  # 적기 앞에는 끝난 것으로 보지 않음
        await k.publish("IT-FIN-801", ASK)
        await lose("IT-FIN-801")
        await k.gone("IT-FIN-801", "IT-FIN-802")
        assert await k.purge() == (0, 1, 0) and await state(k) == "done" and EMAIL not in (await k.current("IT-FIN-801"))["raw_markdown"]
        told = await k.owner.fetch("SELECT doc_id, metrics_json->>'original' AS original FROM doc_lineage_event WHERE stage = 'redacted'")
        assert [tuple(row) for row in told] == [("IT-FIN-801", "false")] and (await k.record())["removed_originals"] == []
        assert events(caplog, "offboarding.gone")[-1].args == (2,)
        await k.publish("IT-FIN-801", "## 제1조 (문의)\n총무팀에 묻는다.\n", mode="new_version")
        assert "총무팀" in (await k.current("IT-FIN-801"))["raw_markdown"]
    scene(go)


@pytest.mark.parametrize("stopped", [False, True], ids=["going_on", "stopped_meanwhile"])
@pytest.mark.parametrize("what", ["purged_intake_without_a_version", "lost_with_the_value_only_in_it"])
def test_an_original_that_comes_back_is_looked_at_again(scene, what, stopped):
    """`gone --found` 는 폐기한 판의 원본을 거절함. 잃은 줄 알았던 것은 글에 없던 값이 있을 수 있어 다음 폐기가 다시 읽음."""
    async def go(k: Scene):
        if what == "purged_intake_without_a_version":
            doc_id = (await k.s.accepted("규정.docx", WORD, "admin"))["doc_id"]
            await k.s.run()
            await k.owner.execute("UPDATE document_version SET version_status = 'rejected' WHERE doc_id = $1", doc_id)
            await k.s.accepted("규정.docx", WORD, "admin", mode="new_version", doc_id=doc_id)
            await k.s.run()
        else:
            doc_id = "IT-FIN-801"
            await k.publish(doc_id, f"<!-- {EMAIL} -->\n## 제1조 (기한)\n14일 안에 한다.\n")
        intake = (await k.intakes(doc_id))[-1]
        stored, body = k.originals.find(f"{doc_id}.md", intake["object_version_id"]), k.original(doc_id, intake["object_version_id"])
        await k.leaves()
        if what == "lost_with_the_value_only_in_it":
            k.originals.delete([stored])
            await k.gone(doc_id)
        assert (await k.purge())[::2] == (0, 0) and await state(k) == "done"
        assert k.original(doc_id, intake["object_version_id"]) is None

        k.originals.bring(stored, body, hashlib.sha256(body).hexdigest())  # 백업에서 되살림
        async with k.s.pipe_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1, hashtext($2))", RECONCILE_LOCK, job_lock("purge_offboarded"))
            with pytest.raises(MoveError, match="새벽 작업이 도는 중"):
                await k.gone(doc_id, found=True)
        if what == "purged_intake_without_a_version":  # 폐기로 지운 것은 되돌리지 않음
            with pytest.raises(MoveError, match=f"지운 원본이라 되돌리지 않습니다: {doc_id} {intake['object_version_id']}. 다시 넣은 파일은 저장소에서 지웁니다"):
                await k.gone(doc_id, found=True)
            listed = [tuple(row) for row in await k.owner.fetch(k.guide("잃은 원본"))]  # 운영 글: 백업에서 되살린 뒤 다시 지울 것
            assert listed == sorted((doc_id, i["object_version_id"]) for i in await k.intakes(doc_id))
            return
        if stopped:
            await k.setting(reasons=["퇴사"])
            assert await k.purge() == (0, 0, 0) and await state(k) == "stopped"
        await k.gone(doc_id, found=True)
        if stopped:
            assert await k.purge() == (0, 0, 0) and k.original(doc_id, intake["object_version_id"])
            await k.setting()
        assert await k.purge() == (0, 1, 0) and await state(k) == "done"
        assert k.original(doc_id, intake["object_version_id"]) is None and (await k.intakes(doc_id))[-1]["original_gone_at"]
        assert await k.purge() == (0, 0, 0)
    scene(go)


# --- 마지막 재검토: 다시 볼 것(left_ids)은 지우기 시작한 것이 아님 -------------------------------------------------------------
LEE = "lee@example.com"


async def another_leaves(k: Scene, user: UUID = A, email: str = LEE, number: str = "E77777") -> None:
    await k.person(user, email=email, number=number, login=number.lower())
    await k.account_event(31, user=user)


@pytest.mark.parametrize("then", ["no_answer_once", "unsure_address_of_another", "address_of_another"])
def test_an_original_kept_for_a_person_who_came_back_goes_only_for_another_persons_value(scene, monkeypatch, then):
    async def go(k: Scene):
        extra = {"no_answer_once": "", "unsure_address_of_another": f"\nTel. {LEE} 이다.\n", "address_of_another": f"\n문의: {LEE}\n"}[then]
        await k.publish("IT-FIN-801", ASK + extra)
        await k.leaves()
        keep, k.remover = k.remover, None  # 글만 가려진 채
        assert await k.purge() == (1, 0, 1)
        k.remover = keep
        await k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER)
        await another_leaves(k)
        assert await k.purge() == (0, 0, 0) and await original_is_there(k, "IT-FIN-801")
        await k.owner.execute(k.guide("멈춘 사람", user_id=LEAVER))  # 원본은 그대로 두기로 함
        if then == "no_answer_once":
            await another_leaves(k, B, "park@example.com", "E88888")  # 처음부터 훑는 밤

            def down(*args):
                raise StorageTransientError("down")
            with monkeypatch.context() as patched:
                patched.setattr(k.originals, "read", down)
                assert await k.purge() == (1, 0, 1)
        goes = then == "address_of_another"
        assert await k.purge() == (0, int(goes), 0)
        for _ in range(2):
            assert await original_is_there(k, "IT-FIN-801") is not goes
            assert await state(k, A) == ("open" if then == "unsure_address_of_another" else "done")
            assert await k.purge() == (0, 0, 0)
    scene(go)


@pytest.mark.parametrize("marked", [True, False], ids=["already_marked", "never_begun"])
def test_only_an_original_already_marked_goes_without_being_read(scene, monkeypatch, caplog, marked):
    """지우려고 표시한 것은 읽을 수 없어도 이어서 지움. 열쇠가 없어 시작하지 못한 것은 다시 읽어야 함."""
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.leaves()

        class Denied(S3Storage):
            def delete(self, versions):
                raise StorageAccessError("denied")
        keep, k.remover = k.remover, Denied(k.s.s3, k.s.raw) if marked else None
        assert await k.purge() == (1, 0, 1) and bool((await k.record())["removed_originals"]) is marked
        k.remover = keep

        async def unreadable(*args):
            raise CannotPurge("DATA:BROKEN")
        with monkeypatch.context() as patched:
            patched.setattr(Places, "_original_text", unreadable)
            caplog.clear()
            assert await k.purge() == (0, int(marked), 0) and await original_is_there(k, "IT-FIN-801") is not marked
            assert [r.code for r in events(caplog, "offboarding.left")] == ([] if marked else ["DATA:BROKEN"])
        assert await k.purge() == (0, int(not marked), 0) and await removed(k, "IT-FIN-801") and await state(k) == "done"
    scene(go)


def test_passing_an_unsure_address_does_not_forget_what_was_begun_for_another(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", f"{TEL}\n## 제2조 (문의)\n{LEE} 에 묻는다.\n")
        await k.leaves()
        assert await k.purge() == (0, 0, 0) and await state(k) == "open"
        await k.owner.execute("UPDATE document_version SET created_at = created_at - interval '9 days'")
        await another_leaves(k)
        keep, k.remover = k.remover, None
        assert await k.purge() == (1, 0, 1)
        k.remover = keep
        await k.owner.execute(k.guide("넘기기", raw_id=(await k.current("IT-FIN-801"))["version_id"]))
        assert await k.purge() == (0, 1, 0) and not await original_is_there(k, "IT-FIN-801")
        assert await state(k) == await state(k, A) == "done"
    scene(go)


def test_a_document_nobody_began_is_not_held_for_a_person_who_came_back(scene, monkeypatch, caplog):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", f"## 제1조 (문의)\n{LEE} 에 묻는다.\n")
        await k.leaves()
        await another_leaves(k)

        def down(*args):
            raise StorageTransientError("down")
        with monkeypatch.context() as patched:  # 누구의 것인지 몰라 모두의 다시 볼 것에 오름
            patched.setattr(k.originals, "find", down)
            assert (await k.purge())[0] == 1
        await k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER)
        caplog.clear()
        assert await k.purge() == (0, 1, 0) and not await original_is_there(k, "IT-FIN-801") and not events(caplog, "offboarding.paused")
        assert await state(k, A) == "done"
    scene(go)

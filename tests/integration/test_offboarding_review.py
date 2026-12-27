"""퇴사자 폐기의 구현 검토(2026-12-27)가 찾은 실패 보기: 남의 원본을 지우는 길과, 지워야 하는데 조용히 남는 길. 사람과 값은 모두 지어낸 것."""
from uuid import UUID, uuid4

import pytest
from convert_files import lines, pdf
from offboarding_common import EMAIL, LEAVER, LEFT, NUMBER, Scene
from test_api_documents_admin import _header, _insert_doc, _insert_ver
from test_offboarding_purge import CLEAN, WORD, job_logs, scene, tokenizer  # noqa: F401

from rag_pipeline.offboarding.values import MARK
from rag_pipeline.storage import OriginalStore, S3Storage, StorageAccessError
from rag_pipeline.store_move import check_recent_originals

__all__ = ["job_logs", "scene", "tokenizer"]
A, B = UUID(int=9101), UUID(int=9102)
ASK = f"## 제1조 (문의)\n{EMAIL}\n"


async def untouched(k: Scene, doc_id: str) -> bool:
    kept = [k.original(doc_id, i["object_version_id"]) is not None and i["original_purged_at"] is None for i in await k.intakes(doc_id)]
    return all(kept) and MARK not in (await k.current(doc_id))["raw_markdown"]


async def removed(k: Scene, doc_id: str) -> bool:
    return EMAIL not in (await k.current(doc_id))["raw_markdown"] and not any([k.original(doc_id, i["object_version_id"]) for i in await k.intakes(doc_id)])


async def state(k: Scene, user: UUID = LEAVER) -> str:
    return (await k.record(user))["state"]


# --- 남의 원본을 지우는 길 --------------------------------------------------------------------------------------
def test_an_employee_number_shaped_like_a_document_number_is_not_looked_for(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", "## 제1조 (근거)\n문서번호 2024-001 에 따른다.\n", title="회계 규정")
        await k.publish("IT-FIN-802", "## 제1조 (기간)\n2024-01 부터 시행한다.\n", title="출장 규정")
        await k.enabled()
        await k.person(email=None, number="2024-001", login="finance")
        await k.person(A, email="lee@example.com", number="2024-01", login="again001")
        for user in (LEAVER, A):
            await k.account_event(40, user=user)
        assert await k.purge() == (0, 0, 0)
        assert await untouched(k, "IT-FIN-801") and await untouched(k, "IT-FIN-802")
    scene(go)


def test_a_reason_taken_back_or_a_longer_wait_stops_a_person_already_chosen(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.enabled()
        await k.person()
        await k.account_event(40, reason="휴직")
        await k.setting(reasons=[LEFT, "휴직"])
        k.embedder.fail_passages = ConnectionError("down")  # 첫 밤에 끝내지 못함
        assert (await k.purge())[0] == 1 and await state(k) == "open"
        k.embedder.fail_passages = None
        await k.setting(reasons=[LEFT])
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-801")
        await k.setting(reasons=[LEFT, "휴직"], wait_days=365)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-801")
        await k.setting(enabled=False)
        assert await k.purge() == (0, 0, 0)
        await k.setting(reasons=[LEFT])
        await k.publish("IT-FIN-802", ASK)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-802")
        await k.setting(reasons=[LEFT, "휴직"])  # 다시 맞으면 이어서 함: 표에 있던 사람은 껐다 켜도 남음
        assert await k.purge() == (0, 2, 0) and await removed(k, "IT-FIN-801") and await state(k) == "done"
    scene(go)


def test_a_supplied_document_is_left_as_supplied(scene):
    async def go(k: Scene):
        await _insert_doc(k.owner, "HR-FORM-001", "재직증명서 양식", doc_type="standard_template", pack="base", dept="HR")
        await _insert_ver(k.owner, "HR-FORM-001", "v1.0", "active", head=_header("HR-FORM-001", dept="HR"),
                          body=f"# 재직증명서\n작성 예: 사번 {NUMBER}\n", current=True, chunk_table="chunk")
        before = await k.current("HR-FORM-001")
        await k.leaves()
        assert await k.purge() == (0, 0, 0) and await k.current("HR-FORM-001") == before and await state(k) == "done"
    scene(go)


# --- 조용히 남는 길 ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("before, goes", [((400, LEFT), True), ((90, LEFT), True), ((400, None), False), ((400, "휴직"), False), (None, False)])
def test_two_closed_accounts_with_one_address(scene, before, goes):
    """앞 계정의 마지막 사유가 퇴사일 때만 확실함. 사유가 없으면 지우지 않고 알림."""
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.enabled(100)
        await k.person(A, number="E00001", login="first001")
        await k.person(B, number="E00002", login="second01")
        if before:
            await k.account_event(before[0], user=A, reason=before[1])
        await k.account_event(40, user=B)
        assert await k.purge() == (0, int(goes), 0)
        assert await (removed if goes else untouched)(k, "IT-FIN-801") and await state(k, B) == ("done" if goes else "open")
    scene(go)


def nights(monkeypatch, count: int):
    """한 밤에 `count` 개만 볼 시간이 있는 것처럼. 본 문서의 끝 숫자를 돌려줌."""
    try:
        from rag_pipeline.offboarding import walk
    except ImportError:
        from rag_pipeline.jobs import offboarding as walk
    run, stop = getattr(walk, "Run", None) or walk._Run, getattr(walk, "OutOfTime", None) or walk._OutOfTime
    real, seen = run._one, []

    async def one(self, item):
        if len(seen) >= count:
            raise stop
        seen.append(item.doc_id[-1])
        await real(self, item)
    monkeypatch.setattr(run, "_one", one)

    async def night(k: Scene) -> str:
        seen.clear()
        assert (await k.purge())[0] == 0
        return "".join(seen)
    return night


@pytest.mark.parametrize("spread", [False, True], ids=["one_day", "three_days_apart"])
@pytest.mark.parametrize("newcomers", [False, True], ids=["one_person", "a_new_person_every_night"])
def test_a_walk_longer_than_a_night_reaches_the_end(scene, monkeypatch, spread, newcomers):
    async def go(k: Scene):
        for n in range(1, 6):
            await k.publish(f"IT-FIN-80{n}", f"## 제1조 (문의)\n{EMAIL if n == 5 else '총무팀'}에 묻는다.\n")
        if spread:
            await k.owner.execute("UPDATE document_version SET created_at = now() - make_interval(days => 60 - 3 * right(doc_id, 1)::int)")
        await k.leaves()
        night = nights(monkeypatch, 2)
        seen = [await night(k)]
        for n in (2, 3):
            if newcomers:
                await k.person(UUID(int=9200 + n), email=f"new{n}@example.com", number=f"E9{n}000", login=f"new{n}000")
                await k.account_event(31, user=UUID(int=9200 + n))
            seen.append(await night(k))
        assert "".join(seen)[:5] == "12345" and await removed(k, "IT-FIN-805")
        if newcomers:  # 돌던 바퀴가 끝난 뒤에 처음부터
            assert "".join([*seen, await night(k), await night(k)])[5:10] == "12345"
    scene(go)


def test_originals_that_may_not_be_deleted_do_not_hold_up_the_rest(scene):
    async def go(k: Scene):
        for n in range(1, 8):
            await k.publish(f"IT-FIN-80{n}", f"## 제1조 (문의)\n{EMAIL} {n}\n")
        await k.leaves()

        class Locked(S3Storage):
            def delete(self, versions):
                if versions[0].key < "IT-FIN-806":
                    raise StorageAccessError("locked")
                super().delete(versions)
        k.remover = Locked(k.s.s3, k.s.raw)
        assert await k.purge() == (1, 2, 5)
        assert await removed(k, "IT-FIN-806") and await removed(k, "IT-FIN-807") and await state(k) == "open"
        assert EMAIL not in await k.everything()
    scene(go)


def test_an_original_that_is_not_in_the_store_is_not_called_removed(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", f"<!-- {EMAIL} -->\n## 제1조 (기한)\n14일 안에 한다.\n")  # 원본에만 있음
        await k.publish("IT-FIN-802", ASK)
        await k.leaves()
        old, name = k.originals, "moved-" + uuid4().hex[:8]
        k.s.s3.create_bucket(Bucket=name)
        k.s.s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        k.originals = k.remover = S3Storage(k.s.s3, name)  # 저장소를 옮기는 중
        assert await k.purge() == (1, 0, 2) and await state(k) == "open"
        assert not await k.owner.fetchval("SELECT count(*) FROM doc_lineage_event WHERE stage = 'redacted'")
        assert not [i for d in ("IT-FIN-801", "IT-FIN-802") for i in await k.intakes(d) if i["original_purged_at"]]
        k.originals = k.remover = old
        assert await k.purge() == (0, 2, 0) and await state(k) == "done" and await removed(k, "IT-FIN-801") and await removed(k, "IT-FIN-802")
    scene(go)


def test_an_address_broken_over_two_lines_of_a_pdf_is_found(scene):
    async def go(k: Scene):
        got = await k.s.accepted("규정.pdf", pdf(lines("제1조(문의) 담당은 kim@", "example.com 이다.")), "admin")
        await k.s.run()
        await k.leaves()
        assert await k.purge() == (0, 1, 0)
        text = await k.owner.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = $1", got["doc_id"])
        assert MARK in text and "example.com" not in text.split("---\n")[-1]
        assert k.original(got["doc_id"], (await k.intakes(got["doc_id"]))[0]["object_version_id"]) is None
    scene(go)


def test_a_person_seen_while_waiting_is_remembered_after_the_audit_left_the_database(scene):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.enabled(500)
        await k.setting(wait_days=365)
        await k.person()
        await k.account_event(280)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-801")
        await k.owner.execute("DELETE FROM auth_audit_log WHERE action = 'deactivate'")
        await k.setting(wait_days=279)
        assert await k.purge() == (0, 1, 0) and await removed(k, "IT-FIN-801")
    scene(go)


def test_a_purged_version_waiting_for_review_can_be_approved(scene):
    """승인은 DB 의 가린 글만 씀(16차 250줄). 승인한 뒤 조각 · 벡터 · 색인이 가린 글의 것."""
    async def go(k: Scene):
        got = await k.s.accepted("규정.docx", WORD, "admin")
        await k.s.run()
        doc = got["doc_id"]
        await k.leaves()
        assert await k.purge() == (0, 1, 0)
        version = (await k.s.call("GET", f"/{doc}")).json()["versions"][0]
        assert (version["version_status"], version["pii_purged"]) == ("pending_review", True)
        res = await k.s.call("POST", f"/{doc}/versions/{version['version_id']}/approve", json={})
        assert res.status_code == 202, res.text
        await k.s.run()
        now = await k.current(doc)
        assert now is not None and now["version_status"] == "active" and MARK in now["raw_markdown"]
        chunks = await k.owner.fetch("SELECT content, tsv::text AS tsv FROM chunk WHERE doc_id = $1", doc)
        assert chunks and any(MARK in c["content"] for c in chunks) and not any("kim" in (c["content"] + c["tsv"]).lower() for c in chunks)
        await k.assert_searchable_as_it_reads()
        assert await k.purge() == (0, 0, 0)
    scene(go)


# --- 공용 메일함 · 사람이 짚는 길 --------------------------------------------------------------------------------
REASONS = "SELECT detail_json->>'reason' FROM auth_audit_log WHERE detail_json->>'trigger' = 'offboarding_pii_redact' ORDER BY created_at"


def test_a_value_in_too_many_documents_is_reported_and_nothing_is_removed(scene, capsys, monkeypatch):
    async def go(k: Scene):
        for n in (1, 2, 3):
            await k.publish(f"IT-FIN-80{n}", ASK)
        await k.leaves()
        await k.setting(max_documents=2)
        assert await k.purge("--dry-run") == (0, 0, 0) and await k.record() is None
        assert await k.purge() == (0, 0, 0) and await state(k) == "too_many"
        assert [await untouched(k, f"IT-FIN-80{n}") for n in (1, 2, 3)] == [True] * 3
        await k.setting(max_documents=3)
        assert await k.purge() == (0, 3, 0) and await state(k) == "done"
    scene(go)


async def _closed_by_an_administrator(k: Scene):
    await k.account_event(1, reason=None)


async def _on_leave(k: Scene):
    await k.account_event(40, reason="휴직")


async def _shares_with_a_closed_account(k: Scene):
    await k.account_event(40)
    await k.person(A, number="E00001", login="first001")


async def _in_too_many_documents(k: Scene):
    await k.account_event(40)
    await k.setting(max_documents=1)
    assert await k.purge() == (0, 0, 0) and await state(k) == "too_many"


@pytest.mark.parametrize("why", [_closed_by_an_administrator, _on_leave, _shares_with_a_closed_account, _in_too_many_documents])
def test_an_account_picked_by_hand_is_removed_and_goes_on_every_night(scene, why):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.publish("IT-FIN-802", ASK)
        await k.enabled()
        await k.person()
        await why(k)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-801")
        assert await k.purge("--account", str(LEAVER), "--dry-run") == (0, 2, 0) and await untouched(k, "IT-FIN-801")
        assert await k.purge("--account", str(LEAVER)) == (0, 2, 0) and await removed(k, "IT-FIN-801") and await removed(k, "IT-FIN-802")
        assert await state(k) == "done" and (await k.record())["by_hand"]
        await k.owner.execute("DELETE FROM auth_audit_log WHERE action = 'deactivate'")
        for n in (3, 4):
            await k.publish(f"IT-FIN-80{n}", ASK)
        assert await k.purge() == (0, 2, 0) and await removed(k, "IT-FIN-804")
        assert [row[0] for row in await k.owner.fetch(REASONS)] == ["offboarding: account picked by hand"] * 2 + ["offboarding"] * 2
        await k.owner.execute("UPDATE user_account SET status = 'active' WHERE user_id = $1", LEAVER)  # 되살아나면 멈춤
        await k.publish("IT-FIN-805", ASK)
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-805") and await state(k) == "reactivated"
    scene(go)


def test_only_a_closed_account_can_be_picked_and_a_value_of_a_working_person_stays(scene, capsys, monkeypatch):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.enabled()
        await k.person()
        await k.person(A, number="E00001", login="first001", status="active")
        for wrong in (["--account", str(A)], ["--account", str(B)], ["--account", str(LEAVER), "--account", str(A)]):
            assert await k.purge(*wrong) == (2, 0, 0) and await k.purge(*wrong, "--dry-run") == (2, 0, 0)
        assert await k.record() is None
        assert await k.purge("--account", str(LEAVER)) == (0, 0, 0)  # 재입사한 사람이 같은 이메일을 씀
        assert await untouched(k, "IT-FIN-801") and await state(k) == "open" and (await k.record())["searched"] == ["employee_no"]
        await k.setting(enabled=False)
        assert await k.purge("--account", str(LEAVER)) == (2, 0, 0)

        import asyncio

        from test_offboarding_purge import _Db

        from rag_pipeline.jobs import __main__ as jobs
        monkeypatch.setenv("DATABASE_URL", _Db(k.s).dsn("rag_pipeline"))
        await k.setting()
        capsys.readouterr()
        assert await asyncio.to_thread(jobs.main, ["purge_offboarded", "--account", str(A)]) == 2
        out = capsys.readouterr()
        assert str(A) not in out.out + out.err
    scene(go)


def test_the_result_says_how_much_is_left_when_the_time_is_over(scene, monkeypatch, capsys):
    async def go(k: Scene):
        for n in range(1, 6):
            await k.publish(f"IT-FIN-80{n}", CLEAN)
        await k.leaves()
        night = nights(monkeypatch, 2)
        import asyncio
        import json

        from test_offboarding_purge import _Db

        from rag_pipeline.jobs import __main__ as jobs
        monkeypatch.setenv("DATABASE_URL", _Db(k.s).dsn("rag_pipeline"))
        capsys.readouterr()
        assert await asyncio.to_thread(jobs.main, ["purge_offboarded"]) == 0
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["remaining"] == 3
        assert await night(k) == "34"
    scene(go)


def test_an_address_that_may_be_of_another_person_is_reported_and_kept(scene, job_logs):
    async def go(k: Scene):
        await k.publish("IT-FIN-801", "## 제1조 (문의)\n담당 ki m@example.com 에 묻는다.\n")
        await k.leaves()
        assert await k.purge() == (0, 0, 0) and await untouched(k, "IT-FIN-801")
    scene(go)


def test_a_picked_account_cut_short_does_not_send_the_others_back(scene, monkeypatch):
    async def go(k: Scene):
        for n in range(1, 7):
            await k.publish(f"IT-FIN-80{n}", CLEAN)
        await k.leaves()
        night = nights(monkeypatch, 4)
        assert await night(k) == "1234"
        await k.person(A, email="lee@example.com", number="E00001", login="first001")
        with monkeypatch.context() as patched:
            nights(patched, 1)
            assert await k.purge("--account", str(A)) == (0, 0, 0)
        assert await night(k) == "5612" and await night(k) == "3456"
        assert await night(k) + await night(k) == "123456"  # 둘이 함께 도는 다음 바퀴(하루 겹쳐 봄)
        assert await state(k) == await state(k, A) == "done"
    scene(go)


def test_the_original_of_a_batch_import_is_found_by_its_lineage(scene):
    """일괄 이관은 원본의 이름이 문서 번호가 아니라 `batch/<경로>`(경계 계약 1.3)."""
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        intake = (await k.intakes("IT-FIN-801"))[0]
        data = k.original("IT-FIN-801", intake["object_version_id"])
        moved = k.s.s3.put_object(Bucket=k.s.raw, Key="batch/a.md", Body=data)["VersionId"]
        await k.owner.execute("UPDATE document_intake SET doc_lineage_key = 'batch/a', object_version_id = $1", moved)
        await k.leaves()
        assert await k.purge() == (0, 1, 0) and await state(k) == "done"
        assert k.original("batch/a", moved) is None and k.original("IT-FIN-801", intake["object_version_id"]) is not None
        event = await k.owner.fetchrow("SELECT doc_lineage_key, doc_id FROM doc_lineage_event WHERE stage = 'redacted'")
        assert tuple(event) == ("batch/a", "IT-FIN-801")
    scene(go)


def test_the_worker_starts_after_the_recent_originals_were_purged(scene):
    """워커는 최근 판의 원본이 저장소에 없으면 뜨지 않음. 폐기로 지운 것은 없는 것이 맞음."""
    async def go(k: Scene):
        await k.publish("IT-FIN-801", ASK)
        await k.publish("IT-FIN-802", ASK)
        await k.leaves()
        assert await k.purge() == (0, 2, 0) and await removed(k, "IT-FIN-801")
        store = OriginalStore(k.originals)
        await check_recent_originals(k.s.pipe_pool, store, timeout_s=10)
        await k.publish("IT-FIN-803", CLEAN)
        await check_recent_originals(k.s.pipe_pool, store, timeout_s=10)
        k.s.s3.delete_object(Bucket=k.s.raw, Key="IT-FIN-803.md", VersionId=(await k.intakes("IT-FIN-803"))[0]["object_version_id"])
        with pytest.raises(RuntimeError, match="store_move"):  # 잃은 것은 그대로 막음
            await check_recent_originals(k.s.pipe_pool, store, timeout_s=10)
    scene(go)

"""저장소 이관(`rag_pipeline.store_move`)과, 옮기지 않고 설정만 바꾼 저장소로는 워커가 뜨지 않는 것. S3 는 실제 RustFS."""
import asyncio
import hashlib
import json
import re
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from integration_common import MIGRATIONS, intake_basis
from job_logs import job_logs
from storage_fakes import prepare_folder
from test_api_rate_limits import FIN, HR, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, PURGE, archived_fixture, current_chunks, enqueue, one, outcome, prepare, shift_to_middle, tokenizer, upload, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import batch_import, store_move, worker
from rag_pipeline.config import Config
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.storage import (StorageTransientError, StoredVersion, UploadReservation, archive_key, build_archive_store, build_law_raw_store,
                                  build_original_store)
from rag_pipeline.store_move import CannotMark, Mark, MoveError, check_recent_archives, check_recent_originals, mark_gone, move, with_places
from rag_shared.policy_settings import DEFAULTS

__all__ = ["job_logs", "tokenizer"]
BY = ["--by", str(FIN)]
MARKS = "SELECT actor_user_id, target_user_id, detail_json::text AS detail FROM auth_audit_log WHERE action = 'original_mark' ORDER BY created_at, log_id"


@dataclass
class Company:
    db: Any
    s3: Any
    raw: str
    cfg: Config
    folders: dict[str, str]
    tokenizer: Any
    rows: dict
    originals: dict

    @asynccontextmanager
    async def running(self, cfg: Config):
        """앱이 떠 있는 동안. 닫으면 rag_pipeline 의 접속이 없음."""
        original, archive = build_original_store(cfg), build_archive_store(cfg)
        async with role_pool(self.db, "rag_pipeline", max_size=2) as pool:
            await check_recent_originals(pool, original, timeout_s=10)
            await check_recent_archives(pool, archive, timeout_s=10)
            yield pool, worker.Worker(pool, original, CountingEmbedder(), self.tokenizer, archive_store=archive)

    async def move(self, cfg: Config, urls: dict[str, str], *, accept_missing=False, by=FIN, all_lost=None) -> dict[str, int]:
        conn = await asyncpg.connect(self.db.dsn("rag_pipeline"))
        try:
            return await move(conn, cfg, urls, accept=Mark(by, all_lost=all_lost) if accept_missing else None)
        finally:
            await conn.close()

    async def gone(self, *documents: str, cfg: Config | None = None, by=FIN, found=False, all_lost=None) -> list[tuple[str, str]]:
        conn = await asyncpg.connect(self.db.dsn("rag_pipeline"))
        try:
            return await mark_gone(conn, build_original_store(cfg or self.cfg), documents, Mark(by, found, all_lost))
        finally:
            await conn.close()

    async def marked(self) -> list[str]:
        return [r[0] for r in await self.db.owner.fetch("SELECT object_version_id FROM document_intake WHERE original_gone_at IS NOT NULL ORDER BY 1")]

    async def pins(self):
        return await self.db.owner.fetch("SELECT version_id, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256 FROM document_version ORDER BY 1")

    async def pins_of(self, doc_version: str):
        return next(r for r in await self.pins() if r["version_id"] == self.rows[doc_version]["version_id"])


@pytest.fixture
def company(tmp_path, monkeypatch, tokenizer):  # noqa: F811
    """판 일곱(v1.0 은 보관본만 남음)을 S3 에 가진 회사."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def go(check):
        async def body(s3, raw):
            for bucket in (raw + "-archive", raw + "-law", raw + "-second"):
                s3.create_bucket(Bucket=bucket)
                s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
            async with isolated_db() as db:
                await prepare(db.owner)
                async with role_pool(db, "rag_pipeline", max_size=2) as pool:
                    _, rows, originals = await archived_fixture(db.owner, pool, s3, raw, raw + "-archive", tokenizer)
                cfg = Config("postgresql://unused", raw, s3_endpoint_url=s3.meta.endpoint_url, chunk_archive_bucket=raw + "-archive", law_raw_bucket=raw + "-law")
                folders = {space: f"file://{prepare_folder(tmp_path / space, space)}" for space in ("original", "archive", "law")}
                await check(Company(db, s3, raw, cfg, folders, tokenizer, rows, originals))
        with rustfs() as (s3, raw):
            asyncio.run(body(s3, raw))
    return go


async def _publish(c: Company, pool, task, cfg: Config, index: int) -> None:
    """새 판을 올려 처리함."""
    data = doc(DOC, title="출장비 정산 기준", start=f"{2030 + index}-01-01", body=f"## 제1조 (기준)\n옮긴 뒤 자료 {index}\n").encode()
    j = Job(str(uuid4()), str(FIN), DOC, None, None, hashlib.sha256(data).hexdigest(), str(uuid4()), trace_id="adm-move")
    basis = await intake_basis(pool, j.uploader, DOC)
    async with PgIntake(pool).upload_session(j.job_id) as session:
        await session.reserve(j.job_id, DOC, uploader=j.uploader, new_doc=False, trace_id=j.trace_id, reservation=Reservation(j.intake_id, "official_policy", [], **basis))
        await session.prepare_put(j.job_id, j.sha256, len(data))
        ref = build_original_store(cfg).put_version(DOC, UploadReservation(j.intake_id, j.uploader, len(data), j.sha256), data, j.sha256)
        j.object_uri, j.object_version = ref.uri, ref.version_id
        await session.record_intake(j, source_type="official_policy", detail={}, ip=None)
    await one(task, pool)
    row = await outcome(c.db.owner, UUID(j.job_id))
    assert (row["outcome"], row["result_code"]) == ("done", None), row


def test_move_to_folders_and_back(company):
    async def check(c: Company):
        owner, folder_cfg = c.db.owner, with_places(c.cfg, {s: c.folders[s] for s in ("original", "archive")})
        before, pins = build_original_store(c.cfg).versions(DOC), await c.pins()
        with pytest.raises(RuntimeError, match="store_move"):  # 옮기지 않고 설정만 바꿈
            async with c.running(folder_cfg):
                pass
        async with c.running(c.cfg):
            with pytest.raises(MoveError, match="다른 접속"):
                await c.move(c.cfg, {"original": c.folders["original"]})
        assert await c.move(c.cfg, {"original": c.folders["original"], "archive": c.folders["archive"]}) == {"original": 7, "archive": 1}
        assert build_original_store(folder_cfg).versions(DOC) == before and len(before) == 7
        moved = {r["version_id"]: r for r in await c.pins()}
        low = c.rows["v1.0"]["version_id"]
        for row in pins:
            if row["version_id"] == low:
                assert moved[low]["chunk_archive_uri"] == f"store://archive/{archive_key(low)}" and moved[low]["chunk_archive_sha256"] == row["chunk_archive_sha256"]
            else:
                assert moved[row["version_id"]] == row
        assert await c.move(c.cfg, {"original": c.folders["original"], "archive": c.folders["archive"]}) == {"original": 7, "archive": 1}  # 다시 불러도 같음
        assert [tuple(r) for r in await c.pins()] == [tuple(moved[r["version_id"]]) for r in pins]

        async with c.running(folder_cfg) as (pool, task), role_pool(c.db, "rag_app") as app, role_pool(c.db, "rag_batch") as batch:
            await batch.fetchval(PURGE, DOC)
            await shift_to_middle(owner, c.rows)
            job_id = await enqueue(owner, app, low, "rollback")
            await one(task, pool)
            assert tuple(await outcome(owner, job_id)) == ("done", None, low)
            assert [r["content"] for r in await current_chunks(owner, low)] == [r["content"] for r in c.originals[low]]
            await _publish(c, pool, task, folder_cfg, 0)  # 건너뛰지 않음
        with pytest.raises(RuntimeError, match="store_move"):  # 새 판을 되가져오지 않고 설정만 되돌림
            async with c.running(c.cfg):
                pass

        in_folder = build_original_store(folder_cfg).versions(DOC)
        raw, archive = f"s3://{c.raw}", f"s3://{c.raw}-archive"
        assert await c.move(folder_cfg, {"original": raw, "archive": archive}) == {"original": 8, "archive": 1}
        back = build_original_store(c.cfg)
        assert back.versions(DOC) == in_folder and sum(type(v) is not StoredVersion for v in back.storage.versions(f"{DOC}.md")) == 1  # 새로 옮긴 것은 하나뿐
        async with c.running(c.cfg) as (pool, task):
            await _publish(c, pool, task, c.cfg, 1)
            assert back.versions(DOC)[1:] == in_folder
            pinned = (await versions(owner))["v1.0"]
            assert pinned["chunk_archive_version_id"] == {r["version_id"]: r for r in pins}[low]["chunk_archive_version_id"]
    company(check)


def test_half_moved_store_does_not_start(company, monkeypatch):
    async def check(c: Company):
        real, copied = store_move._copy, []

        def broken(*args, **how):
            if len(copied) == 5:
                raise StorageTransientError("끊김")
            copied.append(args[2].key)
            return real(*args, **how)
        monkeypatch.setattr(store_move, "_copy", broken)
        with pytest.raises(StorageTransientError):
            await c.move(c.cfg, {"original": c.folders["original"]})
        folder_cfg = with_places(c.cfg, {"original": c.folders["original"]})
        assert len(build_original_store(folder_cfg).versions(DOC)) == 5
        with pytest.raises(RuntimeError, match="store_move"):
            async with c.running(folder_cfg):
                pass
        monkeypatch.setattr(store_move, "_copy", real)
        await c.move(c.cfg, {"original": c.folders["original"]})
        async with c.running(folder_cfg):
            assert build_original_store(folder_cfg).versions(DOC) == build_original_store(c.cfg).versions(DOC)
    company(check)


def test_between_buckets_and_what_is_missing(company, caplog):
    async def check(c: Company):
        owner, second = c.db.owner, {"original": f"s3://{c.raw}-second"}
        async with role_pool(c.db, "rag_pipeline", max_size=2) as pool:
            await upload(pool, c.s3, c.raw, doc("IT-FIN-977"), "IT-FIN-977")
        with pytest.raises(MoveError, match="끝나지 않은 업로드"):
            await c.move(c.cfg, second)
        await owner.execute("DELETE FROM pipeline_job")
        gone = c.s3.list_object_versions(Bucket=c.raw, Prefix="IT-FIN-977.md")["Versions"][0]["VersionId"]
        c.s3.delete_object(Bucket=c.raw, Key="IT-FIN-977.md", VersionId=gone)
        still_there, purged = build_original_store(c.cfg).versions(DOC)[-2:]  # 저장소에 없다고 적은 원본 둘. 하나는 남아 있음
        c.s3.delete_object(Bucket=c.raw, Key=f"{DOC}.md", VersionId=purged)
        await owner.execute("UPDATE document_intake SET original_gone_at = now() WHERE object_version_id = ANY($1)", [still_there, purged])
        with pytest.raises(MoveError, match=f"gone --found {DOC}"):  # 폐기한 판이 아닌데 옛 자리에 있음: 두고 가면 옛 저장소를 지울 때 잃음
            await c.move(c.cfg, second)
        await owner.execute("UPDATE document_version SET pii_purged_at = now() WHERE source_intake_id = (SELECT intake_id FROM document_intake WHERE object_version_id = $1)", still_there)
        with pytest.raises(MoveError, match=f"없는 것이 1개.*IT-FIN-977 {gone}"):
            await c.move(c.cfg, second)
        caplog.clear()
        assert await c.move(c.cfg, second, accept_missing=True) == {"original": 5}
        assert [r.args[1] for r in caplog.records if getattr(r, "event", "") == "store_move.purged_left"] == [1]
        assert await c.marked() == sorted([still_there, purged, gone])
        new = build_original_store(with_places(c.cfg, second))
        assert new.versions(DOC) == [v for v in build_original_store(c.cfg).versions(DOC) if v != still_there] and new.storage.find(f"{DOC}.md", new.versions(DOC)[0]).media_type
        await owner.execute("UPDATE document_intake SET file_hash = $1 WHERE object_version_id = $2", "0" * 64, new.versions(DOC)[0])
        with pytest.raises(MoveError, match="접수할 때의 해시"):
            await c.move(c.cfg, {"original": c.folders["original"]}, accept_missing=True)
        for urls in ({"original": f"s3://{c.raw}"}, {"law": c.folders["law"], "archive": f"s3://{c.raw}-archive"}):
            with pytest.raises(MoveError, match="새 자리와 같습니다"):
                await c.move(c.cfg, urls)
        with pytest.raises(ValueError, match="겹칩니다"):
            await c.move(c.cfg, {"original": f"s3://{c.raw}-archive"})
    company(check)


def test_archives_that_differ_stop_before_anything_changes(company):
    async def check(c: Company):
        pins = await c.pins()
        root = Path(c.folders["archive"].removeprefix("file://"))
        other = root / archive_key(c.rows["v1.0"]["version_id"])
        other.parent.mkdir()
        other.write_bytes(b"[]")
        with pytest.raises(MoveError, match="다른 내용"):
            await c.move(c.cfg, {"archive": c.folders["archive"]})
        assert await c.pins() == pins
    company(check)


def test_what_the_old_store_still_has_is_not_missing(company):
    """되돌리기: 새 자리에서 잃었어도 옛 저장소에 남아 있으면 없다고 적지 않음."""
    async def check(c: Company):
        await c.move(c.cfg, {"original": c.folders["original"]})
        cfg = with_places(c.cfg, {"original": c.folders["original"]})
        storage = build_original_store(cfg).storage
        storage.delete([storage.find(f"{DOC}.md")])
        assert await c.move(cfg, {"original": f"s3://{c.raw}"}, accept_missing=True) == {"original": 6}
        assert await c.marked() == [] and await _starts(c, c.cfg)
    company(check)


def test_the_operator_says_an_original_is_gone_and_later_finds_it(company):
    async def check(c: Company):
        store = build_original_store(c.cfg)
        newest = store.versions(DOC)[0]
        body, at = store.storage.read(f"{DOC}.md", newest), next(store.storage.versions(f"{DOC}.md"))
        for documents, message in (((DOC,), "모두 있거나"), (("IT-NONE-1",), "접수 기록이 없습니다")):  # 있는 원본은 적지 않음
            with pytest.raises(MoveError, match=message):
                await c.gone(*documents)
        c.s3.delete_object(Bucket=c.raw, Key=f"{DOC}.md", VersionId=newest)
        with pytest.raises(RuntimeError, match=f"store_move gone {DOC}"):  # 막은 까닭과 할 일을 알려 줌
            async with c.running(c.cfg):
                pass
        with pytest.raises(MoveError, match="접수 기록이"):  # 하나라도 틀리면 아무것도 적지 않음
            await c.gone(DOC, "IT-NONE-1")
        assert await c.marked() == []
        assert await c.gone(DOC) == [(DOC, newest)] and await c.marked() == [newest]
        with pytest.raises(MoveError, match="이미 없다고"):
            await c.gone(DOC)
        with pytest.raises(MoveError, match="저장소에 있는 것이 없습니다"):
            await c.gone(DOC, found=True)
        async with c.running(c.cfg) as (pool, task):
            await _publish(c, pool, task, c.cfg, 0)  # 새 판이 건너뛰어지지 않음

        store.storage.bring(at, b"other", hashlib.sha256(b"other").hexdigest())  # 다른 파일을 넣음
        with pytest.raises(MoveError, match="해시와 다릅니다"):
            await c.gone(DOC, found=True)
        store.storage.delete([store.storage.find(f"{DOC}.md", newest)])
        store.storage.bring(at, body, hashlib.sha256(body).hexdigest())
        redacted = "UPDATE document_version SET pii_purged_at = {} WHERE source_intake_id = (SELECT intake_id FROM document_intake WHERE object_version_id = $1)"
        await c.db.owner.execute(redacted.format("now()"), newest)
        with pytest.raises(MoveError, match="되돌리지 않습니다"):  # 지워야 할 원본을 다시 있는 것으로 돌리지 않음
            await c.gone(DOC, found=True)
        await c.db.owner.execute("ALTER TABLE document_version DISABLE TRIGGER USER")
        await c.db.owner.execute(redacted.format("NULL"), newest)
        await c.db.owner.execute("ALTER TABLE document_version ENABLE TRIGGER USER")
        assert await c.gone(DOC, found=True) == [(DOC, newest)] and await c.marked() == []
        async with c.running(c.cfg) as (pool, task):
            assert store.versions(DOC)[1] == newest  # 찾은 판은 제 차례로 돌아옴
            await _publish(c, pool, task, c.cfg, 1)
    company(check)


def test_the_wrong_place_is_not_a_lost_original(company):
    """버킷의 이름을 잘못 적음: 원본이 하나도 없는 자리에서는 없다고 적지 않고, 워커도 그 명령을 권하지 않음."""
    async def check(c: Company):
        c.s3.create_bucket(Bucket=c.raw + "-wrong")
        c.s3.put_bucket_versioning(Bucket=c.raw + "-wrong", VersioningConfiguration={"Status": "Enabled"})
        place, to = f"s3://{c.raw}-wrong", {"original": c.folders["original"]}
        wrong = with_places(c.cfg, {"original": place})
        with pytest.raises(RuntimeError, match=f"{place} 에 하나도 없습니다.*자리가 맞는지 먼저") as stopped:
            async with c.running(wrong):
                pass
        assert "gone" not in str(stopped.value)
        for all_lost in (None, f"s3://{c.raw}"):  # 다른 주소를 적은 것은 확인한 것이 아님
            with pytest.raises(MoveError, match="자리가 맞는지 먼저"):
                await c.gone(DOC, cfg=wrong, all_lost=all_lost)
            with pytest.raises(MoveError, match="자리가 맞는지 먼저"):
                await c.move(wrong, to, accept_missing=True, all_lost=all_lost)
        assert await c.marked() == [] and build_original_store(with_places(c.cfg, to)).versions(DOC) == []
        assert await _starts(c, c.cfg) and await c.move(c.cfg, to) == {"original": 7}
    company(check)


@pytest.mark.parametrize("how", ["gone", "move"])
def test_everything_is_lost(company, how, monkeypatch):
    """버킷을 비운 곳: 저장소의 주소를 다시 적으면 지나감."""
    async def check(c: Company):
        storage, cfg = build_original_store(c.cfg).storage, c.cfg
        storage.delete(list(storage.versions(f"{DOC}.md")))
        if how == "gone":
            for name, value in {"DATABASE_URL": c.db.dsn("rag_pipeline"), "RAW_BUCKET": c.raw, "S3_ENDPOINT_URL": c.cfg.s3_endpoint_url}.items():
                monkeypatch.setenv(name, value)
            assert await store_move.main(["gone", DOC, *BY]) == 1 and await store_move.main(["gone", "--all-lost", f"s3://{c.raw}", DOC, *BY]) == 0
        else:
            assert await c.move(c.cfg, {"original": c.folders["original"]}, accept_missing=True, all_lost=f"s3://{c.raw}") == {"original": 0}
            cfg = with_places(c.cfg, {"original": c.folders["original"]})
        assert len(await c.marked()) == 7
        async with c.running(cfg) as (pool, task):
            await _publish(c, pool, task, cfg, 0)
    company(check)


def test_a_version_from_the_future_stops_the_move(company):
    """시계가 앞선 때의 파일을 S3 로 옮기면 그 뒤에 올린 판이 `SKIP:SUPERSEDED`. 때를 접수한 시각으로 맞추면 옮겨지고 새 판도 게시됨(README 3절)."""
    async def check(c: Company):
        await c.move(c.cfg, {"original": c.folders["original"]})
        cfg, second = with_places(c.cfg, {"original": c.folders["original"]}), {"original": f"s3://{c.raw}-second"}
        store = build_original_store(cfg)
        newest = store.versions(DOC)[0]
        path = store.storage.root / DOC / f"{newest}.md"
        now = path.stat().st_mtime_ns

        def ahead(seconds: float) -> None:
            os.utime(path, ns=(now + int(seconds * 10**9),) * 2)
        ahead(86400)
        with pytest.raises(MoveError, match=f"{DOC}.md {newest}"):
            await c.move(cfg, second)
        assert build_original_store(with_places(c.cfg, second)).versions(DOC) == []  # 옮기기 전에 멈춤
        accepted = await c.db.owner.fetchval("SELECT created_at FROM document_intake WHERE object_version_id = $1", newest)
        os.utime(path, (accepted.timestamp(),) * 2)
        assert await c.move(cfg, second) == {"original": 7}
        async with c.running(with_places(c.cfg, second)) as (pool, task):
            await _publish(c, pool, task, with_places(c.cfg, second), 0)
    company(check)


def test_who_says_it_is_written_with_the_mark(company, monkeypatch):
    """표시와 감사는 함께. 문서와 판마다 한 줄."""
    async def check(c: Company):
        owner, folder = c.db.owner, {"original": c.folders["original"]}
        *_, second, first = build_original_store(c.cfg).versions(DOC)
        for version_id in (first, second):
            c.s3.delete_object(Bucket=c.raw, Key=f"{DOC}.md", VersionId=version_id)
        await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", HR)
        for by in (HR, uuid4()):  # 막힌 계정, 없는 계정
            with pytest.raises(CannotMark, match="활성 계정"):
                await c.gone(DOC, by=by)
            with pytest.raises(CannotMark, match="활성 계정"):
                await c.move(c.cfg, folder, accept_missing=True, by=by)
        with pytest.raises(CannotMark, match="--by 를 더해"):  # 적을 것이 있는데 적는 사람이 없음
            await c.move(c.cfg, folder, accept_missing=True, by=None)

        async def refuse(*args):
            raise RuntimeError("no audit")
        with monkeypatch.context() as patched:
            patched.setattr("rag_shared.audit.record", refuse)
            for act in (lambda: c.gone(DOC), lambda: c.move(c.cfg, folder, accept_missing=True)):
                with pytest.raises(RuntimeError, match="no audit"):
                    await act()
        assert await c.marked() == [] and await owner.fetch(MARKS) == []

        assert len(await c.gone(DOC)) == 2 and await c.marked() == sorted([first, second])
        told = [(r["actor_user_id"], r["target_user_id"], json.loads(r["detail"])) for r in await owner.fetch(MARKS)]
        assert sorted(told, key=str) == sorted([(FIN, None, {"via": "gone", "doc_id": DOC, "object_version_id": v}) for v in (first, second)], key=str)
        assert await c.move(c.cfg, folder, accept_missing=True, by=None) == {"original": 5}  # 적을 것이 없으면 필요 없음
        await owner.execute("UPDATE document_intake SET original_gone_at = NULL")
        assert await c.move(c.cfg, folder, accept_missing=True) == {"original": 5} and await c.marked() == sorted([first, second])
        assert [json.loads(r["detail"])["via"] for r in await owner.fetch(MARKS)] == ["gone"] * 2 + ["move"] * 2
    company(check)


def test_what_the_purge_marked_is_left_behind_and_never_called_back(company, caplog, capsys):
    """판이 되지 않은 접수에는 폐기한 판의 표시가 없음. 폐기의 기록으로 앎."""
    async def check(c: Company):
        owner, folder = c.db.owner, {"original": c.folders["original"]}
        *_, second, oldest = build_original_store(c.cfg).versions(DOC)
        await owner.execute("UPDATE document_intake SET original_gone_at = now() WHERE object_version_id = ANY($1)", [oldest, second])
        with pytest.raises(MoveError, match=f"gone --found {DOC} --by"):
            await c.move(c.cfg, folder)
        await owner.execute("INSERT INTO offboarding_purge (user_id, deactivated_at, reason, removed_originals)"
                            " SELECT $1, now(), 'x', array_agg(intake_id) FROM document_intake WHERE object_version_id = ANY($2)", HR, [oldest, second])
        with pytest.raises(MoveError, match="지운 원본이라 되돌리지 않습니다") as refused:
            await c.gone(DOC, found=True)
        assert all(f"{DOC} {version_id}" in str(refused.value) for version_id in (oldest, second))
        caplog.clear()
        capsys.readouterr()
        assert await c.move(c.cfg, folder) == {"original": 5} and await c.marked() == sorted([oldest, second]) and await owner.fetch(MARKS) == []
        [told] = [r for r in caplog.records if getattr(r, "event", "") == "store_move.purged_left"]
        assert told.args[1] == 2 and oldest not in told.getMessage() and second not in told.getMessage()  # 운영 로그에는 수와 예 하나
        shown = capsys.readouterr().err  # 부른 사람에게는 모두
        assert all(f"{DOC} {version_id}" in shown for version_id in (oldest, second))
    company(check)


def test_the_store_works_before_the_increment_of_the_purge(company):
    """증분 20261229_01 앞의 DB: 워커가 뜨고 이관이 되고, 적는 명령만 증분을 먼저 넣으라고 함."""
    async def check(c: Company):
        await c.db.owner.execute("DROP TABLE offboarding_purge")
        guard = (MIGRATIONS / "20261227_06_doc_align.sql").read_text(encoding="utf-8")
        await c.db.owner.execute(re.search(r"CREATE OR REPLACE FUNCTION public\.v21_guard_audit_action.*?\$guard\$;", guard, re.S)[0])
        for act in (c.gone(DOC), c.gone(DOC, found=True), c.move(c.cfg, {"original": c.folders["original"]}, accept_missing=True)):
            with pytest.raises(CannotMark, match="20261229_01"):
                await act
        async with c.running(c.cfg) as (pool, task):
            await _publish(c, pool, task, c.cfg, 0)
        assert await c.move(c.cfg, {"original": c.folders["original"]}) == {"original": 8}
    company(check)


def test_an_unmounted_folder_is_not_a_lost_original(company):
    async def check(c: Company):
        await c.move(c.cfg, {"original": c.folders["original"]})
        root = Path(c.folders["original"].removeprefix("file://"))
        root.rename(root.with_name("unmounted"))
        root.mkdir()
        with pytest.raises(StorageTransientError):
            await c.gone(DOC, cfg=with_places(c.cfg, {"original": c.folders["original"]}))
        assert await c.marked() == []
    company(check)


def test_the_application_before_the_increment(company, monkeypatch, capsys):
    """칸이 없는 DB(앱이 증분보다 먼저 배포됨): 워커가 뜨고 처리하고, 적는 명령만 증분을 먼저 넣으라고 함."""
    async def check(c: Company):
        await c.db.owner.execute("ALTER TABLE document_intake DROP COLUMN original_gone_at")
        async with c.running(c.cfg) as (pool, task):
            await _publish(c, pool, task, c.cfg, 0)
        assert await c.move(c.cfg, {"original": c.folders["original"]}) == {"original": 8}
        for name, value in {"DATABASE_URL": c.db.dsn("rag_pipeline"), "RAW_BUCKET": c.raw, "S3_ENDPOINT_URL": c.cfg.s3_endpoint_url}.items():
            monkeypatch.setenv(name, value)
        for arguments in (["gone", DOC, *BY], ["gone", "--found", DOC, *BY], ["--to", f"original={c.folders['original']}", "--accept-missing"]):
            assert await store_move.main(arguments) == 2 and "증분 20261227_11 을 먼저" in capsys.readouterr().err
    company(check)


def test_one_lost_archive_does_not_stop_the_worker(company, caplog):
    """보관본이 하나도 없으면 자리가 틀린 것이라 막고, 일부만 없으면 잃은 것이라 알리고 뜸."""
    async def check(c: Company):
        pin = await c.pins_of("v1.0")
        key = archive_key(pin["version_id"])
        other = next(r["version_id"] for r in await c.pins() if r["version_id"] != pin["version_id"])
        assert not await _starts(c, with_places(c.cfg, {"archive": c.folders["archive"]}))  # 옮기지 않고 설정만 바꿈
        ref = build_archive_store(c.cfg).put_once(other, b"{}", hashlib.sha256(b"{}").hexdigest())
        await c.db.owner.execute("UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = $3, chunk_archive_sha256 = $4 WHERE version_id = $1",
                                 other, ref.uri, ref.version_id, hashlib.sha256(b"{}").hexdigest())
        c.s3.delete_object(Bucket=c.raw + "-archive", Key=key, VersionId=pin["chunk_archive_version_id"])
        caplog.clear()
        assert await _starts(c, c.cfg)
        assert [r.event for r in caplog.records if getattr(r, "code", "") == "DATA:ARCHIVE_MISSING"] == ["worker.archive_missing"]
        c.s3.delete_object(Bucket=c.raw + "-archive", Key=archive_key(other), VersionId=ref.version_id)
        assert not await _starts(c, c.cfg)
        await c.db.owner.execute("UPDATE document_version SET chunk_archive_uri = NULL, chunk_archive_version_id = NULL, chunk_archive_sha256 = NULL")  # README 3절
        assert await _starts(c, c.cfg)
    company(check)


async def _starts(c: Company, cfg: Config) -> bool:
    try:
        async with c.running(cfg):
            return True
    except RuntimeError:
        return False


def test_a_lost_original_can_be_accepted(company):
    """최근 게시한 판의 원본 하나가 정말 없는 회사: 확인하고 옮기면 워커가 뜨고 그 문서의 새 판도 게시됨."""
    async def check(c: Company):
        newest = build_original_store(c.cfg).versions(DOC)[0]
        c.s3.delete_object(Bucket=c.raw, Key=f"{DOC}.md", VersionId=newest)
        assert not await _starts(c, c.cfg)
        with pytest.raises(MoveError, match=newest):
            await c.move(c.cfg, {"original": c.folders["original"]})
        assert not await _starts(c, c.cfg)  # 확인하지 않은 것은 그대로 막음
        assert await c.move(c.cfg, {"original": c.folders["original"]}, accept_missing=True) == {"original": 6}
        cfg = with_places(c.cfg, {"original": c.folders["original"]})
        async with c.running(cfg) as (pool, task):
            await _publish(c, pool, task, cfg, 0)
    company(check)


def test_only_the_original_was_switched(company):
    """원본과 보관본을 함께 옮기고 환경 변수는 원본만 바꾸면, 되돌리기가 `DATA:ARCHIVE_MISSING` 으로 끝나므로 뜨지 않음."""
    async def check(c: Company):
        await c.move(c.cfg, {"original": c.folders["original"], "archive": c.folders["archive"]})
        assert not await _starts(c, with_places(c.cfg, {"original": c.folders["original"]}))
        assert await _starts(c, with_places(c.cfg, {s: c.folders[s] for s in ("original", "archive")}))
    company(check)


def test_moving_stops_before_the_newest_document(company, monkeypatch):
    """최근 판이 모두 앞 이름의 문서에 있고 옮기다 끊김: 문서도 오래된 것부터라 가장 최근 것이 빠지고 워커가 뜨지 않음."""
    async def check(c: Company):
        other, real = "IT-ZZZ-001", store_move._copy
        async with c.running(c.cfg) as (pool, task):
            await upload(pool, c.s3, c.raw, doc(other, title="다른 문서", start="2020-01-01", body="## 제1조 (기준)\n다른 문서의 글\n"), other)
            await one(task, pool)
            await asyncio.sleep(1.1)  # RustFS 의 시각은 초 단위로 견줌
            for n in range(4):
                await _publish(c, pool, task, c.cfg, n)
        await c.db.owner.execute("UPDATE document_version SET created_at = created_at - interval '1 year' WHERE doc_id = $1", other)
        copied = []

        def broken(source, target, version, at):
            if len({*copied, version.key}) == 2:
                raise StorageTransientError("끊김")
            copied.append(version.key)
            return real(source, target, version, at)
        monkeypatch.setattr(store_move, "_copy", broken)
        with pytest.raises(StorageTransientError):
            await c.move(c.cfg, {"original": c.folders["original"]})
        assert set(copied) == {f"{other}.md"}
        assert not await _starts(c, with_places(c.cfg, {"original": c.folders["original"]}))
    company(check)


def test_deleted_names_do_not_stop_the_move(company):
    """보관 · 법령 버킷에 지운 표시가 붙은 이름이 있어도 끝까지 옮김. 표시 밑의 판도 고정돼 있으면 S3 에서는 읽히므로 옮김."""
    async def check(c: Company):
        low = (await c.pins_of("v1.0"))["version_id"]
        for bucket, key in ((c.raw + "-archive", archive_key(uuid4())), (c.raw + "-archive", archive_key(low)), (c.raw + "-law", "law/a/1.json")):
            if key != archive_key(low):
                c.s3.put_object(Bucket=bucket, Key=key, Body=b"{}")
            c.s3.delete_object(Bucket=bucket, Key=key)
        assert await c.move(c.cfg, {"archive": c.folders["archive"], "law": c.folders["law"]}) == {"archive": 2, "law": 1}
        pin = await c.pins_of("v1.0")
        assert build_archive_store(with_places(c.cfg, {"archive": c.folders["archive"]})).storage.find(archive_key(low), pin["chunk_archive_version_id"])
    company(check)


def test_law_that_is_not_in_the_store_is_told(company):
    async def check(c: Company):
        for uri in (f"s3://{c.raw}-law/law/none/1.json", "store://law/law/none/2.json"):
            await c.db.owner.execute("INSERT INTO data_sync_log (sync_kind, source_key, raw_uri, changed_count, status) VALUES ('law_sync', 'x', $1, 1, 'synced')", uri)
        with pytest.raises(MoveError, match="없는 것이 2개.*law/none/1.json.*law/none/2.json"):
            await c.move(c.cfg, {"law": c.folders["law"]})
        assert await c.move(c.cfg, {"law": c.folders["law"]}, accept_missing=True) == {"law": 0}
    company(check)


def test_law_addresses_follow(company):
    async def check(c: Company):
        owner, key = c.db.owner, "law/LAW-API-001872/20261208-285279.json"
        assert build_law_raw_store(c.cfg).put_once(key, b"{}") == f"store://law/{key}"
        old = f"s3://{c.raw}-law/{key}"
        law = await owner.fetchval("INSERT INTO law_reference (doc_code, law_version, title, category, effective_from, source_type, raw_uri, content_markdown, status)"
                                   " VALUES ('LAW-API-001872', '20261208-285279', '시험법', '노무', '2026-12-08', 'api', $1, '글', 'active') RETURNING law_version_id", old)
        other = await owner.fetchval("INSERT INTO data_sync_log (sync_kind, source_key, raw_uri, changed_count, status) VALUES ('law_sync', 'other', 's3://elsewhere/a.json', 1, 'synced') RETURNING sync_id")
        log = await owner.fetchval("INSERT INTO data_sync_log (sync_kind, source_key, raw_uri, changed_count, status) VALUES ('law_sync', 'x', $1, 1, 'synced') RETURNING sync_id", old)
        assert await c.move(c.cfg, {"law": c.folders["law"]}) == {"law": 1}
        assert await owner.fetchval("SELECT raw_uri FROM law_reference WHERE law_version_id = $1", law) == f"store://law/{key}"
        assert [await owner.fetchval("SELECT raw_uri FROM data_sync_log WHERE sync_id = $1", i) for i in (log, other)] == [f"store://law/{key}", "s3://elsewhere/a.json"]
        assert build_law_raw_store(with_places(c.cfg, {"law": c.folders["law"]})).storage.read(key) == b"{}"
    company(check)


def test_command_line(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("RAW_BUCKET", "raw")
    for wrong in ("audit=s3://x", "original", "lineage=file:///x"):  # 옮기지 않는 공간
        with pytest.raises(SystemExit):
            asyncio.run(store_move.main(["--to", wrong]))
    for wrong in ([], ["gone", *BY], ["gone", DOC], ["gone", DOC, "--by", "kim@example.com"], ["--accept-missing", "gone", DOC, *BY], ["--to", "original=s3://new", "gone", DOC, *BY]):
        with pytest.raises(SystemExit):
            asyncio.run(store_move.main(wrong))
    monkeypatch.delenv("RAW_BUCKET")
    assert asyncio.run(store_move.main(["--to", "original=s3://new"])) == 1 and "옮기지 못함" in capsys.readouterr().err


def test_an_imported_document_moves_and_the_worker_starts_again(company, tmp_path, monkeypatch, job_logs):
    async def check(c: Company):
        folder = tmp_path / "예전 문서"
        folder.mkdir()
        await c.db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('auto_classify', $1::jsonb)", DEFAULTS["auto_classify"].model_dump_json())
        (folder / "안내.md").write_text("# 안내\n\n옮길 글이다.\n", encoding="utf-8")
        for name, value in {"DATABASE_URL": c.db.dsn("rag_pipeline"), "RAW_BUCKET": c.raw, "S3_ENDPOINT_URL": c.cfg.s3_endpoint_url}.items():
            monkeypatch.setenv(name, value)
        assert await batch_import.main([str(folder), "--share", "자료실", "--by", str(FIN), "--apply"]) == 0
        async with c.running(c.cfg) as (pool, task):
            await one(task, pool)
        await c.db.owner.execute("UPDATE document_version SET version_status = 'active' WHERE version_status = 'pending_review'")  # 시작 확인은 게시한 판을 봄
        assert (await c.move(c.cfg, {"original": c.folders["original"]}))["original"] == 8
        with pytest.raises(RuntimeError, match="store_move"):
            async with c.running(with_places(c.cfg, {"original": f"s3://{c.raw}-second"})):
                pass
        moved = with_places(c.cfg, {"original": c.folders["original"]})
        async with c.running(moved):
            pass
        monkeypatch.setenv("RAW_BUCKET", "")
        monkeypatch.setenv("ORIGINAL_STORE", c.folders["original"])
        before = await c.db.owner.fetchval("SELECT count(*) FROM document_intake")
        assert await batch_import.main([str(folder), "--share", "자료실", "--by", str(FIN), "--apply"]) == 0  # 옮긴 자리에서도 같은 파일을 알아봄
        assert await c.db.owner.fetchval("SELECT count(*) FROM document_intake") == before
    company(check)

"""저장소 이관(`rag_pipeline.store_move`)과, 옮기지 않고 설정만 바꾼 저장소로는 워커가 뜨지 않는 것. S3 는 실제 RustFS."""
import asyncio
import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from storage_fakes import prepare_folder
from test_api_rate_limits import FIN, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, PURGE, archived_fixture, current_chunks, enqueue, one, outcome, prepare, shift_to_middle, tokenizer, upload, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import store_move, worker
from rag_pipeline.config import Config
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.storage import StorageTransientError, UploadReservation, archive_key, build_archive_store, build_law_raw_store, build_original_store
from rag_pipeline.store_move import MoveError, check_recent_originals, move, with_places

__all__ = ["tokenizer"]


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
            yield pool, worker.Worker(pool, original, CountingEmbedder(), self.tokenizer, archive_store=archive)

    async def move(self, cfg: Config, urls: dict[str, str], **options) -> dict[str, int]:
        conn = await asyncpg.connect(self.db.dsn("rag_pipeline"))
        try:
            return await move(conn, cfg, urls, **options)
        finally:
            await conn.close()

    async def pins(self):
        return await self.db.owner.fetch("SELECT version_id, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256 FROM document_version ORDER BY 1")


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
    async with PgIntake(pool).upload_session(j.job_id) as session:
        await session.reserve(j.job_id, DOC, uploader=j.uploader, new_doc=False, trace_id=j.trace_id, reservation=Reservation(j.intake_id, "official_policy", []))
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
        assert back.versions(DOC) == in_folder and len({v.place for v in back.storage.versions(f"{DOC}.md")}) == 2  # 새로 옮긴 것은 하나뿐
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
            copied.append(args[2])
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
        still_there, purged = build_original_store(c.cfg).versions(DOC)[-2:]  # 퇴사자 폐기로 지웠다고 적은 원본 둘. 하나는 지우지 못하고 남음
        c.s3.delete_object(Bucket=c.raw, Key=f"{DOC}.md", VersionId=purged)
        await owner.execute("UPDATE document_intake SET original_purged_at = now() WHERE object_version_id = ANY($1)", [still_there, purged])
        with pytest.raises(MoveError, match=f"없는 것이 1개.*IT-FIN-977 {gone}"):
            await c.move(c.cfg, second)
        caplog.clear()
        assert await c.move(c.cfg, second, accept_missing=True) == {"original": 5}
        assert [r.args[1] for r in caplog.records if getattr(r, "event", "") == "store_move.purged_left"] == [1]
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
    monkeypatch.delenv("RAW_BUCKET")
    assert asyncio.run(store_move.main(["--to", "original=s3://new"])) == 1 and "옮기지 못함" in capsys.readouterr().err

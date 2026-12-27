"""분기 이관 `archive_quarters` 를 실제 `rag_batch` 계정과 Object Lock 버킷으로: 되읽어 같은 것을 확인한 뒤에만 떼고, 어디서 끊겨도 이어짐."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from time import monotonic
from uuid import uuid4

import asyncpg
import pytest
from botocore.exceptions import ClientError
from jobs_common import caller
from quarters_common import add_audit, add_feedback, add_partition, index_of, name_of, rebuild_partitions, start_of
from test_api_rate_limits import http, isolated_db, role_pool, user
from test_ingest_reservation_recovery import rustfs

from rag_api import main
from rag_pipeline.jobs import __main__ as jobs, archive, quarters
from rag_pipeline.parquet_file import ParquetWriter, count_content, file_sha256, read_metadata, read_rows
from rag_pipeline.storage import AuditArchive, FolderStorage, StorageAccessError, StorageTransientError, audit_archive, store_uri
from rag_shared.auth_context import get_auth_context
from rag_shared.current_version import KST

NOW = index_of(datetime.now(KST))
OLD, NEXT = NOW - 6, NOW - 5  # 4분기를 두면 이 둘이 넘음
ATTACHED = "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = $1::text::regclass AND inhrelid::regclass::text !~ '_default$' ORDER BY 1"
CHECKPOINT = "SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'parquet_archive_' || $1"


@pytest.fixture
def scenario(monkeypatch, capsys):
    """`scenario(async (owner, call, s3, bucket, db))`. 지난 두 분기에 감사 셋씩, 신고 하나씩."""
    def run(work, *, lock=True, versions=True):
        async def go(s3):
            bucket = "audit-" + uuid4().hex
            s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=lock)
            if versions and not lock:
                s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
            monkeypatch.setenv("AUDIT_ARCHIVE_STORE", f"s3://{bucket}")
            async with isolated_db() as db:
                await rebuild_partitions(db.owner, OLD, NOW + 2)
                for index in (OLD, NEXT):
                    await add_audit(db.owner, start_of(index), 3)
                    await add_feedback(db.owner, start_of(index))
                await work(db.owner, caller(db, monkeypatch, capsys), s3, bucket, db)

        with rustfs() as (s3, _):
            monkeypatch.setenv("S3_ENDPOINT_URL", s3.meta.endpoint_url)
            monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
            monkeypatch.setenv("RAW_BUCKET", "raw")
            asyncio.run(go(s3))
    return run


def files(s3, bucket) -> dict[str, int]:
    """이름 → 판의 수."""
    counted = {}
    for item in s3.list_object_versions(Bucket=bucket).get("Versions", ()):
        counted[item["Key"]] = counted.get(item["Key"], 0) + 1
    return counted


async def attached(owner, table="auth_audit_log") -> list[str]:
    return [row[0].removeprefix(f"{table}_") for row in await owner.fetch(ATTACHED, table)]


async def verified(owner, partition) -> bool | None:
    text = await owner.fetchval(CHECKPOINT, partition)
    return text and json.loads(text)["row_count_verified"]


ALL = [name_of(i) for i in range(OLD, NOW + 3)]
KEPT = [name_of(i) for i in range(NOW - 4, NOW + 3)]
MOVED = {f"{folder}/{name_of(i)}.parquet": 1 for folder in ("audit", "feedback") for i in (OLD, NEXT)}


def test_old_quarters_move_once_and_cannot_be_deleted(scenario, tmp_path):
    async def work(owner, call, s3, bucket, db):
        await add_feedback(owner, start_of(OLD), "like", "open")  # 좋아요는 붙잡지 않음
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        assert await attached(owner) == await attached(owner, "answer_feedback") == KEPT and files(s3, bucket) == MOVED
        partition = f"auth_audit_log_{name_of(OLD)}"
        record = json.loads(await owner.fetchval(CHECKPOINT, partition))
        key = f"audit/{name_of(OLD)}.parquet"
        assert record["uri"] == f"store://audit/{key}" and record["rows"] == 3 and record["detached_at"]
        path = tmp_path / "file"
        s3.download_file(bucket, key, str(path), ExtraArgs={"VersionId": record["version_id"]})
        assert file_sha256(path) == record["file_sha256"]
        assert count_content(path).sha256 == record["content_sha256"] and read_metadata(path)["from"] == start_of(OLD).isoformat()
        ids = {row["log_id"] for rows in read_rows(path) for row in rows}
        assert ids == {str(row[0]) for row in await owner.fetch(f"SELECT log_id FROM {partition}")}  # 뗀 표는 DBA 가 지울 때까지 남음
        head = s3.head_object(Bucket=bucket, Key=key, VersionId=record["version_id"])
        assert head["ObjectLockMode"] == "COMPLIANCE" and head["ObjectLockRetainUntilDate"] > datetime.now(KST).replace(year=datetime.now(KST).year + 3, day=1)
        for bypass in (False, True):
            with pytest.raises(ClientError):
                s3.delete_object(Bucket=bucket, Key=key, VersionId=record["version_id"], BypassGovernanceRetention=bypass)
        assert await call("archive_quarters") == (jobs.OK, 0, 0) and files(s3, bucket) == MOVED
    scenario(work)


def test_the_screens_show_the_quarters_that_are_left(scenario):
    async def work(owner, call, s3, bucket, db):
        left = await add_feedback(owner, start_of(NOW - 4), status="open")
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        async with role_pool(db, "rag_app") as pool:
            app = main.create_app()
            app.state.pool, app.state.active_pack, app.state.split_version = pool, "it_service", lambda version: {}
            app.dependency_overrides[get_auth_context] = lambda: user(role="ADMIN")
            async with http(app) as api:
                shown = await api.get("/admin/v1/feedback")
                assert shown.status_code == 200 and [f["feedback_id"] for f in shown.json()["feedback"]] == [str(left)]
                first, until = start_of(NOW - 4).date(), start_of(NOW - 4).date() + timedelta(days=30)
                for start, status in ((first, 200), (first - timedelta(days=1), 422)):
                    answer = await api.get("/admin/v1/audit-logs", params={"from": start.isoformat(), "to": until.isoformat()})
                    assert answer.status_code == status, answer.text
    scenario(work)


def test_without_an_old_quarter_no_store_is_needed(scenario, monkeypatch):
    async def work(owner, call, s3, bucket, db):
        monkeypatch.delenv("AUDIT_ARCHIVE_STORE")
        assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0)
        await rebuild_partitions(owner, NOW - 4, NOW + 2)
        assert await call("archive_quarters") == (jobs.OK, 0, 0)
    scenario(work)


class Cut(Exception):
    """그 자리에서 죽은 것."""


def cut_at(monkeypatch, where: str) -> None:
    async def saved_then_cut(conn, found, content):
        raise Cut

    async def undone(conn, found, content, real=archive._detach):
        async with conn.transaction():
            await real(conn, found, content)
            raise Cut

    def put_then_cut(self, *args, real=AuditArchive.put):
        real(self, *args)
        raise Cut

    def cut(self, *args):
        raise Cut
    target, name, change = {
        "before_upload": (AuditArchive, "put", cut), "after_upload": (AuditArchive, "put", put_then_cut),
        "after_record": (archive, "_detach", saved_then_cut), "before_commit": (archive, "_detach", undone)}[where]
    monkeypatch.setattr(target, name, change)


@pytest.mark.parametrize("where", ["before_upload", "after_upload", "after_record", "before_commit"])
def test_a_run_cut_anywhere_is_finished_by_the_next(scenario, monkeypatch, where):
    async def work(owner, call, s3, bucket, db):
        with monkeypatch.context() as patch:
            cut_at(patch, where)
            assert await call("archive_quarters") == (jobs.FAILED, 0, 0)
        assert await attached(owner) == ALL
        assert await verified(owner, f"auth_audit_log_{name_of(OLD)}") is (True if where in ("after_record", "before_commit") else None)
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        assert files(s3, bucket) == MOVED and await attached(owner) == KEPT  # 앞에서 올린 파일을 그대로 씀
    scenario(work)


def test_a_report_changed_after_the_check_is_archived_again(scenario, monkeypatch):
    async def work(owner, call, s3, bucket, db):
        real, partition = archive._detach, f"answer_feedback_{name_of(OLD)}"

        async def changed_before(conn, found, content):
            if found.partition == partition:
                reviewer = await asyncpg.connect(db.root._replace(path=f"/{db.name}").geturl())  # 작업은 다른 이벤트 루프에서 돎
                await reviewer.execute(f"UPDATE {partition} SET resolution_note = '나중에 고침'")
                await reviewer.close()
            await real(conn, found, content)
        with monkeypatch.context() as patch:
            patch.setattr(archive, "_detach", changed_before)
            assert await call("archive_quarters") == (jobs.FAILED, 3, 1)
        assert name_of(OLD) in await attached(owner, "answer_feedback") and await verified(owner, partition) is False
        with pytest.raises(asyncpg.RaiseError):  # 낡은 확인으로는 뗄 수 없음
            await owner.fetchval("SELECT fn_detach_archived_partition('answer_feedback', $1)", name_of(OLD))
        assert await call("archive_quarters") == (jobs.OK, 1, 0)
        assert files(s3, bucket) == MOVED | {f"feedback/{name_of(OLD)}.parquet": 2} and await verified(owner, partition)
    scenario(work)


def test_a_quarter_with_reports_in_progress_stays_and_is_told(scenario, caplog):
    async def work(owner, call, s3, bucket, db):
        waiting = await add_feedback(owner, start_of(OLD), status="in_review")
        with caplog.at_level(logging.INFO):
            assert await call("archive_quarters") == (jobs.OK, 3, 0)
        assert await attached(owner, "answer_feedback") == [name_of(OLD), *KEPT]
        told = [r.getMessage() for r in caplog.records if getattr(r, "event", None) == "archive.feedback_open"]
        assert told == [f"처리가 끝나지 않은 신고 1건이 있어 answer_feedback_{name_of(OLD)} 을 남겨 둠"] and str(waiting) not in caplog.text
        await owner.execute("UPDATE answer_feedback SET review_status = 'dismissed' WHERE feedback_id = $1", waiting)
        assert await call("archive_quarters") == (jobs.OK, 1, 0)
    scenario(work)


def test_a_file_with_one_changed_row_or_a_weak_lock_never_detaches(scenario, monkeypatch, tmp_path):
    async def work(owner, call, s3, bucket, db):
        real = AuditArchive.put

        def swapped(self, key, path, now):
            other = tmp_path / "other"
            found = list(read_rows(path))
            found[0][0]["created_at"] += timedelta(microseconds=1)
            columns = {name: {"created_at": "time", "resolved_at": "time", "golden_candidate_at": "time", "cited_chunk_ids": "texts",
                              "cited_version_ids": "texts", "is_golden_candidate": "bool"}.get(name, "text") for name in found[0][0]}
            with ParquetWriter(other, columns, {}) as out:
                out.write(found[0])
            return real(self, key, other, now)

        def governed(self, key, path, now):
            body = path.read_bytes()
            answer = s3.put_object(Bucket=bucket, Key=key, Body=body, ObjectLockMode="GOVERNANCE", ObjectLockRetainUntilDate=now + timedelta(days=2000))
            return archive.VersionRef(store_uri("audit", key), answer["VersionId"])

        def broken(self, key, path, now):
            (tmp_path / "broken").write_bytes(path.read_bytes()[:-20])
            return real(self, key, tmp_path / "broken", now)
        for put in (swapped, governed, broken):
            with monkeypatch.context() as patch:
                patch.setattr(AuditArchive, "put", put)
                assert await call("archive_quarters") == (jobs.FAILED, 0, 3)  # 감사는 앞 분기가 막히면 뒤도 하지 않음, 신고는 분기마다
            assert await attached(owner) == ALL and not await verified(owner, f"auth_audit_log_{name_of(OLD)}")
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
    scenario(work)


@pytest.mark.parametrize("versions", [True, False])
def test_a_store_that_lets_us_delete_is_refused(scenario, monkeypatch, versions):
    async def work(owner, call, s3, bucket, db):
        assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0)
        assert await attached(owner) == ALL and not any(name.endswith(".parquet") for name in files(s3, bucket))
        monkeypatch.setattr(audit_archive, "can_delete_own", lambda storage: False)  # 지우기 권한을 뺀 계정
        assert await call("archive_quarters") == ((jobs.OK, 4, 0) if versions else (jobs.MISCONFIGURED, 0, 0))
        for name in ("RAW_BUCKET", "LAW_RAW_BUCKET", "LINEAGE_LAKE_BUCKET", "CHUNK_ARCHIVE_BUCKET"):
            with monkeypatch.context() as patch:
                patch.setenv(name, bucket)
                await owner.execute(f"DROP TABLE IF EXISTS auth_audit_log_{name_of(OLD)}")
                await add_partition(owner, "auth_audit_log", name_of(OLD), start_of(OLD), start_of(NEXT))
                assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0)
    scenario(work, lock=False, versions=versions)


def test_a_folder_is_taken_only_when_this_account_cannot_delete_in_it(scenario, monkeypatch, tmp_path):
    root = tmp_path / "audit"
    (root / ".staging").mkdir(parents=True)
    (root / ".rag-store").write_text("audit\n")
    kept = lambda: sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and not p.name.startswith("."))  # noqa: E731

    def denied(self, versions):  # 지우기를 막는 파일 서버. 폴더의 쓰기 권한을 빼면 새 파일도 못 써서 흉내 냄
        raise StorageAccessError("not permitted", cause_name="PermissionError")

    async def work(owner, call, s3, bucket, db):
        monkeypatch.setenv("AUDIT_ARCHIVE_STORE", f"file://{root}")
        for _ in range(2):
            assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0) and kept() == []
        assert await attached(owner) == ALL
        monkeypatch.setattr(FolderStorage, "delete", denied)
        with monkeypatch.context() as patch:
            cut_at(patch, "before_upload")
            assert await call("archive_quarters") == (jobs.FAILED, 0, 0)
        assert await call("archive_quarters") == (jobs.OK, 4, 0) and await attached(owner) == KEPT
        probes = [name for name in kept() if name.startswith("rag-delete-probe")]
        assert len(probes) == 1 and len(kept()) == 5  # 여러 번 돌아도 확인용 파일은 하나
        record = json.loads(await owner.fetchval(CHECKPOINT, f"auth_audit_log_{name_of(OLD)}"))
        assert record["uri"] == f"store://audit/audit/{name_of(OLD)}.parquet" and record["locked_until"] is None
        assert count_content(root / "audit" / name_of(OLD) / f"{record['version_id']}.parquet").sha256 == record["content_sha256"]
        assert not list((root / ".staging").iterdir())
        (root / ".rag-store").write_text("original\n")  # 다른 공간의 폴더
        await owner.execute(f"DROP TABLE auth_audit_log_{name_of(OLD)}")
        await add_partition(owner, "auth_audit_log", name_of(OLD), start_of(OLD), start_of(NEXT))
        assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0)
    scenario(work)


def test_a_failing_store_leaves_everything_attached(scenario, monkeypatch, caplog):
    async def work(owner, call, s3, bucket, db):
        def down(self, *args):
            raise StorageTransientError("no answer", cause_name="ConnectTimeoutError")
        with monkeypatch.context() as patch:
            patch.setattr(AuditArchive, "put", down)
            assert await call("archive_quarters") == (jobs.FAILED, 0, 3)
        assert {r.code for r in caplog.records if getattr(r, "event", None) == "archive.quarter_failed"} == {"ConnectTimeoutError"}
        assert await attached(owner) == ALL
    scenario(work)


@asynccontextmanager
async def long_read(db):
    reader = await asyncpg.connect(db.dsn("rag_app"))
    try:
        async with reader.transaction():
            await reader.fetchval("SELECT count(*) FROM auth_audit_log")
            yield
    finally:
        await reader.close()


def test_a_long_read_makes_it_step_back_and_logins_go_on(scenario):
    async def work(owner, call, s3, bucket, db):
        app = await asyncpg.connect(db.dsn("rag_app"))
        slowest = 0.0
        try:
            async with long_read(db):
                running = asyncio.create_task(call("archive_quarters"))
                while not running.done():
                    started = monotonic()
                    await app.execute("INSERT INTO auth_audit_log (action, detail_json) VALUES ('doc_view', '{}')")
                    slowest = max(slowest, monotonic() - started)
                    await asyncio.sleep(0.02)
                assert await running == (jobs.FAILED, 2, 1)  # 신고는 옮김
        finally:
            await app.close()
        assert 1 < slowest < 5 and await attached(owner) == ALL
        assert await call("archive_quarters") == (jobs.OK, 2, 0) and files(s3, bucket) == MOVED
    scenario(work)


def test_what_it_cannot_move_is_told(scenario, caplog):
    async def work(owner, call, s3, bucket, db):
        await add_audit(owner, start_of(OLD) - timedelta(days=1), 2)
        assert await call("archive_quarters") == (jobs.FAILED, 4, 1)
        assert "보관 분기를 넘은 2줄이 auth_audit_log_default 에 있어" in caplog.text
        caplog.clear()
        await owner.execute("DELETE FROM auth_audit_log_default")
        assert await call("archive_quarters") == (jobs.OK, 0, 0) and "7일" not in caplog.text
        await owner.execute("UPDATE pipeline_checkpoint SET last_processed_at = now() - interval '8 days'")  # 확인한 때는 상관없음
        assert await call("archive_quarters") == (jobs.OK, 0, 0) and "7일" not in caplog.text
        await owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || jsonb_build_object('detached_at', now() - interval '8 days')")
        await owner.execute(f"DROP TABLE auth_audit_log_{name_of(OLD)}")  # DBA 가 지움
        assert await call("archive_quarters") == (jobs.OK, 0, 0)
        assert f"뗀 지 7일이 넘은 표가 남아 있음(DBA 가 지움): answer_feedback_{name_of(OLD)}, answer_feedback_{name_of(NEXT)}, auth_audit_log_{name_of(NEXT)}" in caplog.text
    scenario(work)


def test_a_table_detached_without_our_check_is_not_to_be_dropped(scenario, monkeypatch, caplog):
    async def work(owner, call, s3, bucket, db):
        first, second = (f"auth_audit_log_{name_of(i)}" for i in (OLD, NEXT))
        with monkeypatch.context() as patch:
            cut_at(patch, "after_record")  # 확인한 기록만 있고 떼지는 못함
            assert await call("archive_quarters") == (jobs.FAILED, 0, 0)
        for name in (first, second):  # DBA 가 손으로 뗌
            await owner.execute(f"ALTER TABLE auth_audit_log DETACH PARTITION {name}")
        await owner.execute("UPDATE pipeline_checkpoint SET last_processed_at = now() - interval '30 days'")
        assert await call("archive_quarters") == (jobs.FAILED, 2, 2)
        assert f"지우지 말 것: {first}, {second}" in caplog.text and "7일" not in caplog.text
    scenario(work)


def test_a_quarter_made_again_never_replaces_the_archived_file(scenario, caplog):
    async def work(owner, call, s3, bucket, db):
        name = f"auth_audit_log_{name_of(OLD)}"
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        record = await owner.fetchval(CHECKPOINT, name)
        # 뗀 표를 그대로 다시 붙이면 파일을 다시 확인하고 뗌
        await owner.execute(f"ALTER TABLE auth_audit_log ATTACH PARTITION {name} FOR VALUES FROM ('{start_of(OLD).isoformat()}') TO ('{start_of(NEXT).isoformat()}')")
        assert await call("archive_quarters") == (jobs.OK, 1, 0) and files(s3, bucket) == MOVED
        await owner.execute(f"DROP TABLE {name}")
        await add_partition(owner, "auth_audit_log", name_of(OLD), start_of(OLD), start_of(NEXT))
        await add_audit(owner, start_of(OLD))
        for _ in range(2):
            assert await call("archive_quarters") == (jobs.FAILED, 0, 1) and files(s3, bucket) == MOVED
        now, then = json.loads(await owner.fetchval(CHECKPOINT, name)), json.loads(record)
        assert now.pop("detached_at") > then.pop("detached_at") and now == then and name_of(OLD) in await attached(owner)
        assert [r.code for r in caplog.records if getattr(r, "event", None) == "archive.quarter_failed"] == ["QuarterRebuilt"] * 2
    scenario(work)


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), asyncpg.InsufficientPrivilegeError("no")], ids=["disk", "db"])
def test_an_unexpected_error_costs_only_its_own_quarter(scenario, monkeypatch, caplog, error):
    async def work(owner, call, s3, bucket, db):
        real, bad = archive.write_quarter, f"answer_feedback_{name_of(OLD)}"

        async def failing(conn, found, path):
            if found.partition == bad:
                raise error
            return await real(conn, found, path)
        monkeypatch.setattr(archive, "write_quarter", failing)
        assert await call("archive_quarters") == (jobs.FAILED, 3, 1)
        assert [r.getMessage() for r in caplog.records if getattr(r, "event", None) == "archive.quarter_failed"] == [f"{bad} 을 옮기지 못함"]
    scenario(work)


def test_a_lost_connection_ends_the_run(scenario, monkeypatch):
    async def work(owner, call, s3, bucket, db):
        async def lost(conn, found, path):
            conn.terminate()
            raise ConnectionResetError
        monkeypatch.setattr(archive, "write_quarter", lost)
        assert await call("archive_quarters") == (jobs.FAILED, 0, 0)
    scenario(work)


def test_a_frozen_run_lets_go_of_the_audit_table(scenario, monkeypatch):
    async def work(owner, call, s3, bucket, db):
        real = asyncpg.Connection.fetchval

        async def frozen(self, query, *args, **more):
            answer = await real(self, query, *args, **more)
            if "fn_detach_archived_partition" in query:
                await asyncio.sleep(6)
            return answer
        monkeypatch.setattr(asyncpg.Connection, "fetchval", frozen)
        monkeypatch.setattr(quarters, "FROZEN_TIMEOUT", "1s")
        running = asyncio.create_task(call("archive_quarters"))
        app = await asyncpg.connect(db.dsn("rag_app"))
        slowest = 0.0
        while not running.done():
            started = monotonic()
            await app.execute("INSERT INTO auth_audit_log (action, detail_json) VALUES ('doc_view', '{}')")
            slowest = max(slowest, monotonic() - started)
            await asyncio.sleep(0.02)
        await app.close()
        assert (await running)[0] == jobs.FAILED and 0.5 < slowest < 3 and await attached(owner) == ALL
    scenario(work)


def test_golden_candidates_that_leave_are_counted(scenario, caplog):
    async def work(owner, call, s3, bucket, db):
        await owner.execute("UPDATE answer_feedback SET is_golden_candidate = true, golden_candidate_at = now()")
        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        told = [r.getMessage() for r in caplog.records if getattr(r, "event", None) == "archive.golden_moved"]
        assert told == [f"answer_feedback_{name_of(i)} 의 Golden 후보 1건은 이제 내보내기에 나오지 않음" for i in (OLD, NEXT)]
    scenario(work)


def test_a_wrong_address_is_told_before_anything_is_due(scenario, monkeypatch):
    async def work(owner, call, s3, bucket, db):
        assert await call("archive_quarters") == (jobs.OK, 4, 0) and await call("archive_quarters") == (jobs.OK, 0, 0)
        monkeypatch.setenv("AUDIT_ARCHIVE_STORE", "s3://no/such")
        assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0)
        monkeypatch.setenv("AUDIT_ARCHIVE_STORE", "s3://no-such-bucket")
        assert await call("archive_quarters") == (jobs.FAILED, 0, 0)
    scenario(work)


def test_another_owner_stops_it_before_an_upload(scenario):
    async def work(owner, call, s3, bucket, db):
        await owner.execute(f"ALTER TABLE auth_audit_log_{name_of(NOW)} OWNER TO postgres")
        assert await call("archive_quarters") == (jobs.MISCONFIGURED, 0, 0) and files(s3, bucket) == {}
    scenario(work)

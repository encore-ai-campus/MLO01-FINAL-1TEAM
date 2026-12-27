"""부를 때만 도는 작업 `audit_report`: 떼어 낸 분기는 장기 보관의 파일에서, 붙어 있는 분기는 DB 에서 읽어 같은 표를 만드는지. 실제 `rag_batch` 계정과 Object Lock 버킷."""
import csv
import json
import re
from datetime import timedelta
from uuid import UUID

import pytest
from quarters_common import add_partition, name_of, start_of
from test_jobs_archive import NEXT, NOW, OLD, scenario  # noqa: F401 (고정물)

from rag_pipeline.jobs import __main__ as jobs, audit_report
from rag_pipeline.storage import AuditArchive
from rag_shared.current_version import KST, today_kst

FIRST = start_of(OLD).date()
PEOPLE = [UUID(int=0x700 + n) for n in range(3)]


async def add(owner, at, action, person=None, **detail):
    if person:
        await owner.execute("INSERT INTO user_account (user_id, login_id, name, role, status) VALUES ($1, $2, '시험', 'employee', 'inactive') ON CONFLICT DO NOTHING", person, str(person))
    await owner.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json, created_at) VALUES ($1, $2, $3::jsonb, $4)", action, person, json.dumps(detail, ensure_ascii=False), at)


def read(path) -> list[tuple]:
    with path.open(encoding="utf-8") as file:
        head, *rows = map(tuple, csv.reader(file))
    assert head == ("month", "source", "kind", "detail", "count", "people")
    return rows


def month(at) -> str:
    return f"{at.astimezone(KST):%Y-%m}"


def test_the_report_is_the_same_before_and_after_the_quarters_are_detached(scenario, tmp_path):  # noqa: F811
    async def work(owner, call, s3, bucket, db):
        edge = start_of(OLD) + timedelta(days=40)
        edge = edge.replace(day=1, hour=0, minute=0)  # 한국 0시: UTC 로는 앞 달
        for person in (*PEOPLE, PEOPLE[0]):
            await add(owner, edge, "acl_denied", person, reason="dept_forbidden", doc_id="T-HR")
        await add(owner, edge - timedelta(seconds=1), "acl_denied", None, reason="손으로 적은 글")
        for person in PEOPLE[:2]:  # 둘이면 사람 수의 칸을 비움
            await add(owner, start_of(NEXT), "doc_view", person, security_level="B")
        await add(owner, start_of(NOW), "login", PEOPLE[0])
        ask = ("--from", FIRST.isoformat(), "--to", today_kst().isoformat(), "--out")
        code, lines, failed = await call("audit_report", *ask, str(tmp_path / "before.csv"))
        before = read(tmp_path / "before.csv")
        assert (code, lines, failed) == (jobs.OK, len(before), 0)
        assert (month(edge), "audit", "acl_denied", "dept_forbidden", "4", "3") in before
        assert (month(edge - timedelta(days=1)), "audit", "acl_denied", "other", "1", "") in before  # 달의 경계는 한국 0시, 모르는 까닭의 글은 안 나감
        assert (month(start_of(NEXT)), "audit", "doc_view", "B", "2", "") in before and (month(start_of(OLD)), "feedback", "error_report", "resolved", "1", "") in before

        assert await call("archive_quarters") == (jobs.OK, 4, 0)
        for table in ("auth_audit_log", "answer_feedback"):  # DBA 가 뗀 표까지 지운 뒤
            for row in await owner.fetch("SELECT relname FROM pg_class WHERE relkind = 'r' AND NOT relispartition AND relname ~ ('^' || $1 || '_[0-9]{4}_q')", table):
                await owner.execute(f"DROP TABLE {row[0]}")
        assert (await call("audit_report", *ask, str(tmp_path / "after.csv")))[0] == jobs.OK
        assert read(tmp_path / "after.csv") == before
        text = (tmp_path / "after.csv").read_text()
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text) and "T-HR" not in text and "손으로" not in text
        assert (tmp_path / "after.csv").stat().st_mode & 0o777 == 0o600

        day = ("--from", edge.date().isoformat(), "--to", edge.date().isoformat(), "--out", str(tmp_path / "day.csv"))  # 하루도 됨
        assert await call("audit_report", *day) == (jobs.OK, 1, 0) and read(tmp_path / "day.csv") == [(month(edge), "audit", "acl_denied", "dept_forbidden", "4", "3")]
        assert await call("audit_report", *day) == (jobs.MISCONFIGURED, 0, 0)  # 있는 파일은 덮어쓰지 않음
    scenario(work)


def test_a_quarter_that_came_back_with_other_rows_stops_the_report(scenario, tmp_path, caplog):  # noqa: F811
    """옮기고 뗀 분기의 이름으로 파티션이 다시 생기면, 그것만 읽어 옮긴 줄이 말없이 빠지던 것."""
    async def work(owner, call, s3, bucket, db):
        await add(owner, start_of(OLD), "login")
        assert (await call("archive_quarters"))[0] == jobs.OK
        part = f"auth_audit_log_{name_of(OLD)}"
        kept = await owner.fetchval(f"SELECT count(*) FROM {part}")

        async def asked(name):
            return (await call("audit_report", "--from", FIRST.isoformat(), "--to", today_kst().isoformat(), "--out", str(tmp_path / name)))[0]
        await owner.execute(f"ALTER TABLE {part} RENAME TO moved")
        await add_partition(owner, "auth_audit_log", name_of(OLD), start_of(OLD), start_of(OLD + 1))
        await add(owner, start_of(OLD), "login")
        assert kept > 1 and await asked("a.csv") == jobs.MISCONFIGURED and f"옮긴 {part} 이 다른 줄 수로" in caplog.text and not list(tmp_path.iterdir())
        await owner.execute(f"DROP TABLE {part}")
        await owner.execute(f"ALTER TABLE moved RENAME TO {part}")  # 옮긴 그대로 다시 붙인 것은 괜찮음
        await owner.execute(f"ALTER TABLE auth_audit_log ATTACH PARTITION {part} FOR VALUES FROM ('{start_of(OLD).isoformat()}') TO ('{start_of(OLD + 1).isoformat()}')")
        assert await asked("b.csv") == jobs.OK
    scenario(work)


def test_a_report_with_a_hole_is_not_made(scenario, tmp_path, monkeypatch, caplog):  # noqa: F811
    async def work(owner, call, s3, bucket, db):
        out = tmp_path / "out.csv"

        async def refused(first=FIRST, last=None):
            caplog.clear()
            code = (await call("audit_report", "--from", first.isoformat(), "--to", (last or today_kst()).isoformat(), "--out", str(out)))[0]
            assert not list(tmp_path.iterdir())
            return code, caplog.text
        code, said = await refused(FIRST - timedelta(days=1))
        assert code == jobs.MISCONFIGURED and "DB 에도 장기 보관에도 없는 분기" in said and "auth_audit_log_" in said
        assert (await refused(last=today_kst() + timedelta(days=1)))[0] == (await refused(today_kst(), FIRST))[0] == jobs.MISCONFIGURED
        await add(owner, start_of(OLD) - timedelta(hours=1), "login")
        assert (await refused(FIRST - timedelta(days=1)))[0] == jobs.MISCONFIGURED and "auth_audit_log_default" in caplog.text

        assert await call("archive_quarters") == (jobs.FAILED, 4, 1)  # 기본 칸의 줄
        real = AuditArchive.fetch

        def damaged(self, ref, to, kept_since):
            stored = real(self, ref, to, kept_since)
            to.write_bytes(to.read_bytes() + b"x")
            return stored
        with monkeypatch.context() as patch:
            patch.setattr(AuditArchive, "fetch", damaged)
            code, said = await refused()
            assert code == jobs.MISCONFIGURED and "확인 기록과 다릅니다" in said
        with monkeypatch.context() as patch:
            patch.setattr(audit_report.os, "link", lambda *_: (_ for _ in ()).throw(OSError(28, "No space left on device")))
            assert (await refused())[0] == jobs.FAILED
        with monkeypatch.context() as patch:
            patch.delenv("AUDIT_ARCHIVE_STORE")
            code, said = await refused()
            assert code == jobs.MISCONFIGURED and "AUDIT_ARCHIVE_STORE" in said
        await owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"row_count_verified\": false}'")
        assert (await refused())[0] == jobs.MISCONFIGURED
    scenario(work)

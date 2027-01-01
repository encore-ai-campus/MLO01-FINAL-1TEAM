"""지난 해까지의 감사 · 신고 추이를 달마다의 표(CSV)로(부를 때만, 계정 `rag_batch`). 떼어 낸 분기는 DB 에 되살리지 않고 장기 감사 공간의 파일에서 읽음(14차 45줄).

수만 냄: 누가 무엇을 봤는지가 든 파일은 감사 조회이고, 서버 명령은 누가 불렀는지 몰라 그것을 감사에 남길 수 없음(14차 7번).
보고서의 칸은 원문에 없어 우리가 정함. 한 분기라도 읽지 못하면 만들지 않음: 빠진 달이 "없었음"으로 읽힘.
"""
import asyncio
import csv
import json
import os
import tempfile
from argparse import ArgumentParser
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_config
from rag_pipeline.jobs.archive import AUDIT, FEEDBACK, FOLDERS, Record, saved_record
from rag_pipeline.jobs.quarters import Quarter, quarter_at, read_batches, read_quarters, stray_rows
from rag_pipeline.parquet_file import file_sha256, read_rows
from rag_pipeline.storage import AuditArchive, build_audit_archive
from rag_shared.audit import DENIAL_REASONS, RETENTION_TABLES
from rag_shared.current_version import KST, kst_date_range, today_kst
from rag_shared.source_check import SECURITY_LEVELS

COLUMNS = ("month", "source", "kind", "detail", "count", "people")
MIN_PEOPLE = 3  # 사람 수가 이보다 적으면 칸을 비움: 한 줄의 수로 누구인지 짐작되지 않게. 회사가 바꾸는 값이 아님
OTHER = "other"  # 정해 둔 말이 아닌 값: 글이 보고서에 나가지 않게


def arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True, help="첫날 YYYY-MM-DD(한국 날짜)")
    parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True, help="마지막 날(든 채로)")
    parser.add_argument("--out", type=Path, required=True, help="만들 CSV. 있으면 덮어쓰지 않음")


def _known(value: object, words: Iterable[str]) -> str:
    return value if isinstance(value, str) and value in words else OTHER


def _audit_line(row: Mapping[str, Any]) -> tuple[str, str, object]:
    """(종류, 더 나눈 것, 한 사람)."""
    detail = json.loads(row["detail_json"] or "{}")
    if row["action"] == "acl_denied":
        return row["action"], _known(detail.get("reason"), DENIAL_REASONS), row["actor_user_id"]
    if row["action"] == "doc_view":
        return row["action"], _known(detail.get("security_level"), SECURITY_LEVELS), row["actor_user_id"]
    return row["action"], "", row["actor_user_id"]


def _feedback_line(row: Mapping[str, Any]) -> tuple[str, str, object]:
    return row["feedback_type"], row["review_status"], row["user_id"]


LINES = {AUDIT: _audit_line, FEEDBACK: _feedback_line}


@dataclass
class Counts:
    """DB 의 줄과 파일의 줄을 같은 셈으로."""
    start: datetime
    end: datetime
    rows: dict[tuple[str, str, str, str], int] = field(default_factory=lambda: defaultdict(int))
    people: dict[tuple[str, str, str, str], set] = field(default_factory=lambda: defaultdict(set))

    def add(self, table: str, rows: Iterable[Mapping[str, Any]]) -> None:
        for row in rows:
            if self.start <= row["created_at"] < self.end:
                self._add(table, row)

    def _add(self, table: str, row: Mapping[str, Any]) -> None:
        kind, detail, person = LINES[table](row)
        key = (f"{row['created_at'].astimezone(KST):%Y-%m}", FOLDERS[table], kind, detail)
        self.rows[key] += 1
        if person is not None:  # 퇴사자 폐기로 비운 것과 비로그인은 세지 않음
            self.people[key].add(str(person))

    def lines(self) -> list[tuple]:
        return [(*key, count, "" if len(self.people[key]) < MIN_PEOPLE else len(self.people[key])) for key, count in sorted(self.rows.items())]


def _quarters_of(table: str, start: datetime, end: datetime) -> list[Quarter]:
    found, at = [], start
    while at < end:
        found.append(quarter_at(table, at))
        at = found[-1].hi
    return found


async def _refuse_rebuilt(conn, quarter: Quarter) -> None:
    """옮기고 뗀 분기와 같은 이름의 파티션이 다시 있으면 멈춤: 그것만 읽으면 옮긴 줄이 말없이 빠짐."""
    record = await saved_record(conn, quarter)
    if not (record and record.is_detached):
        return
    if await conn.fetchval(f"SELECT count(*) FROM public.{quarter.partition}") != record.rows:
        raise JobConfigError(f"장기 보관으로 옮긴 {quarter.partition} 이 다른 줄 수로 DB 에 다시 있습니다. DBA 가 둘을 맞춘 뒤 다시 부릅니다")


async def _find(conn, table: str, start: datetime, end: datetime) -> dict[Quarter, Record | None]:
    """기간의 분기마다 읽을 곳: DB 에 붙어 있으면 None, 떼어 냈으면 확인 기록."""
    if rows := await stray_rows(conn, table, end, since=start):
        raise JobConfigError(f"그 기간의 {rows}줄이 제 분기가 아니라 {table}_default 에 있습니다. DBA 가 옮긴 뒤 다시 부릅니다")
    here = {quarter.name for quarter in await read_quarters(conn, table)}
    places = {quarter: None if quarter.name in here else await saved_record(conn, quarter) for quarter in _quarters_of(table, start, end)}
    for quarter in places:
        if quarter.name in here:
            await _refuse_rebuilt(conn, quarter)
    if missing := [quarter.partition for quarter, record in places.items() if quarter.name not in here and not (record and record.is_detached)]:
        raise JobConfigError(f"DB 에도 장기 보관에도 없는 분기가 있습니다: {', '.join(missing)}. 기록을 시작한 날 뒤로 --from 을 옮기거나 DBA 에게 물어 주세요")
    return places


async def _count_quarter(conn, quarter: Quarter, counts: Counts) -> None:
    async for rows in read_batches(conn, quarter):
        counts.add(quarter.table, rows)


async def _count_attached(conn, counts: Counts) -> dict[Quarter, Record]:
    """한 시점의 DB: 읽는 동안 떼어지는 분기도 이 시점의 것으로. 떼어 낸 분기를 돌려줌."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        places = {}
        for table in RETENTION_TABLES:
            places |= await _find(conn, table, counts.start, counts.end)
        for quarter in [quarter for quarter, record in places.items() if record is None]:
            await _count_quarter(conn, quarter, counts)
    return {quarter: record for quarter, record in places.items() if record}


async def _read_moved(archive: AuditArchive, quarter: Quarter, record: Record, counts: Counts) -> None:
    with tempfile.TemporaryDirectory(prefix="rag-report-") as folder:  # 0700, 실패해도 지움. 한 번에 파일 하나만
        path = Path(folder) / "quarter.parquet"
        await asyncio.to_thread(archive.fetch, record.ref, path, quarter.hi)
        if await asyncio.to_thread(file_sha256, path) != record.file_sha256:
            raise JobConfigError(f"장기 보관의 {quarter.partition} 파일이 확인 기록과 다릅니다")
        for rows in read_rows(path):
            await asyncio.to_thread(counts.add, quarter.table, rows)


async def _count_moved(moved: dict[Quarter, Record], counts: Counts) -> None:
    if not moved:
        return
    if (archive := build_audit_archive(job_config())) is None:
        raise JobConfigError("떼어 낸 분기를 읽어야 하는데 AUDIT_ARCHIVE_STORE 가 없습니다")
    try:
        await check_or_config_error(archive)
        for quarter, record in moved.items():
            await _read_moved(archive, quarter, record, counts)
    finally:
        archive.close()


def _write(out: Path, lines: list[tuple]) -> None:
    """다 쓴 뒤에만 제 이름이 됨. 이 계정만 읽음."""
    draft = out.with_name(f".{out.name}.part")
    try:
        with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="") as file:
            csv.writer(file).writerows([COLUMNS, *lines])
        os.link(draft, out)  # 그사이 생긴 파일도 덮어쓰지 않음
    finally:
        draft.unlink(missing_ok=True)


@dataclass(frozen=True)
class Asked:
    """명령이 받은 인자(`arguments`)."""
    start: date
    end: date
    out: Path

    def check(self) -> None:
        if not self.start <= self.end <= today_kst():
            raise JobConfigError("--from 은 --to 보다 늦을 수 없고, --to 는 오늘까지입니다")
        if self.out.exists() or not self.out.parent.is_dir():
            raise JobConfigError("--out 의 폴더가 없거나 같은 이름의 파일이 이미 있습니다")


async def audit_report(conn, tally, **asked) -> None:
    report = Asked(**asked)
    report.check()
    counts = Counts(*kst_date_range(report.start, report.end))
    await _count_moved(await _count_attached(conn, counts), counts)
    lines = counts.lines()
    await asyncio.to_thread(_write, report.out, lines)
    tally.done = len(lines)
    tally.more["rows"] = sum(counts.rows.values())

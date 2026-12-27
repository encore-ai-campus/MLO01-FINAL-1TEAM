"""문서 이력 레이크의 작은 파일을 날짜 폴더마다 하나로(계정 `rag_batch`). 스트리밍이 몇 분마다 파일을 하나씩 더해, 두면 이력 하나를 보는 데 수천 개를 엶.

지우는 조건은 하나: 저장소에 올린 합친 파일을 되읽어, 그 안에 줄이 그대로 있는 파일만. 날짜는 조건이 아님(처음부터 다시 읽을 때는 지난 폴더에도 새 파일이 생김).
합친 파일은 넣은 파일의 이름과 줄 수를 메타에 적어 두므로, 끊긴 뒤 다시 부르면 지우기부터 이어짐. 끊긴 동안 두 번 있는 줄은 읽는 쪽이 한 번만 셈(경계 계약 1.3).
"""
import asyncio
import hashlib
import json
import logging
import re
import tempfile
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

from rag_pipeline.jobs import check_or_config_error, job_config
from rag_pipeline.jobs.lineage_lake import has_lake
from rag_pipeline.parquet_file import (
    MEDIA_TYPE,
    BrokenParquet,
    RowsDiffer,
    file_sha256,
    is_broken,
    join_files,
    read_metadata,
    row_count,
    same_pieces,
    stored_shape,
)
from rag_pipeline.reservation_locks import connection_lost
from rag_pipeline.storage import LineageLake, StorageAccessError, StorageError, StorageNotFoundError, build_lineage_lake
from rag_pipeline.storage.lineage_lake import DayFolder
from rag_pipeline.storage.ports import StoredVersion
from rag_shared.current_version import today_kst

log = logging.getLogger(__name__)
MERGED = "merged-"  # 스트리밍이 짓는 이름(compacted-… · part-…)과 겹치지 않음
# 로그에 적어도 되는 이름: 스트리밍과 이 작업이 짓는 것. 무작위 번호와 차례뿐이라 문서 번호나 사람이 들어갈 자리가 없음
UUID = "[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
OUR_NAME = re.compile(rf"(compacted-)?part-{UUID}(-(task-|file-)?[0-9]{{1,9}}){{0,2}}|{MERGED}[0-9a-f]{{32}}\.parquet")
PIECES = "pieces"  # 합친 파일의 메타: 넣은 차례대로 [이름, 줄 수]
# 합치지 않은 파일이 이만큼 있는 폴더만 다시 씀. 지난 폴더에는 새 파일이 거의 생기지 않아 둘이면 됨: 더 크게 두면 문서가 적은 회사의 파일이 합쳐지지 않고 쌓임
SMALL_FILES = 2
WORK_S = 3600.0  # 넘으면 새 폴더를 시작하지 않고 다음 밤에 이음. 같은 묶음의 `maintain` 이 이 작업을 기다림


def _is_merged(name: str) -> bool:
    return name.startswith(MERGED)


def _left_behind(files: dict[str, list[StoredVersion]]) -> bool:
    """합친 파일보다 오래된 작은 파일이 있음: 지우다 끊겼거나, 합치는 동안 늦게 온 것."""
    small = [versions[0].modified for name, versions in files.items() if not _is_merged(name)]
    merged = [versions[0].modified for name, versions in files.items() if _is_merged(name)]
    return bool(small and merged) and min(small) <= max(merged)


def needs_work(files: dict[str, list[StoredVersion]]) -> bool:
    return sum(not _is_merged(name) for name in files) >= SMALL_FILES or _left_behind(files)


class BrokenFiles(ValueError):
    """폴더에 깨진 파일이 있음. 사람이 치울 때까지 다시 해도 같음."""

    def __init__(self, names: list[str]) -> None:
        known = [name for name in names if OUR_NAME.fullmatch(name)]
        others = [f"꼴이 다른 이름 {len(names) - len(known)}개"] if len(names) > len(known) else []
        super().__init__(", ".join(known + others))


class FolderCompaction:
    """날짜 폴더 하나. `temp` 에 그 폴더의 파일이 모두 놓임."""

    def __init__(self, lake: LineageLake, folder: DayFolder, temp: Path) -> None:
        self._lake, self._storage, self._folder, self._files, self._temp = lake, lake.storage, folder, dict(folder.files), temp
        self._local: dict[str, Path] = {}
        self.removed = self.rows = 0

    def run(self) -> None:
        try:
            self._run()
        except BrokenParquet:
            if broken := [name for name, path in self._local.items() if is_broken(path)]:
                raise BrokenFiles(broken) from None
            raise

    def _run(self) -> None:
        if _left_behind(self._files):
            self._finish_last_night()
        if not needs_work(self._files):
            return
        alike = defaultdict(list)  # 칸이 늘어난 날에는 스키마가 둘
        for name in sorted(self._files):
            if path := self._fetch(name):
                alike[stored_shape(path)].append(name)
        for names in alike.values():
            if len(names) > 1:
                self._merge(names)

    def _finish_last_night(self) -> None:
        for name in filter(_is_merged, self._folder.files):
            if name in self._files:  # 다른 합친 파일에 들어 있어 방금 지웠을 수 있음
                self._delete_pieces(name)

    def _fetch(self, name: str) -> Path | None:
        """목록을 읽은 뒤 없어졌으면 None."""
        if name not in self._local:
            path = self._temp / name
            try:
                self._storage.download(self._folder.path + name, None, path)
            except StorageNotFoundError:
                self._files.pop(name, None)
                return None
            self._local[name] = path
        return self._local[name]

    def _merge(self, names: list[str]) -> None:
        pieces = [(name, row_count(self._local[name])) for name in names]
        merged = f"{MERGED}{hashlib.sha256(chr(10).join(names).encode()).hexdigest()[:32]}.parquet"
        out = self._temp / ".merged"  # 레이크에서 받는 이름은 점으로 시작하지 않음
        join_files([self._local[name] for name in names], out, {PIECES: json.dumps(pieces)})
        made = self._storage.put(self._folder.path + merged, out, file_sha256(out), media_type=MEDIA_TYPE, create_once=True)
        try:
            self._delete_pieces(merged, every=True)
        except RowsDiffer:  # 읽지 못한 것이면 두고, 다음에 확인부터 이음
            if made:
                self._take_back(merged, names)
            raise
        self.rows += sum(rows for _, rows in pieces)

    def _take_back(self, merged: str, names: list[str]) -> None:
        """잘못 만든 파일을 거둠. 넣은 파일이 하나라도 없으면 겹쳐 돈 실행이 옮겨 지운 것이라, 그 줄이 여기에만 있을 수 있어 둠."""
        if all(self._storage.find(self._folder.path + name) for name in names) and (stored := self._storage.find(self._folder.path + merged)):
            self._lake.delete_history([stored])

    def _delete_pieces(self, merged: str, *, every: bool = False) -> None:
        """합친 파일을 되읽어 그 안에 그대로 있는 파일을 지움. `every` 는 하나라도 다르면 아무것도 지우지 않고 RowsDiffer."""
        self._local.pop(merged, None)  # 앞서 받은 것이 아니라 지금 저장소에 있는 것
        if (back := self._fetch(merged)) is None:
            return
        pieces = json.loads(read_metadata(back).get(PIECES, "[]"))
        same = same_pieces(back, [(self._fetch(name) if name in self._files else None, rows) for name, rows in pieces])
        if every and not all(same):
            raise RowsDiffer("되읽은 줄이 넣은 파일과 다름")
        found = [name for (name, _), kept in zip(pieces, same, strict=True) if kept]
        # 앞서 합친 파일부터: 작은 파일이 남아 있어야 끊긴 것을 다음에 알아봄
        for names in ([n for n in found if _is_merged(n)], [n for n in found if not _is_merged(n)]):
            self._lake.delete_history([version for name in names for version in self._files.pop(name)])
            self.removed += len(names)


def compact_folder(lake: LineageLake, folder: DayFolder) -> FolderCompaction:
    with tempfile.TemporaryDirectory(prefix="rag-lake-") as temp:  # 0700, 실패해도 지움
        work = FolderCompaction(lake, folder, Path(temp))
        work.run()
        return work


def _why(folder: DayFolder, error: Exception) -> str:
    where = f"{folder.table} {folder.day}"
    return f"{where} 에 깨진 파일이 있어({error}) 그 폴더를" if isinstance(error, BrokenFiles) else f"{where} 의 파일을"


async def _compact_one(lake: LineageLake, folder: DayFolder, tally) -> bool:
    """다음 폴더로 갈지."""
    try:
        done = await asyncio.to_thread(compact_folder, lake, folder)
    except (ValueError, OSError, StorageError) as e:
        tally.fail(e, _why(folder, e))
        return not isinstance(e, StorageAccessError)  # 권한이 없으면 다른 폴더도 같음
    if done.removed:
        tally.done += 1
        log.info("%s %s 의 파일 %d개(새로 쓴 줄 %d)를 합침", folder.table, folder.day, done.removed, done.rows, extra={"event": "lake.compacted"})
    return True


async def _compact_all(conn, lake: LineageLake, today: date, tally) -> None:
    until = time.monotonic() + WORK_S
    folders = [folder for folder in await asyncio.to_thread(lake.history_before, today) if needs_work(folder.files)]
    for index, folder in enumerate(folders):
        if time.monotonic() > until:
            log.warning("시간이 다 되어 폴더 %d개를 다음 밤으로 미룸", len(folders) - index, extra={"event": "lake.compaction_postponed"})
            return
        if connection_lost(conn):  # 같은 작업이 둘 돌지 않게 하는 잠금도 풀렸음
            raise ConnectionError("DB 연결이 끊겨 멈춤")
        if not await _compact_one(lake, folder, tally):
            return


async def compact_lineage_lake(conn, tally) -> None:
    """오늘 폴더는 스트리밍이 쓰고 있어 내일 봄."""
    if not has_lake():
        return
    lake = build_lineage_lake(job_config())
    try:
        await check_or_config_error(lake)
        await _compact_all(conn, lake, today_kst(), tally)
    finally:
        lake.close()

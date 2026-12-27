"""문서 이력 레이크의 작은 파일을 날짜 폴더마다 하나로(계정 `rag_batch`). 스트리밍이 몇 분마다 파일을 하나씩 더해, 두면 이력 하나를 보는 데 수천 개를 엶.

지우는 조건은 하나: 저장소에 올린 합친 파일을 되읽어, 그 안에 줄이 그대로 있는 파일만. 날짜는 조건이 아님(처음부터 다시 읽을 때는 지난 폴더에도 새 파일이 생김).
합친 파일은 넣은 파일의 이름과 줄 수를 메타에 적어 두므로, 끊긴 뒤 다시 부르면 지우기부터 이어짐. 끊긴 동안 두 번 있는 줄은 읽는 쪽이 한 번만 셈(경계 계약 1.3).
"""
import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
from collections import defaultdict
from datetime import date
from pathlib import Path

from rag_pipeline.jobs import check_or_config_error, job_config
from rag_pipeline.parquet_file import join_files, read_metadata, row_count, same_pieces, stored_shape
from rag_pipeline.storage import LineageLake, StorageError, StorageNotFoundError, build_lineage_lake
from rag_pipeline.storage.audit_archive import MEDIA_TYPE, file_sha256
from rag_pipeline.storage.lineage_lake import DayFolder
from rag_pipeline.store_places import PLACES
from rag_shared.current_version import today_kst

log = logging.getLogger(__name__)
MERGED = "merged-"  # 스트리밍이 짓는 이름(compacted-… · part-…)과 겹치지 않음
PIECES = "pieces"  # 합친 파일의 메타: 넣은 차례대로 [이름, 줄 수]
# 합치지 않은 파일이 이만큼 있는 폴더만 다시 씀. 지난 폴더에는 새 파일이 거의 생기지 않아 둘이면 됨: 더 크게 두면 문서가 적은 회사의 파일이 합쳐지지 않고 쌓임
SMALL_FILES = 2
WORK_S = 3600.0  # 넘으면 새 폴더를 시작하지 않고 다음 밤에 이음. 같은 묶음의 `maintain` 이 이 작업을 기다림


def _is_merged(name: str) -> bool:
    return name.startswith(MERGED)


def _left_behind(folder: DayFolder) -> bool:
    """합친 파일보다 오래된 작은 파일이 있음: 지우다 끊긴 것일 수 있음."""
    small = [versions[0].modified for name, versions in folder.files.items() if not _is_merged(name)]
    merged = [versions[0].modified for name, versions in folder.files.items() if _is_merged(name)]
    return bool(small and merged) and min(small) <= max(merged)


def needs_work(folder: DayFolder) -> bool:
    return sum(not _is_merged(name) for name in folder.files) >= SMALL_FILES or _left_behind(folder)


class FolderCompaction:
    """날짜 폴더 하나. `temp` 에 그 폴더의 파일이 모두 놓임."""

    def __init__(self, lake: LineageLake, folder: DayFolder, temp: Path) -> None:
        self._lake, self._storage, self._folder, self._files, self._temp = lake, lake.storage, folder, dict(folder.files), temp
        self._local: dict[str, Path] = {}
        self.removed = self.rows = 0

    def run(self) -> None:
        if _left_behind(self._folder):
            self._finish_last_night()
        if sum(not _is_merged(name) for name in self._files) < SMALL_FILES:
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
            path = self._temp / f"{len(self._local)}.parquet"
            try:
                self._storage.download(self._folder.path + name, None, path)
            except StorageNotFoundError:
                self._files.pop(name)
                return None
            self._local[name] = path
        return self._local[name]

    def _merge(self, names: list[str]) -> None:
        pieces = [(name, row_count(self._local[name])) for name in names]
        merged = f"{MERGED}{hashlib.sha256(chr(10).join(names).encode()).hexdigest()[:32]}.parquet"
        out = self._temp / "merged.parquet"
        join_files([self._local[name] for name in names], out, {PIECES: json.dumps(pieces)})
        made = self._storage.put(self._folder.path + merged, out, file_sha256(out), media_type=MEDIA_TYPE, create_once=True)
        try:
            self._delete_pieces(merged, every=True)
        except ValueError:  # 아직 아무것도 지우지 않았음. 앞서 있던 파일이면 그것에만 있는 줄이 있을 수 있어 둠
            if made and (stored := self._storage.find(self._folder.path + merged)):
                self._lake.delete_history([stored])
            raise
        self.rows += sum(rows for _, rows in pieces)

    def _delete_pieces(self, merged: str, *, every: bool = False) -> None:
        """합친 파일을 되읽어 그 안에 그대로 있는 파일을 지움. `every` 는 하나라도 다르면 아무것도 지우지 않고 ValueError."""
        back = self._temp / "back.parquet"
        self._storage.download(self._folder.path + merged, None, back)
        pieces = json.loads(read_metadata(back).get(PIECES, "[]"))
        same = same_pieces(back, [(self._fetch(name) if name in self._files else None, rows) for name, rows in pieces])
        if every and not all(same):
            raise ValueError("되읽은 줄이 넣은 파일과 다름")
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


async def _compact_all(lake: LineageLake, today: date, tally) -> None:
    until = time.monotonic() + WORK_S
    folders = [folder for folder in await asyncio.to_thread(lake.history_before, today) if needs_work(folder)]
    for index, folder in enumerate(folders):
        if time.monotonic() > until:
            log.warning("시간이 다 되어 폴더 %d개를 다음 밤으로 미룸", len(folders) - index, extra={"event": "lake.compaction_postponed"})
            return
        try:
            done = await asyncio.to_thread(compact_folder, lake, folder)
        except (ValueError, OSError, StorageError) as e:
            tally.fail(e, f"{folder.table} {folder.day} 의 파일을")
            continue
        if done.removed:
            tally.done += 1
            log.info("%s %s 의 파일 %d개(새로 쓴 줄 %d)를 합침", folder.table, folder.day, done.removed, done.rows, extra={"event": "lake.compacted"})


async def compact_lineage_lake(conn, tally) -> None:
    """레이크의 자리를 정하지 않은 회사(스트리밍을 켜지 않음)에서는 할 일이 없음. 오늘 폴더는 스트리밍이 쓰고 있어 내일 봄."""
    if not any(os.environ.get(name) for name in PLACES["lineage"][:2]):
        return
    lake = build_lineage_lake(job_config())
    try:
        await check_or_config_error(lake)
        await _compact_all(lake, today_kst(), tally)
    finally:
        lake.close()

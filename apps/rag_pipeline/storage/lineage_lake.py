"""리니지 레이크의 규칙. 쌓는 쪽은 스트리밍(`apps/rag_stream/events.sql`)이고 자리의 이름이 같아야 함. 문서의 이력은 지우지 않고, 합친 파일에 옮겨진 작은 파일만 지움."""
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rag_pipeline.storage.ports import Storage, StorageNotFoundError, StoredVersion

EVENTS = "events/"
ANSWER_RUNS = "events/source_table=answer_run/"
DATED = r"event_date=(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2})/"
DAY = re.compile(re.escape(ANSWER_RUNS) + DATED + r"[^/]+")
# 문서의 이력(답변 기록은 뺌) 가운데 조회가 읽는 파일. 점 · 밑줄로 시작하는 것은 Flink 도 읽지 않음
HISTORY = re.compile(r"(?P<folder>events/source_table=(?!answer_run/)(?P<table>[^/]+)/" + DATED + r")(?P<name>[^/._][^/]*)")

# 점으로 시작하는 것은 스트리밍이 쓰는 중이거나, 일꾼이 죽어 남긴 것. 시각은 줄의 날짜와 상관없으므로 고친 때로만 가름
UNFINISHED_FOR = timedelta(days=7)


def _maybe_being_written(version: StoredVersion) -> bool:
    return version.key.rpartition("/")[2].startswith(".") and datetime.now(timezone.utc) - version.modified < UNFINISHED_FOR


@dataclass(frozen=True)
class DayFolder:
    """한 표의 하루치 폴더와 그 안의 파일: 이름 → 판들(새것부터)."""
    path: str  # / 로 끝남
    table: str
    day: str
    files: dict[str, list[StoredVersion]]


class LineageLake:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def close(self) -> None:
        self.storage.close()

    def check(self) -> None:
        self.storage.check()

    def delete_answer_runs_before(self, day: date) -> int:
        """`day` 앞의 날짜 폴더에 있는 것. 이름이 꼴에 맞는 것만 지우므로 다른 표 · 다른 자리에는 닿지 않음. 지운 수."""
        old = [v for v in self.storage.scan(ANSWER_RUNS, with_leftovers=True)
               if (named := DAY.fullmatch(v.key)) and date.fromisoformat(named["day"]) < day and not _maybe_being_written(v)]
        self.storage.delete(old)
        return len(old)

    def delete_history(self, versions: list[StoredVersion]) -> None:
        """합친 파일에 줄이 옮겨진 것을 확인한 파일만. 문서의 이력 밖은 거절함."""
        if not all(HISTORY.fullmatch(version.key) for version in versions):
            raise ValueError("문서의 이력이 아닌 파일은 지우지 않음")
        self.storage.delete(versions)

    def download_day(self, table: str, day: date, folder: Path) -> list[Path]:
        """한 표의 하루치 가운데 지금 있는 파일을 `folder` 에 받음."""
        names = {named["name"]: version.key for version in self.storage.scan(f"{EVENTS}source_table={table}/event_date={day}/") if (named := HISTORY.fullmatch(version.key))}
        got = []
        for number, key in enumerate(names.values()):
            path = folder / f"{number}.parquet"
            try:
                self.storage.download(key, None, path)
            except StorageNotFoundError:  # 지난 판만 남은 이름이거나, 목록을 읽은 뒤 합쳐진 파일
                continue
            got.append(path)
        return got

    def history_before(self, day: date) -> list[DayFolder]:
        """문서의 이력에서 `day` 앞의 날짜 폴더와 지금 있는 파일들."""
        folders: dict[str, DayFolder] = {}
        for version in self.storage.scan(EVENTS):
            if (named := HISTORY.fullmatch(version.key)) and named["day"] < day.isoformat():
                folder = folders.setdefault(named["folder"], DayFolder(named["folder"], named["table"], named["day"], {}))
                folder.files.setdefault(named["name"], []).append(version)
        return [folders[path] for path in sorted(folders)]

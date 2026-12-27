"""리니지 레이크의 규칙. 쌓는 쪽은 스트리밍(`apps/rag_stream/events.sql`)이고 자리의 이름이 같아야 함. 문서의 이력은 지우지 않음."""
import re
from datetime import date, datetime, timedelta, timezone

from rag_pipeline.storage.ports import Storage, StoredVersion

ANSWER_RUNS = "events/source_table=answer_run/"
DAY = re.compile(re.escape(ANSWER_RUNS) + r"event_date=([0-9]{4}-[0-9]{2}-[0-9]{2})/[^/]+")

# 점으로 시작하는 것은 스트리밍이 쓰는 중이거나, 일꾼이 죽어 남긴 것. 시각은 줄의 날짜와 상관없으므로 고친 때로만 가름
UNFINISHED_FOR = timedelta(days=7)


def _maybe_being_written(version: StoredVersion) -> bool:
    return version.key.rpartition("/")[2].startswith(".") and datetime.now(timezone.utc) - version.modified < UNFINISHED_FOR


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
               if (named := DAY.fullmatch(v.key)) and date.fromisoformat(named[1]) < day and not _maybe_being_written(v)]
        self.storage.delete(old)
        return len(old)

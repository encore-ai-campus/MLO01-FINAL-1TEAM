"""리니지 레이크의 규칙. 쌓는 쪽은 스트리밍(`apps/rag_stream/events.sql`)이고 자리의 이름이 같아야 함. 문서의 이력은 지우지 않음."""
import re
from datetime import date

from rag_pipeline.storage.ports import Storage

ANSWER_RUNS = "events/source_table=answer_run/"
DAY = re.compile(re.escape(ANSWER_RUNS) + r"event_date=([0-9]{4}-[0-9]{2}-[0-9]{2})/[^/]+")


class LineageLake:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def close(self) -> None:
        self.storage.close()

    def delete_answer_runs_before(self, day: date) -> int:
        """`day` 앞의 날짜 폴더에 있는 것. 이름이 꼴에 맞는 것만 지우므로 다른 표 · 다른 자리에는 닿지 않음. 지운 수."""
        old = [v for v in self.storage.scan(ANSWER_RUNS, with_leftovers=True)
               if (named := DAY.fullmatch(v.key)) and date.fromisoformat(named[1]) < day]
        self.storage.delete(old)
        return len(old)

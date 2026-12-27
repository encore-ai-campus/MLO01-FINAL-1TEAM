"""리니지 레이크에서 답변 기록의 몫을 날짜 폴더째 지움. 쌓는 쪽은 스트리밍(`apps/rag_stream/events.sql`)이고 자리의 이름이 같아야 함."""
import re
from datetime import date
from typing import Any

from rag_pipeline.config import Config
from rag_pipeline.storage.s3 import delete_versions, make_s3_client, object_versions

ANSWER_RUNS = "events/source_table=answer_run/"
DAY = re.compile(re.escape(ANSWER_RUNS) + r"event_date=([0-9]{4}-[0-9]{2}-[0-9]{2})/[^/]+")


class S3LineageLake:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client, self.bucket = client, bucket

    def close(self) -> None:
        self._client.close()

    def delete_answer_runs_before(self, day: date) -> int:
        """`day` 앞의 날짜 폴더에 있는 것. 이름이 꼴에 맞는 것만 지우므로 다른 표 · 다른 자리에는 닿지 않음."""
        old = [(key, version) for key, version in object_versions(self._client, Bucket=self.bucket, Prefix=ANSWER_RUNS)
               if (named := DAY.fullmatch(key)) and date.fromisoformat(named[1]) < day]
        delete_versions(self._client, self.bucket, old)
        return len(old)


def build_lineage_lake(cfg: Config, bucket: str) -> S3LineageLake:
    return S3LineageLake(make_s3_client(cfg), bucket)

"""리니지 레이크에서 답변 기록의 몫을 날짜 폴더째 지움. 쌓는 쪽은 스트리밍(`apps/rag_stream/events.sql`)이고 자리의 이름이 같아야 함."""
import re
from collections.abc import Iterator
from datetime import date
from typing import Any

from rag_pipeline.config import Config
from rag_pipeline.storage.ports import StorageAccessError
from rag_pipeline.storage.s3 import make_s3_client, s3_errors

ANSWER_RUNS = "events/source_table=answer_run/"
DAY = re.compile(re.escape(ANSWER_RUNS) + r"event_date=([0-9]{4}-[0-9]{2}-[0-9]{2})/[^/]+")
DELETE_AT_ONCE = 1000  # S3 가 한 번에 받는 수


class S3LineageLake:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client, self.bucket = client, bucket

    def close(self) -> None:
        self._client.close()

    def delete_answer_runs_before(self, day: date) -> int:
        """`day` 앞의 날짜 폴더에 있는 것. 이름이 꼴에 맞는 것만 지우므로 다른 표 · 다른 자리에는 닿지 않음."""
        with s3_errors():
            old = [item for item in self._versions() if (named := DAY.fullmatch(item["Key"])) and date.fromisoformat(named[1]) < day]
            for start in range(0, len(old), DELETE_AT_ONCE):
                self._delete(old[start:start + DELETE_AT_ONCE])
        return len(old)

    def _versions(self) -> Iterator[dict[str, str]]:
        """판을 남기지 않는 버킷이면 판은 `null`. 지운 표시도 판 하나로 나옴."""
        for page in self._client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=ANSWER_RUNS):
            for item in (*page.get("Versions", ()), *page.get("DeleteMarkers", ())):
                yield {"Key": item["Key"], "VersionId": item["VersionId"]}

    def _delete(self, objects: list[dict[str, str]]) -> None:
        """판까지 지움(버킷이 지난 판을 남겨 두어도 남지 않게)."""
        errors = self._client.delete_objects(Bucket=self.bucket, Delete={"Objects": objects, "Quiet": True}).get("Errors")
        if errors:
            raise StorageAccessError(f"{len(errors)} objects were not deleted", cause_name=errors[0].get("Code"))


def build_lineage_lake(cfg: Config, bucket: str) -> S3LineageLake:
    return S3LineageLake(make_s3_client(cfg), bucket)

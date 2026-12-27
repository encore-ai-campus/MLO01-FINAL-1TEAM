"""문서 하나의 이력을 레이크에서 읽어 때 순서로 냄: `history.sh <문서 번호>`."""
import os
import sys

from pyflink.java_gateway import get_gateway
from pyflink.table import EnvironmentSettings, TableEnvironment

from rag_stream.lineage import statements


def _check_lake() -> None:
    """Flink 는 폴더를 살피다 난 오류(틀린 열쇠 · 없는 버킷)를 버리고 빈 표로 읽음. 이력이 없는 것과 가르려고 먼저 열어 봄."""
    events = get_gateway().jvm.org.apache.flink.core.fs.Path(f"{os.environ['LINEAGE_LAKE_URL']}/events")
    events.getFileSystem().getFileStatus(events)  # 없거나 열 수 없으면 예외


def main(doc_id: str) -> None:
    table_env = TableEnvironment.create(EnvironmentSettings.in_batch_mode())
    table_env.get_config().set("parallelism.default", "1")
    _check_lake()
    for statement in statements("events.sql", os.environ):
        table_env.execute_sql(statement)
    with table_env.execute_sql(statements("history.sql", {"DOC_ID": doc_id})[0]).collect() as rows:
        for row in rows:
            print("\t".join("" if value is None else str(value) for value in row))


if __name__ == "__main__":
    main(sys.argv[1])

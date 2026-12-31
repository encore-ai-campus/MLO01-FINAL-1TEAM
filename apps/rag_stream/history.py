"""문서 하나의 이력을 레이크에서 읽어 때 순서로 냄: `history.sh <문서 번호>`."""
import os
import sys

from pyflink.table import EnvironmentSettings, TableEnvironment

from rag_stream.lineage import statements


def main(doc_id: str) -> None:
    table_env = TableEnvironment.create(EnvironmentSettings.in_batch_mode())
    table_env.get_config().set("parallelism.default", "1")
    for statement in statements("events.sql", os.environ):
        table_env.execute_sql(statement)
    with table_env.execute_sql(statements("history.sql", {"DOC_ID": doc_id})[0]).collect() as rows:
        for row in rows:
            print("\t".join("" if value is None else str(value) for value in row))


if __name__ == "__main__":
    main(sys.argv[1])

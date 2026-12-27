"""계보 합치기 작업: `lineage.sql`(레이크에 쌓기)과 문서마다 지금 상태를 `doc_lineage_index` 에 쓰기(판정은 `doc_state.py`)를 한 작업으로 올림."""
import json
import os
import re
from pathlib import Path

from pyflink.common import Types
from pyflink.datastream import StreamExecutionEnvironment
from pyflink.datastream.functions import KeyedProcessFunction, RuntimeContext
from pyflink.datastream.state import ValueStateDescriptor
from pyflink.table import StreamTableEnvironment

from rag_stream import doc_state, ops_db

HERE = Path(__file__).parent


def statements(name: str, values: dict[str, str]) -> list[str]:
    """SQL 파일의 문장들. `${이름}` 은 글자 안에만 쓰므로 작은따옴표를 막아 넣음."""
    text = "\n".join(line for line in (HERE / name).read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("--"))
    return [re.sub(r"\$\{(\w+)\}", lambda m: values[m[1]].replace("'", "''"), part).strip() for part in text.split(";") if part.strip()]


class SaveState(KeyedProcessFunction):
    """문서마다 모아 상태가 달라졌을 때만 씀."""

    def open(self, ctx: RuntimeContext) -> None:
        self.db = ops_db.OpsDb()
        self.held = ctx.get_state(ValueStateDescriptor("held", Types.STRING()))

    def close(self) -> None:
        if hasattr(self, "db"):
            self.db.close()

    def process_element(self, change, ctx) -> None:
        held = json.loads(self.held.value() or "{}")
        before = doc_state.row(held)
        held = doc_state.add(held, change["source_table"], change["op"], change["lsn"], change["committed_ms"], json.loads(change["after"]))
        now = doc_state.row(held)
        if now is not None and now != before:
            self.db.save_state(change["doc_id"], now)
        self.held.update(json.dumps(held))


def main() -> None:
    ops_db.check()
    env = StreamExecutionEnvironment.get_execution_environment()
    table_env = StreamTableEnvironment.create(env)
    conf = table_env.get_config()
    conf.set("table.local-time-zone", "Asia/Seoul")
    # 파일은 체크포인트마다 하나씩 생김: 자주 하면 레이크에 작은 파일이 쌓임. 색인은 이것과 상관없이 바로 씀
    conf.set("execution.checkpointing.interval", os.environ.get("LINEAGE_CHECKPOINT_INTERVAL", "5min"))
    inserts = table_env.create_statement_set()
    for statement in statements("events.sql", os.environ) + statements("lineage.sql", os.environ):
        if statement.startswith("INSERT"):
            inserts.add_insert_sql(statement)
        else:
            table_env.execute_sql(statement)
    (table_env.to_data_stream(table_env.from_path("doc_changes")).key_by(lambda change: change["doc_id"], Types.STRING())
     .process(SaveState()).name("doc_state").uid("doc_state"))
    inserts.attach_as_datastream()
    env.execute("rag-lineage")


if __name__ == "__main__":
    main()

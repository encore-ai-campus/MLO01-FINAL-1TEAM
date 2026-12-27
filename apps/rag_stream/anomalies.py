"""이상 찾기 작업(Flink): 토픽 다섯을 읽어 규칙과 열쇠마다 모으고, 찾으면 `ops_debug_incident` 에 적음. 판정은 `rules.py`.

시계는 토픽 다섯에 하나: 10초마다 오는 하트비트가 밀어 주어 조용한 밤에도 감. 체크포인트가 없으면 올린 때부터 읽음(지난 일을 오늘 기준으로 다시 판정하지 않게).
`latest` 가 아닌 것은, 토픽보다 작업이 먼저 뜨면 토픽을 찾은 때부터 읽어 그 사이를 건너뛰기 때문.
"""
import json
import logging
import os
import time

from pyflink.common import Duration, Types, WatermarkStrategy
from pyflink.common.serialization import SimpleStringSchema
from pyflink.common.watermark_strategy import TimestampAssigner
from pyflink.datastream import StreamExecutionEnvironment, TimeDomain
from pyflink.datastream.connectors.kafka import KafkaOffsetsInitializer, KafkaSource
from pyflink.datastream.functions import KeyedProcessFunction, RuntimeContext
from pyflink.datastream.state import ValueStateDescriptor

from rag_stream import ops_db, rules

log = logging.getLogger(__name__)
TOPICS = r"rag\.cdc\.(audit|intake|job_result|feedback|heartbeat)\.v1"  # 첫 줄이 와야 생기는 토픽이 있어 이름 대신 꼴로
LATE_S = 5  # 토픽마다 읽히는 순서가 어긋나는 것
CHANGE = Types.TUPLE([Types.STRING(), Types.STRING()])


def read(line: str):
    """(표, 줄 전체). 읽지 못한 것은 계보 작업이 `rag.dlq.v1` 에 알리므로 여기서는 넘어감."""
    try:
        change = json.loads(line)
        yield change["source"]["table"], json.dumps({"op": change["op"], "at": change["source"]["ts_ms"], "row": change["after"]})
    except (ValueError, KeyError, TypeError):
        log.warning("읽지 못한 메시지", extra={"event": "stream.unreadable"})


def keyed(value) -> list[tuple[str, str]]:
    """규칙과 열쇠마다 하나씩. 셀 등급은 회사 설정이라 여기서 거르지 않도록 모든 등급을 셀 것으로 보고 열쇠만 정함."""
    table, change = value[0], json.loads(value[1])
    try:
        found = rules.signals(table, change["op"], change["row"], change["at"], EVERYTHING)
    except (ValueError, KeyError, TypeError):
        log.warning("모양이 다른 줄", extra={"event": "stream.unreadable", "table": table})
        return []
    return [(f"{signal.rule}|{signal.key}", json.dumps([table, change["op"], change["row"], change["at"]])) for signal in found]


class _Any:
    def __contains__(self, _) -> bool:
        return True


EVERYTHING = {"mass_document_view": {"levels": _Any(), "other_depts": True}, "mass_answer_view": {"levels": _Any()}}


class CommittedAt(TimestampAssigner):
    def extract_timestamp(self, value, record_timestamp) -> int:
        return json.loads(value[1])["at"]


class Watch(KeyedProcessFunction):
    """열쇠 = `규칙|대상`. 상태는 JSON 한 칸."""

    def open(self, ctx: RuntimeContext) -> None:
        self.db = ops_db.OpsDb()
        self.db.follow_settings()
        self.state = ctx.get_state(ValueStateDescriptor("state", Types.STRING()))

    def close(self) -> None:
        if hasattr(self, "db"):
            self.db.close()

    def process_element(self, value, ctx) -> None:
        name, key = value[0].split("|", 1)
        settings, change = self.db.settings, json.loads(value[1])
        for signal in rules.signals(*change, settings["anomaly_rules"]):
            if (signal.rule, signal.key) == (name, key) and rules.enabled(name, settings):
                (self._stuck if name in rules.STUCK else self._burst)(signal, ctx.timer_service())

    def on_timer(self, timestamp: int, ctx) -> tuple:
        name, key = ctx.get_current_key().split("|", 1)
        held = json.loads(self.state.value() or "null")
        if held is not None:
            if name not in rules.STUCK:
                self._keep(rules.forget(held, timestamp, self.db.settings["anomaly_rules"][name]))
            elif ctx.time_domain() == TimeDomain.EVENT_TIME:
                self._look(name, held, timestamp, ctx.timer_service())
            else:
                self._report_stuck(name, key, held, timestamp)
        return ()  # None 이면 PyFlink 가 작업을 죽임

    def _keep(self, held) -> None:
        self.state.update(json.dumps(held)) if held else self.state.clear()

    def _burst(self, signal, timers) -> None:
        rule = self.db.settings["anomaly_rules"][signal.rule]
        seen, found = rules.count(json.loads(self.state.value() or "{}"), signal, rule)
        if found:
            self.db.report(signal.rule, rules.SEVERITY[signal.rule], signal.facts["trigger"], {"trace_id": signal.facts["trace_id"]}, found)
        else:
            timers.register_event_time_timer(signal.at + rule["minutes"] * 60_000)
        self._keep(seen)

    def _stuck(self, signal, timers) -> None:
        held = json.loads(self.state.value() or "null")
        if not signal.facts.get("finished"):
            if held is None:  # 결과가 먼저 읽혔으면(`done`) 끝난 일
                self._keep({**signal.facts, "at": signal.at})
                timers.register_event_time_timer(max(signal.at, timers.current_watermark()) + 1)
        elif held is not None:
            self.state.clear()
        elif not signal.facts["snapshot"]:
            self._keep({"done": True})
            timers.register_event_time_timer(signal.at + rules.DONE_KEEP_MS)

    def _look(self, name: str, held: dict, now: int, timers) -> None:
        settings = self.db.settings
        if held.get("done") or not rules.enabled(name, settings):
            self.state.clear()
        elif "late_at" not in held:
            due = held["at"] + rules.limit_ms(name, held["kind"], settings["anomaly_rules"])
            if now < due:
                timers.register_event_time_timer(min(due, now + rules.TICK_MS))
            else:
                self._keep({**held, "late_at": timers.current_processing_time()})
                timers.register_processing_time_timer(timers.current_processing_time() + rules.GRACE_MS)

    def _report_stuck(self, name: str, key: str, held: dict, now: int) -> None:
        limit = rules.limit_ms(name, held["kind"], self.db.settings["anomaly_rules"])
        if rules.enabled(name, self.db.settings):
            detail = {"limit_seconds": limit // 1000, "from_ms": held["at"], "to_ms": now} | ({"kind": held["kind"]} if held["kind"] else {})
            self.db.report(name, rules.SEVERITY[name], key, held, detail)
        self.state.clear()


def main() -> None:
    ops_db.check()
    env = StreamExecutionEnvironment.get_execution_environment()
    source = (KafkaSource.builder().set_bootstrap_servers(os.environ["KAFKA_BOOTSTRAP"]).set_group_id("rag-stream-anomalies")
              .set_topic_pattern(TOPICS).set_property("partition.discovery.interval.ms", "10000")
              .set_starting_offsets(KafkaOffsetsInitializer.timestamp(int(time.time() * 1000))).set_value_only_deserializer(SimpleStringSchema()).build())
    clock = WatermarkStrategy.for_bounded_out_of_orderness(Duration.of_seconds(LATE_S)).with_timestamp_assigner(CommittedAt())
    (env.from_source(source, WatermarkStrategy.no_watermarks(), "cdc").flat_map(read, CHANGE).assign_timestamps_and_watermarks(clock)
     .flat_map(keyed, CHANGE).key_by(lambda value: value[0], Types.STRING()).process(Watch()).name("watch").uid("watch"))
    env.execute("rag-anomalies")


if __name__ == "__main__":
    main()

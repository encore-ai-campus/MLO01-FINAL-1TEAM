"""이상 찾기가 기다리고 버리는 때(apps/rag_stream/watch.py). Flink 대신 시계 둘을 흉내: 커밋된 때를 따라가는 시계와 실제 시간."""
import heapq
import json

import pytest

from rag_stream import rules, watch
from rag_stream.connector import HERE

SETTINGS = json.loads((HERE / "defaults.json").read_text(encoding="utf-8"))
PROBE, INTAKE = SETTINGS["anomaly_rules"]["grade_a_probe"], SETTINGS["anomaly_rules"]["ingestion_stuck"]["seconds"]["markdown"]
SEC, MIN = 1000, 60_000
START = 10_000 * MIN
LATE = 5 * SEC  # anomalies.LATE_S


class State:
    def __init__(self): self.text = None
    def value(self): return self.text
    def update(self, text): self.text = text
    def clear(self): self.text = None


class Job:
    """토픽에서 읽는 차례대로 `line` 을, 그 사이 흐른 실제 시간은 `wait` 로."""
    def __init__(self, now):
        self.now, self.clock, self.states, self.alarms, self.found, self.settings, self.key = now, -1, {}, {"event": [], "real": []}, [], SETTINGS, None

    def current_watermark(self): return self.clock
    def current_processing_time(self): return self.now
    def register_event_time_timer(self, at): heapq.heappush(self.alarms["event"], (at, self.key))
    def register_processing_time_timer(self, at): heapq.heappush(self.alarms["real"], (at, self.key))
    def report(self, rule, severity, trigger, facts, detail): self.found.append((rule, trigger))

    def _ring(self, which, until, act):
        while self.alarms[which] and self.alarms[which][0][0] <= until():
            at, self.key = heapq.heappop(self.alarms[which])
            act(*self.key, at, self.states[self.key], self, self)

    def line(self, table, row, at, op="c"):
        if not rules.read_by(table, op):
            return
        for signal in rules.signals(table, op, row, at):
            self.key = (signal.rule, signal.key)
            watch.arrived(rules.Signal(*json.loads(json.dumps(signal))), self.states.setdefault(self.key, State()), self, self)
        self.clock = max(self.clock, at - LATE)
        self._ring("event", lambda: self.clock, watch.clock_rang)

    def wait(self, ms):
        for _ in range(ms // SEC):
            self.now += SEC
            self._ring("real", lambda: self.now, watch.time_passed)

    def beat(self, seconds):
        """조용한 동안: 하트비트만 10초마다."""
        for _ in range(seconds // 10):
            self.wait(10 * SEC)
            self.line("cdc_heartbeat", {}, self.now)


def denied(n):
    return {"log_id": f"l-{n}", "action": "acl_denied", "actor_user_id": "u", "ip_address": None,
            "detail_json": json.dumps({"reason": "grade_a_denied", "trace_id": f"t-{n}"})}


VIEW = {"log_id": "v", "action": "doc_view", "actor_user_id": "other", "ip_address": None, "detail_json": json.dumps({"doc_id": "D", "security_level": "C"})}
WAITING = {"intake_id": "i", "kind": "ingest", "via": "upload", "doc_lineage_key": "D", "trace_id": "t", "source_format": "md"}
RESULT = {"job_id": "j", "job_type": "ingest", "intake_id": "i"}


@pytest.mark.parametrize("between", [0, 1, 300])
def test_probing_while_the_job_was_off_is_found_afterwards(between):
    """규칙의 시간보다 오래 꺼졌다 켜짐: 하트비트 토픽이 먼저 읽혀 시계는 이미 지금."""
    job = Job(now=START + 60 * MIN)
    job.line("cdc_heartbeat", {}, job.now)
    for n in range(PROBE["count"]):
        job.line("auth_audit_log", denied(n), START + n * SEC)
        for _ in range(between):
            job.line("auth_audit_log", VIEW, START + n * SEC)
    assert job.found == [("grade_a_probe", f"l-{PROBE['count'] - 1}")]


def test_probing_slowly_does_not_ring_and_is_forgotten():
    job = Job(now=START)
    for n in range(3 * PROBE["count"]):
        job.line("auth_audit_log", denied(n), job.now)
        job.beat(PROBE["minutes"] * 60 // (PROBE["count"] - 1) + 10)
    assert job.found == []
    job.beat(2 * PROBE["minutes"] * 60 + 20)
    assert job.states[("grade_a_probe", "u")].value() is None and job.alarms["real"] == []


def test_a_finished_intake_does_not_ring_while_a_long_snapshot_is_read():
    """슬롯을 되살림: 감사의 스냅샷을 읽는 데 30초가 넘고 결과의 스냅샷은 그 뒤에 옴."""
    job = Job(now=START)
    job.line("document_intake", WAITING, job.now)
    job.wait(2 * INTAKE * SEC)
    for _ in range(60):
        job.line("auth_audit_log", VIEW, job.now, op="r")
        job.wait(SEC)
    job.line("pipeline_job_result", RESULT, job.now, op="r")
    job.beat(INTAKE + 60)
    assert job.found == []


def test_a_result_read_long_before_its_intake_is_remembered():
    """오래 꺼졌다 켜짐: 시계는 지금이고, 결과의 토픽이 접수의 토픽보다 먼저 읽힘."""
    job = Job(now=START + 300 * MIN)
    job.line("cdc_heartbeat", {}, job.now)
    job.line("pipeline_job_result", RESULT, START + SEC)
    job.line("cdc_heartbeat", {}, job.now)
    job.line("document_intake", WAITING, START)
    job.beat(INTAKE + 60)
    assert job.found == []


def test_an_intake_without_a_result_rings_once_on_a_quiet_night():
    job = Job(now=START)
    job.line("document_intake", WAITING, job.now)
    job.beat(INTAKE)
    assert job.found == []
    job.beat(60)
    assert job.found == [("ingestion_stuck", "i")]
    job.beat(2 * INTAKE)
    assert len(job.found) == 1


def test_a_result_during_the_extra_wait_stops_the_alarm():
    job = Job(now=START)
    job.line("document_intake", WAITING, job.now)
    job.wait(INTAKE * SEC)
    job.line("cdc_heartbeat", {}, job.now + LATE + SEC)
    job.wait(20 * SEC)
    job.line("pipeline_job_result", RESULT, job.now)
    job.beat(120)
    assert job.found == []


def test_repeated_bursts_do_not_accumulate_stale_timers():
    """연속 버스트 뒤에도 이전 버스트의 낡은 타이머가 재등록되지 않아 키당 타이머가 1개로 수렴함."""
    job = Job(now=START)
    n = 0
    for _ in range(3):
        for _ in range(PROBE["count"]):
            job.line("auth_audit_log", denied(n), job.now)
            n += 1
        job.wait(10 * SEC)
    job.line("auth_audit_log", denied(n), job.now)
    # 이전 버스트 타이머들이 모두 지난 뒤에도 현재 활성 타이머 1개만 남음
    job.beat(PROBE["minutes"] * 60 + 20)
    assert len(job.found) == 3 and len(job.alarms["real"]) <= 1


def test_ops_db_close_does_not_reconnect_when_connection_is_already_closed(monkeypatch):
    """이미 끊긴 연결에서 `OpsDb.close()`가 재접속을 시도하지 않고 이벤트 루프를 정지함."""
    from types import SimpleNamespace
    from rag_stream import ops_db

    connects = []

    async def fail_connect(*_a, **_kw):
        connects.append(1)
        raise AssertionError("close() must not reconnect")

    monkeypatch.setattr(ops_db.asyncpg, "connect", fail_connect)
    db = ops_db.OpsDb()
    db._conn = SimpleNamespace(is_closed=lambda: True, close=fail_connect)
    db.close()
    assert connects == [] and db._conn is None

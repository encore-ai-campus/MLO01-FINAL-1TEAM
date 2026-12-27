"""열쇠(규칙과 대상) 하나를 지켜보는 일: 무엇을 들고 있고 언제 다시 볼지. Flink 를 모름.

`state` 는 글 한 칸(value · update · clear), `timers` 는 시계 둘과 알람, `db` 는 회사 설정(`settings`)과 알리기(`report`).
시계 둘: DB 에 커밋된 때를 따라가는 것(`current_watermark`)과 실제 시간(`current_processing_time`).
"""
import json

from rag_stream import rules


def _held(state):
    return json.loads(state.value() or "null")


def _keep(state, held) -> None:
    state.update(json.dumps(held)) if held else state.clear()


def arrived(signal: rules.Signal, state, timers, db) -> None:
    if rules.enabled(signal.rule, db.settings):
        (_stuck if signal.rule in rules.STUCK else _burst)(signal, state, timers, db)


def _burst(signal, state, timers, db) -> None:
    rule = db.settings["anomaly_rules"][signal.rule]
    if not (items := rules.counted(signal.facts["items"], rule)):
        return
    seen, found = rules.count(_held(state) or {}, items, signal.at, rule)
    if found:
        db.report(signal.rule, rules.SEVERITY[signal.rule], signal.facts["trigger"], {"trace_id": signal.facts["trace_id"]}, found)
    else:
        timers.register_event_time_timer(signal.at + rule["minutes"] * 60_000)
    _keep(state, seen)


def _stuck(signal, state, timers, db) -> None:
    held = _held(state)
    if not signal.facts.get("finished"):
        if held is None:  # 결과가 먼저 읽혔으면(`done`) 끝난 일
            _keep(state, {**signal.facts, "at": signal.at})
            timers.register_event_time_timer(max(signal.at, timers.current_watermark()) + 1)
    elif held is not None:
        state.clear()
    elif not signal.facts["snapshot"]:
        _keep(state, {"done": True})
        timers.register_event_time_timer(signal.at + rules.DONE_KEEP_MS)


def clock_rang(name: str, key: str, now: int, state, timers, db) -> None:
    """커밋된 때를 따라가는 시계의 알람."""
    if (held := _held(state)) is None:
        return
    if name not in rules.STUCK:
        _keep(state, rules.forget(held, now, db.settings["anomaly_rules"][name]))
    elif held.get("done") or not rules.enabled(name, db.settings):
        state.clear()
    elif "late_at" not in held:
        due = held["at"] + rules.limit_ms(name, held["kind"], db.settings["anomaly_rules"])
        if now < due:
            timers.register_event_time_timer(min(due, now + rules.TICK_MS))
        else:
            _keep(state, {**held, "late_at": timers.current_processing_time()})
            timers.register_processing_time_timer(timers.current_processing_time() + rules.GRACE_MS)


def time_passed(name: str, key: str, now: int, state, timers, db) -> None:
    """실제 시간의 알람: 시한이 지난 뒤 더 기다렸는데도 결과가 없음."""
    if (held := _held(state)) is None:
        return
    if rules.enabled(name, db.settings):
        limit = rules.limit_ms(name, held["kind"], db.settings["anomaly_rules"])
        detail = {"limit_seconds": limit // 1000, "from_ms": held["at"], "to_ms": now} | ({"kind": held["kind"]} if held["kind"] else {})
        db.report(name, rules.SEVERITY[name], key, held, detail)
    state.clear()

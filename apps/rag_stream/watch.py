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


def _unpack_burst(held) -> tuple[dict, int | None]:
    if isinstance(held, list) and len(held) == 2:
        return held[0], held[1]
    return (held or {}), None


def _burst(signal, state, timers, db) -> None:
    rule = db.settings["anomaly_rules"][signal.rule]
    if not (items := rules.counted(signal.facts["items"], rule)):
        return
    held_seen, due = _unpack_burst(_held(state))
    seen, found = rules.count(held_seen, items, signal.at, rule)
    if found:
        db.report(signal.rule, rules.SEVERITY[signal.rule], signal.facts["trigger"], {"trace_id": signal.facts["trace_id"]}, found)
        _keep(state, {})
        return
    if due is None:
        due = _forget_later(timers, rule["minutes"] * 60_000)
    _keep(state, [seen, due] if seen else {})


def _forget_later(timers, ms: int) -> int:
    """들고 있는 것을 버릴 때는 실제 시간으로 잼: 밀린 것을 읽을 때는 커밋된 때의 시계가 이미 지금이라, 그것으로 재면 세자마자 버림."""
    due = timers.current_processing_time() + ms
    timers.register_processing_time_timer(due)
    return due


def _stuck(signal, state, timers, db) -> None:
    held = _held(state)
    if not signal.facts.get("finished"):
        if held is None:  # 결과가 먼저 읽혔으면(`done`) 끝난 일
            _keep(state, {**signal.facts, "at": signal.at})
            timers.register_event_time_timer(max(signal.at, timers.current_watermark()) + 1)
    elif held is None:
        if not signal.facts["snapshot"]:
            _keep(state, {"done": True})
            _forget_later(timers, rules.DONE_KEEP_MS)
    elif not held.get("done"):
        state.clear()


def clock_rang(name: str, key: str, now: int, state, timers, db) -> None:
    """커밋된 때를 따라가는 시계의 알람: 기다리는 일의 시한을 봄."""
    held = _held(state)
    if held is None or held.get("done") or "late_at" in held:
        return
    if not rules.enabled(name, db.settings):
        state.clear()
    else:
        due = held["at"] + rules.limit_ms(name, held["kind"], db.settings["anomaly_rules"])
        if now < due:
            timers.register_event_time_timer(min(due, now + rules.TICK_MS))
        else:
            _keep(state, {**held, "late_at": timers.current_processing_time()})
            timers.register_processing_time_timer(timers.current_processing_time() + rules.GRACE_MS)


def time_passed(name: str, key: str, now: int, state, timers, db) -> None:
    """실제 시간의 알람: 세던 것을 버리거나, 시한이 지난 뒤 더 기다렸는데도 결과가 없음을 알림."""
    if name not in rules.STUCK:
        _forget(state, now, timers, db.settings["anomaly_rules"][name])
        return
    held = _held(state)
    if held is not None:
        if "late_at" in held:
            _report(name, key, held, now, db)
        state.clear()


def _forget(state, now: int, timers, rule: dict) -> None:
    held = _held(state)
    if not held:
        return
    seen, due = _unpack_burst(held)
    if due is not None and now != due:  # 앞 버스트에서 남은 낡은 타이머는 재등록하지 않고 끊음
        return
    if left := rules.forget(seen, timers.current_watermark(), rule):
        new_due = _forget_later(timers, rule["minutes"] * 60_000)
        _keep(state, [left, new_due])
    else:
        _keep(state, {})


def _report(name: str, key: str, held: dict, now: int, db) -> None:
    if rules.enabled(name, db.settings):
        limit = rules.limit_ms(name, held["kind"], db.settings["anomaly_rules"])
        detail = {"limit_seconds": limit // 1000, "from_ms": held["at"], "to_ms": now} | ({"kind": held["kind"]} if held["kind"] else {})
        db.report(name, rules.SEVERITY[name], key, held, detail)

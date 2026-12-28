"""Rate-window and alert calculations for one locked counter state."""
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from rag_shared.current_version import KST
from rag_shared.limit_settings import Feature, RatePolicy


@dataclass
class Window:
    end: float
    count: int

    @classmethod
    def active(cls, stored: list | None, now: float, next_end: float):
        window = cls(*stored) if stored is not None else cls(next_end, 0)
        return window if window.end > now else cls(next_end, 0)

    def as_pair(self) -> list:
        return [self.end, self.count]


@dataclass(frozen=True)
class Decision:
    retry_at: float | None = None
    retry_after: int | None = None
    daily_alert: bool = False
    repeated_alert: bool = False


def daily_end(now: datetime, policy: RatePolicy) -> datetime:
    zone = ZoneInfo(policy.timezone)
    local = now.astimezone(zone)
    reset = datetime.combine(local.date(), policy.reset_time, zone)
    if reset.timestamp() <= now.timestamp():
        reset = datetime.combine(local.date() + timedelta(days=1), policy.reset_time, zone)
    return reset


def repeated_denial_alert(state: dict, policy: RatePolicy, now: float, history: list[float]) -> bool:
    window_start = now - policy.alert_window_seconds
    if len(history) < policy.alert_count:
        return False
    if history[-policy.alert_count] < window_start or now < state.get("alert_after", 0):
        return False
    state["alert_after"] = now + policy.alert_cooldown_seconds
    return True


def account(state: dict, feature: Feature, profile: str, policy: RatePolicy, now: datetime) -> Decision:
    """Update both windows together. Persist windows as the existing [end, count] pairs."""
    tick = now.timestamp()
    quota = policy.limits[profile][feature]
    usage = state.setdefault("usage", {}).setdefault(feature, {})
    minute_end = (math.floor(tick / policy.minute_seconds) + 1) * policy.minute_seconds
    minute = Window.active(usage.get("minute"), tick, minute_end)
    day = Window.active(usage.get("day"), tick, daily_end(now, policy).timestamp())
    blocked_until = [window.end for window, limit in ((minute, quota.minute), (day, quota.day)) if window.count >= limit]
    if not blocked_until:
        minute.count += 1
        day.count += 1
    usage.update(minute=minute.as_pair(), day=day.as_pair())

    history = state.get("denials", [])
    if blocked_until:
        history = [*history, tick]
    if history:
        keep_since = tick - policy.alert_history_seconds
        history = [value for value in history if value >= keep_since][-policy.alert_history_max_events:]
        state["denials"] = history

    document_day_full = feature == "document" and day.count >= quota.day
    daily_alert = document_day_full and usage.get("day_alert_end") != day.end
    if daily_alert:
        usage["day_alert_end"] = day.end
    if not blocked_until:
        return Decision(daily_alert=daily_alert)

    retry_at = max(blocked_until)
    repeated = repeated_denial_alert(state, policy, tick, history)
    return Decision(retry_at, math.ceil(retry_at - tick), daily_alert, repeated)


def retention_deadline(state: dict, policy: RatePolicy, now: datetime) -> datetime:
    deadlines = [now.timestamp(), state.get("alert_after", 0)]
    if denials := state.get("denials"):
        deadlines.append(denials[-1] + policy.alert_history_seconds)
    for usage in state["usage"].values():
        deadlines.extend(Window(*usage[period]).end for period in ("minute", "day"))
    return datetime.fromtimestamp(max(deadlines), KST)

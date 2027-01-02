import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import pytest
from pydantic import ValidationError

from rag_shared.auth_context import AuthContext
from rag_shared.current_version import KST
from rag_shared.rate_settings import DEFAULT_PATH, RateSettings, read_settings
from rag_shared.logs import JsonFormatter
from rag_shared.rate_accounting import account, daily_end, retention_deadline
from rag_shared.rate_checks import CHECK_COUNTER, NO_COUNTER, verify_counter
from rag_shared.rate_limits import PolicyRejected, PolicyUnavailable, RateLimiter, UPSERT_COUNTER, create_limiter, identify

SETTINGS = read_settings(DEFAULT_PATH)
POLICY = SETTINGS.rate
FIN = "employee"
MANAGER = "manager"
BEFORE_RESET = datetime(2026, 12, 3, 5, 59, 59, tzinfo=KST)


def test_default_yaml_matches_reply_20_and_is_on():
    assert POLICY.enabled
    assert set(POLICY.features.values()) == {True}
    assert (POLICY.minute_seconds, POLICY.daily_reset, POLICY.timezone) == (60, "06:00", "Asia/Seoul")
    assert (POLICY.alert_count, POLICY.alert_window_seconds, POLICY.alert_cooldown_seconds) == (5, 300, 300)
    assert (POLICY.timeout_ms, POLICY.reload_seconds, POLICY.idle_retention_seconds) == (500, 1, 172800)
    assert {profile: {route: (q.minute, q.day) for route, q in quotas.items()} for profile, quotas in POLICY.limits.items()} == {
        "employee": {"search": (60, 1000), "archive": (30, 300), "feedback": (10, 50), "qa": (10, 150), "document": (30, 200), "upload": (5, 30)},
        "manager": {"search": (120, 2000), "archive": (60, 600), "feedback": (10, 50), "qa": (10, 150), "document": (60, 400), "upload": (10, 100)},
        "pending": {"search": (60, 300), "document": (20, 100)},
        "rejected": {"search": (60, 300), "document": (20, 100)},
        "anonymous": {"search": (60, 300), "document": (20, 100)},
        "system": {"search": (300, 5000), "document": (120, 1000)},
    }

@pytest.mark.parametrize("partial", ["feature", "quota"])
def test_feedback_settings_reject_partial_groups(partial):
    data = SETTINGS.publication_data()
    if partial == "feature":
        del data["rate"]["features"]["feedback"]
    else:
        del data["rate"]["limits"]["manager"]["feedback"]
    with pytest.raises(ValueError):
        RateSettings.model_validate(data)


def test_bundled_file_has_only_the_rate_policy_and_refuses_the_moved_request_group():
    assert SETTINGS.version == 8 and set(SETTINGS.publication_data()) == {"version", "policy_sync_timeout_ms", "rate"}
    for old in ({"qa_question_max_chars": 300}, {}, None):
        with pytest.raises(ValidationError, match=r"system_setting\('request_limits'\)"):
            RateSettings.model_validate(SETTINGS.publication_data() | {"request": old})


def test_legacy_v4_policy_without_employee_upload_still_validates():
    data = SETTINGS.publication_data()
    data["version"] = 4
    del data["rate"]["limits"]["employee"]["upload"]
    validated = RateSettings.model_validate(data)
    assert "upload" not in validated.rate.limits["employee"]
    assert "upload" in validated.rate.limits["manager"]



def context(kind="user", **kw):
    return AuthContext(principal_type=kind, active_pack="base", snapshot_at=BEFORE_RESET, **kw)


def test_subject_is_bound_to_authentication_and_normalized_peer():
    uid = UUID(int=1)
    employee = identify(context(user_id=uid, status="ACTIVE", role="EMPLOYEE"), "127.0.0.1")
    manager = identify(context(user_id=uid, status="ACTIVE", role="ADMIN"), "192.0.2.11")
    assert (employee.kind, employee.identifier) == (manager.kind, manager.identifier) == ("user", str(uid))
    assert (employee.profile, manager.profile) == ("employee", "manager")
    assert identify(context(user_id=uid, status="REJECTED"), None).profile == "rejected"
    assert identify(context("system"), None).profile == "system"
    assert identify(context("anonymous"), "::ffff:192.0.2.4") == identify(context("anonymous"), "192.0.2.4")
    assert identify(context("anonymous"), "2001:0db8:0:0:0:0:0:1").identifier == "2001:db8::1"
    for ctx, host in ((context(status="ACTIVE", role="ADMIN"), "127.0.0.1"),
                      (context(user_id=uid, status="ACTIVE"), None), (context(user_id=uid), None),
                      (context("anonymous"), "proxy.local"), (context("anonymous"), None)):
        with pytest.raises(PolicyUnavailable):
            identify(ctx, host)


def test_two_limits_and_six_am_reset_are_inclusive_at_the_boundary():
    policy = POLICY.model_copy(update={"limits": {"employee": {"document": POLICY.limits["employee"]["document"].model_copy(
        update={"minute": 1, "day": 1})}}})
    state = {}
    last = account(state, "document", FIN, policy, BEFORE_RESET)
    assert last.daily_alert and last.retry_after is None
    denied = account(state, "document", FIN, policy, BEFORE_RESET + timedelta(milliseconds=100))
    assert denied.retry_after == 1 and not denied.daily_alert
    assert state["usage"]["document"]["day"][1] == state["usage"]["document"]["minute"][1] == 1
    at_reset = BEFORE_RESET + timedelta(seconds=1)
    assert daily_end(BEFORE_RESET, policy) == at_reset
    assert daily_end(at_reset, policy) == at_reset + timedelta(days=1)
    assert account(state, "document", FIN, policy, at_reset).daily_alert


def test_live_windows_keep_original_ends_and_usage_when_policy_or_role_changes():
    now = BEFORE_RESET.replace(hour=12)
    state = {}
    assert account(state, "search", MANAGER, POLICY, now).retry_after is None
    before = {key: value.copy() for key, value in state["usage"]["search"].items()}
    quota = POLICY.limits["employee"]["search"].model_copy(update={"minute": 1, "day": 1})
    changed = POLICY.model_copy(update={"minute_seconds": 10, "daily_reset": "23:00", "timezone": "UTC",
                                        "limits": {"employee": {"search": quota}}})
    blocked = account(state, "search", FIN, changed, now + timedelta(milliseconds=200))
    assert blocked.retry_at == before["day"][0] and blocked.retry_after > 60
    assert state["usage"]["search"] == before
    after_reset = datetime.fromtimestamp(before["day"][0], KST)
    assert account(state, "search", FIN, changed, after_reset).retry_after is None
    assert state["usage"]["search"]["day"][0] == daily_end(after_reset, changed).timestamp()
    assert state["usage"]["search"]["minute"][0] == after_reset.timestamp() + 10
    assert retention_deadline(state, changed, after_reset).timestamp() >= state["usage"]["search"]["day"][0]


def test_repeated_denials_combine_features_and_respect_cooldown():
    now = BEFORE_RESET.replace(hour=12, minute=0, second=0)
    quota = POLICY.limits["employee"]["document"].model_copy(update={"minute": 1, "day": 1})
    policy = POLICY.model_copy(update={"limits": {"employee": {"search": quota, "document": quota}}})
    state = {}
    account(state, "search", FIN, policy, now)
    assert account(state, "document", FIN, policy, now).daily_alert
    results = [account(state, "search" if i % 2 else "document", FIN, policy, now + timedelta(seconds=i)) for i in range(1, 7)]
    assert [r.repeated_alert for r in results] == [False] * 4 + [True, False]
    again = account(state, "search", FIN, policy, now + timedelta(seconds=306))
    assert not again.repeated_alert


@pytest.mark.parametrize("change", [
    {"timezone": "Invalid/Zone"}, {"daily_reset": "6am"}, {"minute_seconds": 0},
    {"exemptions": [{"user_id": str(UUID(int=1)), "purpose": "demo"}]},
    {"features": {"search": True}}, {"alert_count": False},
    {"alert_history_seconds": 200}, {"alert_history_max_events": 4},
])
def test_invalid_rate_policy_rejected(change):
    data = SETTINGS.model_dump(mode="json")
    data["rate"].update(change)
    with pytest.raises(ValidationError):
        RateSettings.model_validate(data)


@pytest.mark.parametrize("missing", ["flag", "employee", "manager"])
def test_partial_archive_policy_is_invalid(missing):
    raw = SETTINGS.model_dump(mode="json")
    policy = raw["rate"]
    if missing == "flag":
        del policy["features"]["archive"]
    else:
        del policy["limits"][missing]["archive"]
    with pytest.raises(ValidationError, match="supported subjects and operations"):
        RateSettings.model_validate(raw)


@pytest.mark.parametrize("sync", [0, -1, False, 30.0, "30", 29])
def test_startup_policy_budget_rejects_invalid_values_or_smaller_budget(sync):
    data = SETTINGS.model_dump(mode="json")
    data["policy_sync_timeout_ms"] = sync
    data["rate"]["timeout_ms"] = 30
    with pytest.raises(ValidationError, match="policy_sync_timeout_ms"):
        RateSettings.model_validate(data)


@pytest.mark.parametrize("sync, admission", [(1, 1), (30, 30), (200, 30)])
def test_startup_policy_budget_accepts_positive_values_covering_admission(sync, admission):
    data = SETTINGS.model_dump(mode="json")
    data["policy_sync_timeout_ms"] = sync
    data["rate"]["timeout_ms"] = admission
    assert RateSettings.model_validate(data).policy_sync_timeout_ms == sync


def test_history_survives_threshold_increase_after_cooldown():
    now = BEFORE_RESET.replace(hour=12, minute=0, second=0)
    policy = POLICY.model_copy(update={"alert_count": 2, "alert_cooldown_seconds": 3})
    state = {"usage": {"search": {"minute": [now.timestamp() + 60, 400], "day": [now.timestamp() + 3600, 2000]}}}
    alerts = [account(state, "search", FIN, policy, now + timedelta(seconds=n)).repeated_alert for n in range(4)]
    assert alerts == [False, True, False, False]
    assert len(state["denials"]) == 4
    larger = policy.model_copy(update={"alert_count": 5})
    assert account(state, "search", FIN, larger, now + timedelta(seconds=4)).repeated_alert


def test_history_survives_observation_expansion_and_obeys_both_storage_bounds():
    now = BEFORE_RESET.replace(hour=12, minute=0, second=0)
    tick = now.timestamp()
    policy = POLICY.model_copy(update={"alert_count": 3, "alert_window_seconds": 1, "alert_history_seconds": 10,
                                       "alert_history_max_events": 4})
    state = {"usage": {"search": {"minute": [tick + 60, 400], "day": [tick + 60, 2000]}}}
    for seconds in (0, 2, 4, 6, 8):
        assert not account(state, "search", FIN, policy, now + timedelta(seconds=seconds)).repeated_alert
    assert state["denials"] == [tick + 2, tick + 4, tick + 6, tick + 8]
    larger = policy.model_copy(update={"alert_window_seconds": 10})
    assert account(state, "search", FIN, larger, now + timedelta(seconds=15)).repeated_alert
    assert state["denials"] == [tick + 6, tick + 8, tick + 15]


def test_admission_prunes_expired_history_before_policy_expands():
    now = BEFORE_RESET.replace(hour=12, minute=0, second=0)
    quota = POLICY.limits["employee"]["search"].model_copy(update={"minute": 1})
    policy = POLICY.model_copy(update={"limits": {"employee": {"search": quota}}, "alert_count": 2,
                                       "alert_history_seconds": 60, "alert_window_seconds": 60})
    state = {}
    assert account(state, "search", FIN, policy, now).retry_after is None
    assert account(state, "search", FIN, policy, now).retry_after == 60
    assert account(state, "search", FIN, policy, now + timedelta(seconds=61)).retry_after is None
    assert not state["denials"]

    expanded = policy.model_copy(update={"alert_history_seconds": 120, "alert_window_seconds": 120})
    blocked = account(state, "search", FIN, expanded, now + timedelta(seconds=80))
    assert blocked.retry_after == 40 and not blocked.repeated_alert


def test_admission_preserves_only_latest_valid_denials_without_adding_one():
    now = BEFORE_RESET.replace(hour=12, minute=0, second=0)
    tick = now.timestamp()
    state = {"denials": [tick - 61, tick - 60, tick - 59, tick - 58]}
    policy = POLICY.model_copy(update={"alert_history_seconds": 60, "alert_window_seconds": 60,
                                       "alert_history_max_events": 2, "alert_count": 2})
    assert account(state, "search", FIN, policy, now).retry_after is None
    assert state["denials"] == [tick - 59, tick - 58]
    larger = policy.model_copy(update={"alert_history_max_events": 3, "alert_count": 3})
    quota = larger.limits[FIN]["search"].model_copy(update={"minute": 1})
    larger = larger.model_copy(update={"limits": {FIN: {"search": quota}}})
    assert account(state, "search", FIN, larger, now + timedelta(seconds=1)).repeated_alert


def test_json_logging_serializes_public_diagnostics_only():
    record = logging.LogRecord("test", logging.WARNING, __file__, 1, "limited", (), None)
    record.event, record.trace_id = "rate_limit.blocked", "doc-test"
    record.api_path, record.subject_kind, record.reset_at = "/api/v1/documents/{doc_id}", "user", "2026-12-03T06:00:00+09:00"
    record.subject_key, record.user_id = "synthetic-digest", "synthetic-user"
    result = JsonFormatter("api").format(record)
    assert all(x in result for x in (record.event, record.trace_id, record.api_path, record.subject_kind, record.reset_at))
    assert "synthetic-" not in result


class _FakeConn:
    def __init__(self, counter_ok=True, policy_row=None):
        self.counter_ok = counter_ok
        self.policy_row = policy_row
        self.executed: list[str] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, *_args):
        if sql == CHECK_COUNTER:
            if isinstance(self.counter_ok, Exception):
                raise self.counter_ok
            return self.counter_ok
        return "api_rate.policy"

    async def execute(self, sql, *_args):
        self.executed.append(sql)

    async def fetchrow(self, _sql, *_args):
        return self.policy_row


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn

    async def fetchval(self, sql, *args):
        return await self.conn.fetchval(sql, *args)


def test_verify_counter_accepts_true_and_rejects_false_or_pg_errors():
    asyncio.run(verify_counter(_FakeConn(True), timeout_s=1.0))
    for bad in (False, asyncpg.InsufficientPrivilegeError("denied"), asyncpg.UndefinedTableError("missing")):
        with pytest.raises(PolicyUnavailable, match="api_rate.counter") as exc_info:
            asyncio.run(verify_counter(_FakeConn(bad), timeout_s=1.0))
        assert str(exc_info.value) == NO_COUNTER


def test_publish_enabled_checks_counter_before_updating_policy():
    existing = {"version": 1, "digest": "old", "settings": POLICY.model_dump_json(), "key_fingerprint": None}
    conn = _FakeConn(counter_ok=False, policy_row=existing)
    limiter = RateLimiter(_FakePool(conn), bytes(32), SETTINGS)
    with pytest.raises(PolicyUnavailable) as exc_info:
        asyncio.run(limiter.publish(SETTINGS))
    assert str(exc_info.value) == NO_COUNTER
    assert not any(sql.startswith("UPDATE ") for sql in conn.executed)


def test_publish_stale_enabled_policy_rejects_before_counter_check():
    newer = {"version": 99, "digest": "new", "settings": POLICY.model_dump_json(), "key_fingerprint": None}
    conn = _FakeConn(counter_ok=False, policy_row=newer)
    conn.fetchval = AsyncMock(side_effect=AssertionError("counter check must not run for stale policy"))
    limiter = RateLimiter(_FakePool(conn), bytes(32), SETTINGS)
    with pytest.raises(PolicyRejected):
        asyncio.run(limiter.publish(SETTINGS))


def test_publish_disabled_skips_counter_check():
    off_settings = SETTINGS.model_copy(update={"rate": POLICY.model_copy(update={"enabled": False})})
    row = {"version": off_settings.version, "digest": "", "settings": off_settings.rate.model_dump_json(), "key_fingerprint": None}
    conn = _FakeConn(counter_ok=False, policy_row=row)
    conn.fetchval = AsyncMock(side_effect=AssertionError("counter check must not run when disabled"))
    limiter = RateLimiter(_FakePool(conn), None, off_settings)
    with pytest.raises(ValueError):  # digest mismatch after INSERT proves counter check was skipped
        asyncio.run(limiter.publish(off_settings))
    assert conn.executed


def test_create_limiter_verifies_counter_only_when_active_policy_is_enabled(monkeypatch):
    key = bytes(32)
    fp = hashlib.sha256(key).hexdigest()
    monkeypatch.setattr("rag_shared.rate_limits.startup_settings", lambda: SETTINGS)
    monkeypatch.setattr("rag_shared.rate_limits._startup_key", lambda: key)

    enabled_row = {"version": SETTINGS.version, "digest": "x", "settings": POLICY.model_dump_json(), "key_fingerprint": fp}
    with pytest.raises(PolicyUnavailable) as exc_info:
        asyncio.run(create_limiter(_FakePool(_FakeConn(counter_ok=False, policy_row=enabled_row)), publisher=False))
    assert str(exc_info.value) == NO_COUNTER

    off_policy = POLICY.model_copy(update={"enabled": False})
    disabled_row = {"version": SETTINGS.version, "digest": "x", "settings": off_policy.model_dump_json(), "key_fingerprint": None}
    limiter = asyncio.run(create_limiter(_FakePool(_FakeConn(counter_ok=False, policy_row=disabled_row)), publisher=False))
    assert limiter is not None


def test_upsert_counter_supplies_explicit_column_defaults():
    compact = " ".join(UPSERT_COUNTER.split())
    assert "INSERT INTO api_rate.counter (subject_key, state, last_seen, retain_until)" in compact
    assert "VALUES ($1, '{}'::jsonb, clock_timestamp(), '-infinity'::timestamptz)" in compact
    assert "ON CONFLICT (subject_key) DO UPDATE SET subject_key = EXCLUDED.subject_key RETURNING state" in compact

"""계정 화면이 알린 날(`personal_data_removal_on`)보다 일찍 지우지 않음: 실제 폐기 명령과 그 표의 기록, 실제 API(`rag_app`). 날이 가는 것은 감사의 시각을 앞으로 옮겨 흉내 냄."""
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest
from offboarding_common import LEAVER, Scene
from test_offboarding_purge import job_logs, scene, tokenizer  # noqa: F401
from test_offboarding_review import ASK, removed, state, untouched

from rag_shared.current_version import today_kst

DOC = "IT-FIN-801"


def day(n: int) -> str:
    return (today_kst() + timedelta(days=n)).isoformat()


async def shown(k: Scene, status: str = "INACTIVE", user: UUID = LEAVER) -> str | None:
    r = await k.s.admin.get("/admin/v1/accounts", params={"status": status, "limit": 100}, headers={"x-actor": "company_admin"})
    assert r.status_code == 200, r.text
    [item] = [item for item in r.json()["accounts"] if item["user_id"] == str(user)]
    return item["personal_data_removal_on"]


async def pass_days(k: Scene, n: int) -> None:
    await k.owner.execute("UPDATE auth_audit_log SET created_at = created_at - make_interval(days => $1) WHERE action = 'deactivate'", n)


async def close_expired(k: Scene) -> int:
    """새벽 작업이 부르는 것. 낮에 손으로 부르거나 회사가 저녁으로 옮긴 때와 같음."""
    conn = await asyncpg.connect(k.s.pipe_pool._connect_args[0].replace("rag_pipeline", "rag_batch"))
    try:
        return await conn.fetchval("SELECT fn_deactivate_expired_accounts()")
    finally:
        await conn.close()


def test_a_person_closed_later_the_same_day_is_not_removed_before_the_day_told_when_saving(scene):
    async def go(k: Scene):
        await k.publish(DOC, ASK)
        await k.enabled()
        await k.person(status="active")
        r = await k.s.admin.put(f"/admin/v1/accounts/{LEAVER}/access-end-date", json={"access_end_date": day(-1)}, headers={"x-actor": "company_admin"})
        assert r.status_code == 200 and r.json()["personal_data_removal_on"] == await shown(k, "ACTIVE") == day(31)
        assert await close_expired(k) == 1
        assert await shown(k) == day(31)
        await pass_days(k, 30)
        assert await shown(k) == day(1) and await k.purge() == (0, 0, 0) and await untouched(k, DOC) and await state(k) == "waiting"
        assert await shown(k) == day(1)  # 이제 기록과 감사가 둘 다 있음
        await k.owner.execute("UPDATE offboarding_purge SET deactivated_at = deactivated_at - interval '1 day'")
        await pass_days(k, 1)
        assert await shown(k) == day(0) and await k.purge() == (0, 1, 0) and await removed(k, DOC)
        assert await shown(k) == day(0) and await state(k) == "done"  # 지운 날
    scene(go)


@pytest.mark.parametrize("reason", ["access_end_date_expired", "휴직"])
def test_an_account_picked_by_hand_shows_the_day_it_was_picked(scene, reason):
    async def go(k: Scene):
        await k.publish(DOC, ASK)
        await k.enabled()
        await k.person()
        await k.account_event(3, reason=reason)
        assert await shown(k) == (day(28) if reason != "휴직" else None)
        assert await k.pick(LEAVER) == (0, 1, 0) and await removed(k, DOC)
        assert await shown(k) == day(0)
        await k.setting(enabled=False)
        assert await shown(k) == day(0)  # 꺼도 지운 것은 지운 것
    scene(go)


def test_a_person_whose_audit_left_the_database_first_keeps_the_day(scene):
    async def go(k: Scene):
        await k.publish(DOC, ASK)
        await k.enabled(500)
        await k.setting(wait_days=365)
        await k.person()
        await k.account_event(280)
        assert await k.purge() == (0, 0, 0) and await shown(k) == day(86)
        await k.owner.execute("DELETE FROM auth_audit_log WHERE action = 'deactivate'")
        assert await shown(k) == day(86)
        await k.setting(wait_days=280)
        assert await shown(k) == day(1) and await k.purge() == (0, 0, 0) and await untouched(k, DOC)
        await k.setting(wait_days=279)
        assert await shown(k) == day(0) and await k.purge() == (0, 1, 0) and await removed(k, DOC)
    scene(go)

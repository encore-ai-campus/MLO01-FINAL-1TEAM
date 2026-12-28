"""회사가 올리기 · 검수 규칙을 저장하면 앱을 다시 시작하지 않아도 다음 요청부터 APP 과 접수 앱이 함께 따르는지. 실제 계정 · 실제 앱 둘.

규칙을 저장하는 사이에 돌던 요청은 시작할 때의 규칙으로 끝까지 간다. 무작위 규칙에서도 볼 수 없는 문서는 시스템 관리자 밖에서 열리지 않는다.
"""
import asyncio
import random
from contextlib import asynccontextmanager

import asyncpg
from company_rules import COMPANIES, new_setting, read_by_hand, sees
from test_api_documents_admin import DOCS
from test_api_rate_limits import HR
from test_api_settings import SYNC_TOKEN, _seed_base
from test_document_permissions import ADMIN_ALL, WHO as PEOPLE, WHY, Tries, blocked, save, seeded
from test_document_rules_before import DOCUMENTS, EMP_UID, VERSIONS, _ctx, sign_in
from test_moved_setting import KEY, app_running, markdown, pipe_running, screen

from rag_api.settings.pipe_sync import PipeSyncClient
from rag_shared.auth_context import get_auth_context
from rag_shared.policy_settings import DEFAULTS

WHO = {**PEOPLE, "emp_lgl": _ctx(HR, "EMPLOYEE", "LGL")}
LAW, LOW, OJT, NA, DA, *_ = COMPANIES.values()


class Company:
    """APP 과 접수 앱을 함께 띄운 회사 하나."""

    def __init__(self, db, client, pipe, intake):
        self.db, self.owner, self.client, self.pipe, self.intake = db, db.owner, client, pipe, intake
        self.count, self.version = 100, 0

    async def save(self, rules: dict) -> None:
        await save(self.client, KEY, rules, self.version)
        self.version += 1

    async def upload(self, actor: str, dept: str, kind: str = "ojt_guide") -> str | int:
        """새 문서를 올림: 어디로 가는지, 막히면 상태 코드."""
        self.count += 1
        doc_id = f"IT-{dept}-{self.count}"
        data = markdown(doc_id, dept).replace(b"doc_type: ojt_guide", f"doc_type: {kind}".encode())
        r = await self.intake.post("/admin/v1/ingestion/uploads", data={"mode": "new"}, files={"file": ("a.md", data, "text/markdown")}, headers={"x-actor": actor})
        if r.status_code != 202:
            return r.status_code
        review = await self.owner.fetchval("SELECT (detail_json ->> 'requires_review')::boolean FROM auth_audit_log WHERE action = 'doc_upload' AND detail_json ->> 'doc_id' = $1", doc_id)
        return "검수" if review else "게시"

    async def waiting(self, actor: str) -> list[str] | int:
        r = await self.client.get(DOCS, headers={"x-actor": actor}, params={"view": "review"})
        return sorted(d["doc_id"] for d in r.json()["documents"]) if r.status_code == 200 else r.status_code

    async def approve(self, actor: str, doc: str, tag: str) -> int:
        return (await self.client.post(f"{DOCS}/{doc}/versions/{VERSIONS[doc, tag]}/approve", headers={"x-actor": actor}, **WHY)).status_code


@asynccontextmanager
async def company(monkeypatch):
    async with seeded() as db:
        await _seed_base(db.owner)
        auth = sign_in(WHO)
        async with app_running(db, monkeypatch, auth) as (app, client), pipe_running(db, monkeypatch, auth) as (pipe, intake):
            app.state.pipe_sync_client = PipeSyncClient(intake, token=SYNC_TOKEN, timeout_s=1.0)
            yield Company(db, client, pipe, intake)


def test_each_company_changes_who_uploads_and_reviews_without_a_restart(monkeypatch):
    async def run():
        async with company(monkeypatch) as c:
            assert (await c.waiting("emp_lgl"), await c.waiting("admin")) == (403, ["R-A-IN", "R-A-OUT", "R-BROKEN", "R-C", "R-SELF"])

            await c.save(LAW)  # 검수는 법무팀 직원이
            assert (await c.waiting("emp_lgl"), await c.waiting("emp")) == (["R-C"], 403)  # 볼 수 없는 재무팀 문서와 못 읽는 머리말은 빠짐
            assert (await c.approve("fin", "R-C", "v1.2"), await c.approve("emp_lgl", "R-C", "v1.2")) == (403, 409)  # 권한은 지나감. 이미 진행 중인 승인이 있음
            assert (await c.upload("emp_lgl", "LGL"), await c.upload("emp_lgl", "FIN"), await c.upload("fin", "FIN", "official_policy")) == ("검수", 403, "검수")

            await c.save(LOW)  # 전사 관리자는 C · D급만 검수
            assert (await c.waiting("admin"), await c.waiting("emp_lgl")) == (["R-BROKEN", "R-C"], 403)
            assert (await c.approve("admin", "R-A-IN", "v1.2"), await c.upload("admin", "HR", "official_policy")) == (403, "게시")

            await c.save(OJT)  # OJT 는 모든 직원이, 사규는 인사팀만
            assert (await c.upload("emp", "HR"), await c.upload("emp", "HR", "official_policy"), await c.upload("emp_hr", "HR", "official_policy")) == ("검수", 403, "검수")

            await c.save(NA)  # 서식 · OJT 는 바로 게시, 사규는 검수
            assert (await c.upload("fin", "FIN"), await c.upload("fin", "FIN", "official_policy"), await c.upload("emp", "HR")) == ("게시", "검수", 403)

            await c.save(DA)  # 모두 검수, 지정 검수자만
            assert (await c.upload("admin", "HR"), await c.waiting("fin")) == ("검수", []) and await c.waiting("picked") == ["R-C"]  # 재무팀만 읽는 문서와, 인사팀만 읽는 A급은 안 보임

            for rules in COMPANIES.values():  # 화면이 받는 값과 접수의 답
                await c.save(rules)
                for actor in ("admin", "fin", "emp", "emp_hr"):
                    rows = (await screen(c.client, actor))["upload_rules"]
                    for dept, kind in (("HR", "ojt_guide"), ("FIN", "official_policy")):
                        want = [read_by_hand(rows, action, dept, kind, "C", "md") for action in ("upload_new", "publish_new")]
                        assert await c.upload(actor, dept, kind) == (("게시" if want[1] else "검수") if want[0] else 403), (actor, dept, kind)

    asyncio.run(run())


def test_requests_running_while_the_rules_are_saved_end_by_the_rules_they_started_with(monkeypatch):
    """접수 하나와 승인 하나를 도중에 멈춰 두고 규칙을 좁힘: 멈춘 둘은 처음 규칙으로 끝나고, 그 사이의 새 요청은 새 규칙으로 막힘."""
    async def run():
        async with company(monkeypatch) as c:
            await c.save({**OJT, "rules": [*OJT["rules"], *LAW["rules"][-1:]]})
            asked, go, lookup = asyncio.Event(), asyncio.Event(), c.pipe.state.lookup_doc

            async def held(doc_id: str):  # 앞쪽 권한 확인 뒤, 접수의 판정 앞
                asked.set()
                await go.wait()
                return await lookup(doc_id)
            c.pipe.state.lookup_doc = held
            uploading = asyncio.create_task(c.upload("emp", "HR"))
            await asked.wait()
            c.pipe.state.lookup_doc = lookup
            holder = await asyncpg.connect(c.db.dsn("postgres"))
            try:
                async with holder.transaction():
                    await holder.execute("SELECT 1 FROM document WHERE doc_id = 'R-C' FOR UPDATE")
                    approving = asyncio.create_task(c.approve("emp_lgl", "R-C", "v1.2"))
                    await blocked(c.owner)
                    await c.save(DEFAULTS[KEY].model_dump(mode="json"))
                    assert (await c.upload("emp", "HR"), await c.approve("emp_lgl", "R-C", "v1.2")) == (403, 403)
                go.set()
                assert (await uploading, await approving) == ("검수", 409)  # 승인은 권한을 지나 진행 중인 작업에서 멈춤. 새 규칙이면 403
            finally:
                await holder.close()

    asyncio.run(run())


def hand_reads(policy, ctx) -> list:
    """이 사람에게 맞는 검수의 줄(앱의 함수를 쓰지 않음)."""
    return [rule for rule in policy.rules if {"approve", "reject"} & set(rule.actions) and ctx.role in rule.who.roles and (rule.who.depts == ("*",) or ctx.dept_code in rule.who.depts)]


def reaches(rule, ctx, owner: str, kind: str, level: str) -> bool:
    where = rule.scope == "all" or owner in ([ctx.dept_code] if rule.scope == "own_dept" else rule.scope)
    return where and kind in rule.doc_types and level in rule.security_levels


def test_no_review_rule_opens_a_document_the_person_may_not_see():
    """무작위 규칙 60벌: 볼 수 없는 문서는 시스템 관리자만 검수하고 막히면 감사가 남음. 올리기의 줄만 받은 사람에게는 검수 화면이 안 열림."""
    async def run():
        rnd, seen = random.Random(27), {"숨김": 0, "올리기만": 0, "열림": 0}
        waiting = [(doc, owner, kind, level, depts, versions[-1][0]) for doc, owner, kind, level, depts, versions in DOCUMENTS if versions[-1][1] == "pending_review"]
        async with seeded() as db:
            conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
            try:
                call = Tries(conn)
                call.app.dependency_overrides[get_auth_context] = sign_in(WHO)
                for _ in range(60):
                    policy, actor = new_setting(rnd), rnd.choice(sorted(set(WHO) - {"no_dept", "admin_blank", "picked_blank"}))
                    ctx, rows = WHO[actor], hand_reads(policy, WHO[actor])
                    call.rules([{**ADMIN_ALL, "who": {"roles": ["ADMIN"], "users": [str(EMP_UID)]}}])  # 관리로 보이는 문서를 빼고 견줌
                    call.app.state.settings_snapshot.upload_review_permissions = policy
                    got = await call(actor, "GET", "?view=review")
                    if ctx.user_id != EMP_UID or ctx.role != "ADMIN":
                        assert (got["status"] == 200) == bool(rows), (actor, policy)
                    seen["올리기만"] += not rows and any({"upload_new", "upload_version"} & set(r.actions) and ctx.role in r.who.roles for r in policy.rules)
                    listed = {d["doc_id"] for d in got["body"]["documents"]} if got["status"] == 200 else set()
                    for doc, owner, kind, level, depts, tag in waiting:
                        outside = not sees(ctx, level, depts)
                        opened = await call(actor, "GET", f"/{doc}/versions/{VERSIONS[doc, tag]}/diff")
                        where = (actor, doc, opened["status"], policy)
                        assert (opened["status"] == 200) == (doc in listed), where
                        can = any(reaches(rule, ctx, owner, kind, level) for rule in rows)
                        assert (opened["status"] == 200) == (can and (ctx.role == "ADMIN" or not outside and doc != "R-BROKEN")), where
                        seen["열림"] += opened["status"] == 200
                        audits = [(action, detail["via"]) for action, _, detail in opened["audit"]]
                        if opened["status"] == 200:
                            assert audits == [("doc_view", "review_diff")], where
                        elif can:
                            assert opened["status"] == 404 and audits == [("acl_denied", "review")], where
                            seen["숨김"] += 1
                        if outside and ctx.role != "ADMIN":
                            for verb in ("approve", "reject"):
                                assert (await call(actor, "POST", f"/{doc}/versions/{VERSIONS[doc, tag]}/{verb}", WHY["json"]))["status"] in (403, 404), where
            finally:
                await conn.close()
        assert min(seen.values()) > 5, seen

    asyncio.run(run())

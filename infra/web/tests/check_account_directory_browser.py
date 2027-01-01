"""Offline PC regression for the account workspace. Run directly with Playwright installed."""
from pathlib import Path
from unittest import TestCase, main
from uuid import UUID

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

UI = Path(__file__).resolve().parents[3] / "apps/ui"
ORIGIN = "https://ui.invalid"
BASE = "/ui/account-api/accounts"


def account(n, role="employee", status="active"):
    return dict(user_id=str(UUID(int=n)), login_id=f"test{n}", name=f"직원 {n}",
                dept_code="TEST", role=role, status=status)


class DirectoryBrowser(TestCase):
    def setUp(self):
        engine = self.enterContext(sync_playwright())
        self.browser = engine.chromium.launch(channel="chrome", headless=True)
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(service_workers="block", viewport={"width": 1366, "height": 768})
        self.page.set_default_timeout(2500)
        self.rows = [account(1), account(2)]
        self.actor = "admin"
        self.candidates = []
        self.applications = []
        self.details = {}
        self.response = None
        self.writes = []
        self.failure = False
        self.page.route("**/*", self.serve)

    def serve(self, route):
        req = route.request
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        path = req.url[len(ORIGIN):]
        if path == "/":
            env = Environment(loader=FileSystemLoader(UI / "templates"), autoescape=True)
            markup = env.get_template("_people_center.html").render(account={"role": self.actor}, departments={})
            script = '<script type="module">import {start} from "/people-center.js";start(document.querySelector("main"))</script>'
            return route.fulfill(content_type="text/html; charset=utf-8", body=(
                f'<!doctype html><html lang="ko"><meta charset="utf-8"><main data-role="{self.actor}">'
                + markup + "</main>" + script + "</html>"))
        if path in ("/people-center.js", "/people-request.js"):
            return route.fulfill(path=UI / "static/js" / path[1:], content_type="application/javascript")
        if req.method == "POST":
            self.writes.append(path)
            if self.response:
                return route.fulfill(json=self.response)
            return route.fulfill(json={"status": {"lock": "locked", "unlock": "active",
                                                   "deactivate": "inactive"}[path.split("/")[-1]]})
        if path == BASE + "/candidates":
            return route.fulfill(json={"candidates": self.candidates})
        if path == "/ui/account-api/applications":
            return route.fulfill(json={"applications": self.applications})
        if self.failure:
            return route.fulfill(status=503, json={"error": {}})
        if path in self.details:
            return route.fulfill(json=self.details[path])
        if path == BASE:
            return route.fulfill(json={"accounts": self.rows})
        for record in self.rows:
            if path == BASE + "/" + record["user_id"]:
                return route.fulfill(json=record)
        return route.fulfill(status=404, json={"error": {}})

    def open(self):
        self.page.goto(ORIGIN)
        self.page.wait_for_function("""() => {
          const state = document.querySelector('#directory-state') || document.querySelector('#application-state');
          return !state.textContent.includes('확인하고');
        }""")

    def operate(self, n, action):
        t = self.page
        t.click(f'[data-user="{UUID(int=n)}"] [data-view]')
        t.click(f'[data-operation="{action}"]')
        self.submit()

    def submit(self):
        t = self.page
        t.fill("#operation-password", "synthetic")
        t.press("#operation-password", "Enter")
        t.wait_for_selector("#account-detail", state="hidden")

    def test_mixed_roles(self):
        roles = ["admin", "dept_manager", "employee", "new_hire", "company_admin", "staff_extra", "constructor"]
        self.rows = [account(i, role) for i, role in enumerate(roles, 1)]
        self.open()
        t = self.page
        self.assertEqual(t.locator("[data-user]").count(), len(roles))
        self.assertEqual(t.locator("[data-user] td:nth-child(3)").all_text_contents(),
                         ["시스템 관리자", "부서장", "일반 직원", "신입 사원", "전사 관리자", "staff_extra", "constructor"])
        t.select_option("#directory-role", "staff_extra")
        self.assertEqual(t.locator("[data-user]").count(), 1)
        t.click("[data-user] [data-view]")
        expect(t.locator(".people-facts")).to_contain_text("staff_extra")

    def test_reject_malformed_fields(self):
        for change in ({"role": "<b>admin</b>"}, {"role": "system"}, {"role": 42}, {"role": "a" * 33},
                       {"status": "approved"}, {"user_id": "invalid"}):
            with self.subTest(change=change):
                self.rows = [dict(account(1), **change)]
                self.open()
                expect(self.page.locator("[data-user]")).to_have_count(0)
                expect(self.page.locator("#directory-state")).to_contain_text("확인하지 못했습니다")

    def test_failed_missing_and_wrong_target(self):
        t = self.page
        self.open()
        self.operate(1, "deactivate")
        result = t.locator("#people-result")
        self.failure = True
        result.get_by_role("button").click()
        expect(t.locator("#directory-state")).to_contain_text("인증 서비스")
        expect(result).to_contain_text("상태 확인 필요")
        self.failure = False
        for records in ([], [account(2, status="inactive")], [account(1, status="locked")]):
            self.rows = records
            result.get_by_role("button").click()
            expect(t.locator("#directory-role")).to_be_enabled()
            expect(result).to_contain_text("상태 확인 필요")
        self.rows = [account(1, status="inactive")]
        result.get_by_role("button").click()
        expect(result).to_contain_text("처리 결과 · 비활성")
        self.assertEqual(len(self.writes), 1)

    def test_late_response_cannot_confirm_another_operation(self):
        t = self.page
        self.open()
        self.operate(1, "lock")
        expect(t.locator("#directory-role")).to_be_enabled()
        # Delay one decoded response even if the browser aborts its fetch.
        t.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (...args) => {
            window.fetch = original;
            const response = await original(...args);
            const snapshot = await response.json();
            Object.defineProperty(response, 'json', {value: () =>
              new Promise(done => { window.resumeRead = () => done(snapshot); })});
            return response;
          };
        }""")
        self.rows[0]["status"] = "locked"
        t.locator("#people-result button").click()
        t.wait_for_function("typeof window.resumeRead === 'function'")
        t.click("#directory-refresh")
        expect(t.locator("#directory-role")).to_be_enabled()
        self.operate(1, "unlock")
        expect(t.locator("#directory-role")).to_be_enabled()
        t.evaluate("window.resumeRead()")
        expect(t.locator("#people-result")).to_contain_text("잠금 해제 요청 처리됨 · 상태 확인 필요")
        self.rows[0]["status"] = "active"
        t.click("#people-refresh")
        expect(t.locator("#people-result")).to_contain_text("잠금 해제 처리 결과 · 사용 중")
        self.assertEqual(len(self.writes), 2)

    def test_provisioned_head_is_pending_not_an_active_account(self):
        t = self.page
        uid = str(UUID(int=3))
        self.candidates = [dict(recipient=uid, name="대상", dept_code="TEST", role="dept_manager")]
        self.response = {"status": "approved"}
        self.open()
        t.select_option("#candidate-recipient", uid)
        t.click("#apply-account")
        self.submit()
        expect(t.locator("#people-result")).to_contain_text("상태 확인 필요")
        self.rows.append(account(3, "dept_manager", "pending"))
        t.click("#people-result button")
        expect(t.locator("#people-result")).to_contain_text("최초 비밀번호")
        self.assertEqual(self.writes, [BASE + "/department-head"])

    def test_staff_application_checks_recipient(self):
        t = self.page
        self.actor = "dept_manager"
        uid = str(UUID(int=3))
        candidate = dict(recipient=uid, name="대상", dept_code="TEST", role="new_hire")
        self.candidates = [candidate]
        self.response = {"id": str(UUID(int=5)), "status": "pending"}
        self.applications = [dict(candidate, **self.response)]
        self.applications[0]["recipient"] = str(UUID(int=7))
        self.open()
        t.select_option("#candidate-recipient", uid)
        t.click("#apply-account")
        self.submit()
        expect(t.locator("#people-result")).to_contain_text("상태 확인 필요")
        self.applications[0]["recipient"] = uid
        t.click("#people-result button")
        expect(t.locator("#people-result")).to_contain_text("계정 신청 처리 결과")
        self.assertEqual(self.writes, ["/ui/account-api/applications"])

    def test_stale_then_retry(self):
        self.open()
        self.operate(1, "lock")
        t = self.page
        result = t.locator("#people-result")
        expect(result).to_contain_text("상태 확인 필요", timeout=1500)
        expect(result).not_to_contain_text("처리 결과")
        self.rows[0]["status"] = "locked"
        result.get_by_role("button").click()
        expect(result).to_contain_text("처리 결과")
        self.assertEqual(self.writes, [BASE + "/" + str(UUID(int=1)) + "/lock"])

    def test_capped_list_retries_only_the_target_detail(self):
        self.open()
        t = self.page
        t.click('[data-user="' + str(UUID(int=1)) + '"] [data-view]')
        t.click('[data-operation="lock"]')
        self.rows = [account(n, status="locked") for n in range(2, 102)]
        self.submit()
        expect(t.locator("[data-user]")).to_have_count(100)
        path = BASE + "/" + str(UUID(int=1))
        result = t.locator("#people-result")
        for n in (2, 1):
            self.details[path] = account(n, status="locked")
            with t.expect_response(lambda response: response.url == ORIGIN + path):
                result.get_by_role("button").click()
            if n == 2:
                expect(result).to_contain_text("상태 확인 필요")
        expect(result).to_contain_text("직원 1 · 계정 잠금 처리 결과")
        self.assertEqual(self.writes, [path + "/lock"])


if __name__ == "__main__":
    main()

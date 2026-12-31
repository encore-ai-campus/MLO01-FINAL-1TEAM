"""PC Chrome regression for HR and technical notifications. No network or sign-in."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main
from uuid import UUID

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

UI = Path(__file__).resolve().parents[3] / "apps/ui"
ORIGIN = "https://ui.invalid"


class OnboardingInbox(TestCase):
    def setUp(self):
        engine = self.enterContext(sync_playwright())
        browser = engine.chromium.launch(channel="chrome", headless=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(service_workers="block", viewport={"width": 1366, "height": 768})
        self.page.route("**/*", self.serve)

    def serve(self, route):
        req = route.request
        if req.method != "GET" or not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        path = req.url[len(ORIGIN):]
        if path == "/":
            def url_for(name, **params):
                if name == "ui-groupware":
                    return SimpleNamespace(path="/home")
                return "/static/" + params["path"]

            env = Environment(loader=FileSystemLoader(UI / "templates"), autoescape=True)
            request = SimpleNamespace(url_for=url_for, app=SimpleNamespace(state={}))
            account = dict(role="dept_manager" if self.hr else "admin", user_id=str(UUID(int=1)))
            html = env.get_template("_onboarding.html").render(request=request, account=account, departments={})
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if path in ("/static/js/onboarding.js", "/static/css/onboarding.css"):
            return route.fulfill(path=UI / path[1:])
        if path == "/account-api/hires/context":
            return route.fulfill(json=dict(auth_mode=self.mode, can_hr=self.hr, can_it=not self.hr))
        if path == "/account-api/notifications":
            return route.fulfill(json=dict(notifications=self.rows))
        return route.abort()

    def inbox(self, results, *, mode="ad", hr=False, events=None, extra_fields=False):
        self.hr, self.mode = hr, mode
        self.rows = []
        for index, result in enumerate(results, 2):
            kind, status = events[index - 2] if events is not None else ("registered", "scheduled")
            details = dict(status=status, name="합성")
            if not hr or extra_fields:
                details.update(auth_mode=mode, ad_result=result)
            self.rows.append(dict(id=str(UUID(int=index)), audience="hr" if hr else "it",
                                  kind=kind, details=details, read=True))
        # A fragment-only navigation would reuse the previous audience's document.
        self.page.goto("about:blank")
        self.page.goto(ORIGIN + "/#inbox")
        cards = self.page.locator(".ob-feed article")
        expect(cards).to_have_count(len(results))
        return cards

    def test_creation_and_activation_are_distinct_for_both_audiences(self):
        events = [("created", "provisioning"), ("created", "active"), ("registered", "provisioning"),
                  ("created", "scheduled"), ("created", "pending_setup"), ("created", "inactive")]
        for hr in (True, False):
            with self.subTest(hr=hr):
                cards = self.inbox(["created", "created", "queued", "created", "created", "created"],
                                   events=events, hr=hr)
                self.assertEqual(cards.first.locator("strong").first.inner_text(), "계정 생성 완료")
                self.assertIn("사번" if hr else "인증 방식", cards.first.inner_text())
                self.assertEqual(cards.locator("dt:text-is('상태') + dd").all_text_contents(),
                                 ["활성화 대기", "사용 가능", "계정 생성 중", "입사 예정", "최초 설정 대기", "비활성"])
                self.assertNotIn("계정 생성 중", cards.first.inner_text())
                if hr:
                    for label in ("인증 방식", "기술 조치", "로그인 ID", "그룹·조직 단위 배치"):
                        self.assertNotIn(label, self.page.locator(".ob-feed").inner_text())

    def test_ad_result_does_not_change_account_status(self):
        cards = self.inbox(["queued", "accepted", "created", "failed", "other", None, "constructor", ["created"]])
        labels = ["대기", "처리 중", "생성 완료", "실패", "확인 필요", "확인 필요", "확인 필요", "확인 필요"]
        actual = cards.locator("dt:text-is('그룹·조직 단위 배치') + dd").all_text_contents()
        self.assertEqual(actual, labels)
        self.assertEqual(cards.locator("dt:text-is('상태') + dd").all_text_contents(), ["입사 예정"] * len(labels))
        self.assertNotIn("사용 가능", self.page.locator(".ob-feed").inner_text())
        self.assertEqual(cards.nth(3).locator("dt:text-is('기술 조치') + dd").inner_text(), "필요")
        self.assertEqual(cards.nth(4).locator("dt:text-is('기술 조치') + dd").inner_text(), "확인 필요")

    def test_local_does_not_show_directory_placement(self):
        cards = self.inbox(["unneeded", "created"], mode="local")
        self.assertEqual(cards.locator("dt:text-is('그룹·조직 단위 배치')").count(), 0)
        self.assertEqual(cards.locator("dt:text-is('인증 방식') + dd").all_text_contents(), ["LOCAL"] * 2)

    def test_hr_does_not_show_technical_fields(self):
        card = self.inbox(["created"], hr=True, extra_fields=True)
        text = card.inner_text()
        for label in ("그룹·조직 단위 배치", "기술 조치", "로그인 ID", "인증 방식"):
            self.assertNotIn(label, text)
        self.assertIn("사번", text)


if __name__ == "__main__":
    main()

"""Offline Chrome regression for the real administrator form and session scripts."""
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlsplit

from jinja2 import Template
from playwright.sync_api import expect, sync_playwright

UI = Path(__file__).resolve().parents[2] / "apps/ui"
ORIGIN = "https://web.invalid"
PAGE = "/ui/admin/settings"
ME = ORIGIN + "/api/v1/auth/me"
ACCOUNT = dict(user_id="00000000-0000-0000-0000-000000000001", role="admin",
               name="Fixture", dept_code="HR", session_remaining_ms=60000)


def settings():
    text = (UI / "templates/admin_settings.html").read_text(encoding="utf-8")
    start = text.index('<form id="pack-switch-form"')
    form = Template(text[start:text.index("</form>", start) + 7]).render(
        packs={"available_packs": ["retail"]}, active_pack="base", pack_nonce="fixture")
    return f"""<!doctype html><body data-login-required data-session-idle="60"
      data-session-account-id="{ACCOUNT['user_id']}" data-session-role="admin" data-session-dept="HR">
      {form}<script type="module" src="/login/session.js"></script>
      <script defer src="/js/pack-switch.js"></script></body>"""


def observe_until(tab, condition):
    # The network response can arrive before the initial account check releases
    # its busy flag. Repeat only the visibility event, never a form submission.
    tab.wait_for_function(
        f"""() => {{
            if ({condition}) return true;
            document.dispatchEvent(new Event('visibilitychange'));
            return false;
        }}""",
        polling=50, timeout=5000,
    )


def check(browser, case):
    context = browser.new_context(service_workers="block")
    posts, waiting = [], []
    status = {"retry": 503, "idle": 200, "expired": 401}[case]

    def open_settings(tab):
        # The initial reconciliation belongs to each tab, not to the lock scenario.
        tab.route(ME, lambda route: route.fulfill(status=200, json=ACCOUNT), times=1)
        with tab.expect_response(ME) as initial:
            tab.goto(ORIGIN + PAGE)
        response = initial.value
        assert response.status == 200 and response.request.method == "GET"
        assert response.request.headers.get("x-upmutok-session") == "observe"
        assert response.json() == ACCOUNT

    def respond(route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(ORIGIN + "/"):
            return route.abort()
        if path == PAGE:
            return route.fulfill(content_type="text/html; charset=utf-8", body=settings())
        if path in ("/login/session.js", "/login/local-auth.js", "/js/pack-switch.js"):
            return route.fulfill(content_type="application/javascript; charset=utf-8", path=UI / "static" / path[1:])
        if req.url == ME:
            # Do not hold the normal renewal triggered by typing after unlock.
            if case == "idle" and req.headers.get("x-upmutok-session") == "observe":
                waiting.append(route)  # Inspect the lock before the idle check completes.
                return
            return route.fulfill(status=status, json=ACCOUNT if status == 200 else {})
        if path == PAGE + "/pack" and req.method == "POST":
            data = parse_qs(req.post_data)
            posts.append(data.get("password") == [replacement] and data.get("reason") == ["draft"])
            return route.fulfill(json={"active_pack": "retail", "status": "synced",
                                       "sync_details": {"app": "synced", "pipe": "synced"}})
        if path == "/login":
            return route.fulfill(content_type="text/html; charset=utf-8", body="<main>Login</main>")
        return route.abort()

    context.route("**/*", respond)
    replacement = token_urlsafe(16)
    try:
        page = context.new_page()
        if case == "retry":
            # Let the network response finish while the session check still holds its lock.
            # The first visibility event is consumed while busy. Only a later event can retry.
            page.add_init_script("""
                const original = Response.prototype.json;
                Response.prototype.json = async function (...args) {
                    const value = await original.apply(this, args);
                    if (this.url === "https://web.invalid/api/v1/auth/me" && !window.initialPending) {
                        window.initialPending = true;
                        await new Promise(resolve => document.addEventListener(
                            "visibilitychange", resolve, {once: true}));
                        window.initialReleased = true;
                    }
                    return value;
                };
            """)
        page.clock.install()
        open_settings(page)
        if case == "retry":
            page.wait_for_function("window.initialPending === true", polling=50, timeout=5000)
        password = page.locator('input[name="password"]')
        reason = page.locator('input[name="reason"]')
        pack = page.locator("select")
        pack.select_option("retail")
        reason.fill("draft")
        password.fill(token_urlsafe(16))
        if case == "expired":
            peer = context.new_page()
            open_settings(peer)
            observe_until(peer, "location.pathname === '/login'")
            for tab in (peer, page):
                expect(tab).to_have_url(ORIGIN + "/login")
                expect(tab.locator("main")).to_have_text("Login")
                expect(tab.locator("#pack-switch-form")).to_have_count(0)
            assert not posts
            return True

        if case == "idle":
            with page.expect_request(ME) as idle:
                page.clock.fast_forward(61000)
            assert idle.value.headers.get("x-upmutok-session") == "observe"
        else:
            observe_until(page, "document.querySelector('dialog[open]')")
        expect(page.locator("dialog[open]")).to_be_visible()
        if case == "retry":
            assert page.evaluate("window.initialReleased === true")
        cleared = not password.input_value()
        if cleared and case == "idle":
            # Simulate a password manager filling the hidden form before the response.
            password.evaluate("el => { el.value = crypto.randomUUID(); }")
        if case == "idle":
            assert len(waiting) == 1
            waiting.pop().fulfill(json=ACCOUNT)
        else:
            status = 200
            page.locator("dialog button").click()
        expect(page.locator("dialog")).to_have_count(0)
        assert not posts
        expect(reason).to_have_value("draft")
        expect(pack).to_have_value("retail")
        empty_after_resume = not password.input_value()
        if not cleared or not empty_after_resume:
            return False
        submit = page.locator("#pack-switch-form button")
        submit.click()
        assert password.evaluate("el => el.validity.valueMissing") and not posts
        password.fill(replacement)
        submit.click()
        expect(page.locator("#pack-result")).to_contain_text("변경되었습니다")
        assert posts == [True] and not password.input_value()
        return True
    finally:
        context.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome", headless=True)
        failed = []
        for scenario in ("retry", "idle", "expired"):
            passed = check(chrome, scenario)
            print(scenario, "PASS" if passed else "FAIL: password retained", flush=True)
            if not passed:
                failed.append(scenario)
        chrome.close()
        if failed:
            raise SystemExit(1)

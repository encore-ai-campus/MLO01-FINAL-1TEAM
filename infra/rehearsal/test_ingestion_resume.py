"""Run against the loopback demo_132 fixture with Python Playwright installed."""

import argparse
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from demo_132 import TEST_PASSWORD


def check_resume(page, context, origin):
    upload = origin + "/admin/v1/ingestion/uploads"
    upload_job = re.compile(re.escape(upload) + r"/[0-9a-f-]+$")
    requests = []
    page.on("request", lambda request: requests.append((request.method, request.url)))

    def sign_in(username):
        page.goto(origin + "/login")
        page.locator("input[name=identifier]").fill(username)
        page.locator("input[name=password]").fill(TEST_PASSWORD)
        page.locator("#credentials button[type=submit]").click()
        page.wait_for_url("**/ui/console")

    sign_in("preview.lead")

    def expire_on_event_stream(route):
        context.clear_cookies()
        route.abort()

    events = re.compile(upload_job.pattern[:-1] + "/events$")
    page.route(events, expire_on_event_stream)
    page.locator("#ingestion-upload select[name=mode]").select_option("new_version")
    page.locator('input[name=doc_id]').fill("SYNTHETIC-PRIVATE-RESUME")
    page.locator('input[name=file]').set_input_files({
        "name": "fixture.md", "mimeType": "text/markdown", "buffer": b"# Isolated fixture",
    })
    with page.expect_response(lambda r: upload_job.fullmatch(r.url) and r.status == 401):
        with page.expect_response(lambda r: r.url == upload and r.status == 202) as accepted:
            page.get_by_role("button", name="문서 올리기").click()
    job_id = accepted.value.json()["job_id"]
    job_url = f"{upload}/{job_id}"
    page.unroute(events, expire_on_event_stream)
    login_link = page.locator("#ingestion-login")
    expect(login_link).to_be_visible()
    expect(page.locator("#ingestion-badge")).to_be_hidden()
    expect(page.locator("#ingestion-detail")).not_to_contain_text("SYNTHETIC-PRIVATE-RESUME")
    owner_key = page.evaluate("Object.keys(sessionStorage).find(key => key.startsWith('upmutok.ingestion:'))")
    assert page.evaluate("key => sessionStorage.getItem(key)", owner_key) == job_id

    login_link.click()
    before_other_account = len(requests)
    sign_in("preview.admin")
    expect(page.get_by_role("button", name="문서 올리기")).to_be_enabled()
    assert ("GET", job_url) not in requests[before_other_account:]
    expect(page.locator("#ingestion-detail")).to_be_empty()
    page.locator("#ui-logout button").click()
    page.wait_for_url("**/login")

    with page.expect_response(lambda r: r.url == job_url and r.status == 200):
        sign_in("preview.lead")
    expect(page.locator("#ingestion-badge")).to_have_text("게시 완료", timeout=10000)
    assert page.evaluate("key => sessionStorage.getItem(key)", owner_key) is None
    assert requests.count(("POST", upload)) == 1
    print("PASS 202, SSE failure, actual 401, different-account isolation, same-owner resume and completion")

    denied = "00000000-0000-0000-0000-000000000001"
    page.evaluate("([key, id]) => sessionStorage.setItem(key, id)", [owner_key, denied])
    with page.expect_response(lambda r: r.url == f"{upload}/{denied}" and r.status == 404):
        page.reload()
    expect(page.locator("#ingestion-detail")).to_have_text("이 작업을 조회할 수 없습니다.")
    expect(page.locator("#ingestion-badge")).to_be_hidden()
    assert page.evaluate("key => sessionStorage.getItem(key)", owner_key) is None
    print("PASS unavailable job stays hidden and saved ID is cleared")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("--browser")
    args = parser.parse_args()
    origin = args.origin.rstrip("/")
    if urlsplit(origin).hostname not in {"127.0.0.1", "localhost"}:
        parser.error("Use a loopback-only fixture")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.browser)
        context = browser.new_context()
        check_resume(context.new_page(), context, origin)
        browser.close()

"""Optional Playwright smoke test, run with PYTHONPATH=apps and Chrome installed."""
import base64
from pathlib import Path
import sys

from playwright.sync_api import expect, sync_playwright

from test_capture_impact import CAPTURE, Fixture, IMPACT, ORIGIN


def check(browser, width, height, output):
    api = Fixture()
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=width < 720, has_touch=width < 720)
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def screenshot(name):
        page.evaluate("window.scrollTo(0, 0)")
        page.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
        page.screenshot(path=output / f"{name}-{width}.png", full_page=True, animations="disabled")

    with api.client() as client:
        def serve(route):
            req = route.request
            assert req.url.startswith(ORIGIN + "/"), req.url
            response = client.request(req.method, req.url, headers=req.all_headers(), content=req.post_data_buffer)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.add_init_script("""window.liveBlobs = new Set();
          const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
          URL.createObjectURL = file => { const url = create(file); liveBlobs.add(url); return url; };
          URL.revokeObjectURL = url => { liveBlobs.delete(url); revoke(url); };
        """)
        page.goto(ORIGIN + "/ui")
        page.locator("#desk-search-panel [data-mode=ask]").click()
        picker = page.locator("#capture-file")
        preview = page.locator("#capture-preview")
        question = page.locator("#desk-question")
        question.fill("결재 오류를 어떻게 해결하나요?")
        synthetic = page.evaluate("""() => {
          const c = document.createElement('canvas'); c.width = 520; c.height = 164;
          const ctx = c.getContext('2d');
          ctx.fillStyle = '#eff6ff'; ctx.fillRect(0,0,520,164);
          ctx.fillStyle = '#1d4ed8'; ctx.font = 'bold 24px sans-serif'; ctx.fillText('전자결재  |  모의 화면', 26, 54);
          ctx.fillStyle = '#111827'; ctx.fillText('증빙 서류가 누락되었습니다.', 26, 112);
          return c.toDataURL().split(',')[1];
        }""")
        image = {"name": "synthetic.png", "mimeType": "image/png", "buffer": base64.b64decode(synthetic)}

        def select():
            picker.set_input_files(image)
            page.wait_for_function("document.querySelector('#capture-preview').naturalWidth > 0")
            expect(preview).to_be_visible()
            assert page.evaluate("liveBlobs.size") == 1

        def cleared():
            expect(preview).to_be_hidden()
            assert preview.get_attribute("src") is None
            assert page.locator("#capture-dialog img").get_attribute("src") is None
            assert picker.input_value() == ""
            assert page.evaluate("liveBlobs.size") == 0

        select()
        screenshot("preview")
        page.locator("#capture-zoom").click()
        expect(page.locator("#capture-dialog img")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#capture-dialog")).to_be_hidden()
        old = preview.get_attribute("src")
        select()
        assert preview.get_attribute("src") != old
        page.locator("#capture-cancel").click()
        cleared()
        select()
        picker.set_input_files({**image, "buffer": b"broken"})
        expect(page.locator("#capture-status")).to_contain_text("열 수 없습니다")
        cleared()
        select()
        page.locator("#desk-ask-panel [data-mode=search]").click()
        cleared()
        page.locator("#desk-search-panel [data-mode=ask]").click()
        assert not any(r.method == "POST" for r in api.calls)
        for kind, text in [("answered", "경비 정산 규정"), ("recognition_failed", "인식하지 못했습니다"),
                           ("insufficient_evidence", "근거를 찾지 못했습니다"), ("denied", "권한이 없습니다")]:
            if kind == "denied":
                api.deny = "/api/v1/qa/capture"
            else:
                api.answer["result"] = kind
            select()
            question.fill("결재 오류를 어떻게 해결하나요?")
            with page.expect_response(ORIGIN + CAPTURE):
                page.locator('#desk-qa-form [type=submit]').click()
            expect(page.locator("#ui-result")).to_contain_text(text)
            cleared()
            if kind == "answered":
                screenshot("answer")
                expect(page.locator("#ui-result a").first).to_have_attribute(
                    "href", ORIGIN + "/ui/documents/FIN-01?doc_version=v3&chunk_id=c1")
        assert [r.url.path for r in api.calls if r.method == "POST"] == ["/api/v1/qa/capture"] * 4
        held = []
        page.route(ORIGIN + CAPTURE, lambda route: held.append(route), times=1)
        select()
        question.fill("전송 중 취소 시험")
        with page.expect_request(ORIGIN + CAPTURE):
            page.locator('#desk-qa-form [type=submit]').click()
        page.get_by_role("button", name="요청 취소").click()
        cleared()
        expect(page.locator("#ui-result .gw-msg-loading")).to_have_count(0)
        held[0].abort()
        page.locator("#desk-new-chat-btn").click()
        select()
        page.locator("#capture-cancel").click()
        cleared()
        question.fill("일반 질문")
        page.locator('#desk-qa-form [type=submit]').click()
        expect(page.locator("#ui-result")).to_contain_text("일반 질문 응답")
        assert api.calls[-1].url.path == "/api/v1/qa/answers"
        assert "application/json" in api.calls[-1].headers["content-type"]
        api.deny = ""
        page.locator('#app-sidebar a[href$="/ui/admin/documents"]').first.click()
        page.get_by_role("link", name="법령 영향", exact=True).click()
        detail = page.locator("#impact-detail")
        expect(detail).to_contain_text("2027-01-01")
        screenshot("impact")
        assert detail.bounding_box()["width"] >= min(width - 100, 400)
        api.task["status"] = api.detail["status"] = "approved"
        page.locator(".impact-review .guest-result-row").click()
        expect(detail).to_contain_text("승인")
        api.current["doc_version"] = "v4"
        assert page.goto(ORIGIN + IMPACT).status == 409
        expect(detail).to_contain_text("판본이 변경")
        expect(detail).not_to_contain_text("가상 증빙관리법")
        api.empty = True
        page.goto(ORIGIN + IMPACT)
        expect(detail).to_contain_text("검수 건이 없습니다")
        api.can_review = False
        assert page.goto(ORIGIN + IMPACT).status == 403
        expect(page.locator("body")).to_contain_text("권한이 없습니다")
        assert not errors, errors
        print(width, height, "capture and law impact OK", flush=True)
    page.close()


if __name__ == "__main__":
    destination = Path(sys.argv[1])
    destination.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome")
        try:
            for viewport in [(1440, 900), (390, 844)]:
                check(chrome, *viewport, destination)
        finally:
            chrome.close()

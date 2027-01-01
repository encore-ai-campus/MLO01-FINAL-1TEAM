"""Verify the actual browser form encoding and prevent multiple submissions."""
from pathlib import Path
from urllib.parse import parse_qs

from playwright.sync_api import expect, sync_playwright


def run():
    script = Path(__file__).resolve().parents[2] / "apps/ui/static/js/pack-switch.js"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        sent = []

        def respond(route):
            if route.request.method == "GET":
                route.fulfill(content_type="text/html", body="""
                  <form id="pack-switch-form" method="post" action="/ui/admin/settings/pack">
                    <fieldset><input name="password" value="abc&amp;+">
                    <input name="active_pack" value="retail"><input name="nonce" value="test"></fieldset>
                  </form><span id="pack-result"></span>""")
            else:
                sent.append(route.request)
                route.fulfill(json={"status": "synced", "active_pack": "retail",
                                    "sync_details": {"app": "synced", "pipe": "synced"}})

        page.route("**/*", respond)
        page.goto("https://web.invalid/ui/admin/settings")
        page.add_script_tag(path=str(script))
        page.evaluate("() => {document.forms[0].requestSubmit(); document.forms[0].requestSubmit()}")
        expect(page.locator("#pack-result")).to_contain_text("변경되었습니다")
        assert len(sent) == 1 and sent[0].method == "POST"
        assert sent[0].headers["content-type"].split(";")[0] == "application/x-www-form-urlencoded"
        assert parse_qs(sent[0].post_data) == {"password": ["abc&+"], "active_pack": ["retail"], "nonce": ["test"]}
        assert page.locator("input[name=password]").input_value() == ""
        browser.close()
        print("PASS Chrome POST form encoding, escaping, input clearing, double submit")


if __name__ == "__main__":
    run()

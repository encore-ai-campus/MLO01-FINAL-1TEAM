"""Run the shipped script in Chrome with synthetic API responses and real timers."""
from pathlib import Path
from playwright.sync_api import sync_playwright, expect


def run():
    script = Path(__file__).resolve().parents[2] / "apps/ui/static/js/pack-switch.js"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        pages = []
        for case, reads, success in [("immediate", 0, True), ("second", 2, True), ("stale", 3, False),
                                     ("unreachable", 3, False), ("other", 1, False), ("denied", 1, False)]:
            page = browser.new_page()
            page.set_content("""<section id="pack-snapshot"><strong>반영 완료</strong></section>
              <form id="pack-switch-form" action="/ui/admin/settings/pack">
              <fieldset><input name="password" value="fixture"><input name="active_pack" value="retail">
              <button>변경</button></fieldset></form><span id="pack-result"></span>""")
            page.evaluate("""scenario => {
              window.calls = [];
              window.fetch = async (_, opts) => {
                calls.push([opts.method, performance.now()]);
                const n = calls.length - 1;
                if (n && (opts.body || opts.method !== 'GET')) throw Error('unexpected mutation');
                if (n && scenario === 'unreachable') throw Error('offline');
                if (n && scenario === 'denied') return new Response('', {status:403});
                const synced = scenario === 'immediate' || (scenario === 'second' && n === 2) ||
                               (scenario === 'other' && n);
                return Response.json({
                  active_pack: scenario === 'other' && n ? 'elsewhere' : 'retail',
                  status: synced ? 'synced' : 'partial_sync',
                  sync_details: {app:'synced', pipe:synced ? 'synced' : 'stale'}
                });
              };
            }""", case)
            page.add_script_tag(path=str(script))
            page.evaluate("() => { const form = document.forms[0]; form.requestSubmit(); form.requestSubmit(); }")
            pages.append((case, reads, success, page))
        for case, reads, success, page in pages:
            expect(page.locator("#pack-snapshot")).not_to_contain_text("반영 완료")
            expect(page.locator("#pack-result")).to_contain_text("변경되었습니다" if success else "점검", timeout=14000)
            calls = page.evaluate("calls")
            assert [c[0] for c in calls] == ["POST"] + ["GET"] * reads
            assert all(b[1] - a[1] >= 2990 for a, b in zip(calls, calls[1:]))
            assert page.locator("input[name=password]").input_value() == ""
            print(case, "POST 1 GET", reads, "elapsed_ms", round(calls[-1][1] - calls[0][1]))
        for code, expected in [(401, "세션이 만료"), (403, "관리자 권한"), (409, "강제 전환 사유"),
                               (429, "시도 횟수 제한"), (503, "서비스를 사용할 수 없습니다"), (200, "가려서 기록")]:
            page = browser.new_page()
            page.set_content("""<section id="pack-snapshot"><strong>반영 완료</strong></section>
              <form id="pack-switch-form"><fieldset><input name="password" value="fixture">
              <input name="active_pack" value="retail"></fieldset></form><span id="pack-result"></span>""")
            page.evaluate("""code => {
              window.calls = [];
              window.fetch = async (_, opts) => {
                calls.push(opts.method);
                return Response.json({
                  message:"강제 전환 사유가 필요합니다.", active_pack:"retail", status:"synced",
                  sync_details:{app:"synced",pipe:"synced"}, warnings:["WARN:PII_IN_REASON"]
                }, {status:code});
              };
            }""", code)
            page.add_script_tag(path=str(script))
            page.evaluate("() => { document.forms[0].requestSubmit(); document.forms[0].requestSubmit(); }")
            expect(page.locator("#pack-snapshot")).not_to_contain_text("반영 완료")
            expect(page.locator("#pack-result")).to_contain_text(expected)
            assert page.evaluate("calls") == ["POST"]
            print("PASS status", code, "POST 1")
        browser.close()


if __name__ == "__main__":
    run()

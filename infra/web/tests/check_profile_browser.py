"""PC keyboard regression. Run with PYTHONPATH=apps and Playwright + Chrome/Edge installed."""
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_workspace_controls import WorkspaceControls


def check_profile(page):
    page.goto("https://testserver/ui/documents/new")
    widget = page.locator("#gw-widget")
    trigger = page.locator("#user-card-btn")
    dialog = page.locator("#profile-modal")
    buttons = dialog.get_by_role("button")
    expect(widget).to_be_hidden()
    trigger.press("Enter")
    page.locator("#open-profile-modal").press("Enter")
    expect(buttons.first).to_be_focused()
    for key in ("Control+.", "Meta+."):
        page.keyboard.press(key)
        expect(widget).to_be_hidden()
        expect(buttons.first).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(buttons.last).to_be_focused()
    page.keyboard.press("Tab")
    expect(buttons.first).to_be_focused()
    page.keyboard.press("Tab")
    expect(buttons.last).to_be_focused()
    trigger.focus()
    expect(buttons.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()
    page.keyboard.press("Control+.")
    expect(widget).to_be_visible()
    page.keyboard.press("Meta+.")
    expect(widget).to_be_hidden()


def main():
    fixture = WorkspaceControls()
    fixture.setUp()

    def serve(route):
        url = route.request.url
        if urlsplit(url).netloc != "testserver" or route.request.method != "GET":
            route.abort()
            return
        response = fixture.client.get(url, follow_redirects=False)
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

    try:
        with sync_playwright() as pw:
            for engine in ("chrome", "msedge"):
                browser = pw.chromium.launch(channel=engine)
                page = browser.new_page(viewport={"width": 1440, "height": 900},
                                        service_workers="block")
                page.route("**/*", serve)
                check_profile(page)
                browser.close()
                print(engine, "profile keyboard OK")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()

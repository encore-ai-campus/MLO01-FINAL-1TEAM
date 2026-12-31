"""Chrome regression with the repository UI and APP routes and synthetic sessions."""
from pathlib import Path
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID

from fastapi import FastAPI, Request
import httpx
from playwright.sync_api import expect, sync_playwright
import uvicorn

from rag_api.auth import routes
from rag_api.auth.login import throttled
from rag_shared.errors import ApiError, install_error_handlers
from ui.main import create_app


AUTH = '/api/v1/auth/'
PASSWORD = secrets.token_urlsafe(18)
ROLES = {'new_hire': '시험 신입사원', 'employee': '시험 일반 직원', 'dept_manager': '시험 부서장', 'admin': '시험 전사 관리자'}


class SyntheticSessions:
    def __init__(self):
        self.users = {}

    async def verify(self, identifier, password, address, *, application=False, trace_id=None):
        if identifier == 'limited':
            raise throttled(19)
        if application and identifier == 'pending' and password == PASSWORD:
            return {'status': 'pending', 'can_edit': False}
        if identifier in ('pending','inactive') and password == PASSWORD:
            raise ApiError(403, 'ACCOUNT_UNAVAILABLE', 'hidden diagnostic')
        if identifier not in ROLES or password != PASSWORD or application:
            raise ApiError(401, 'INVALID_CREDENTIALS', '아이디 또는 비밀번호를 확인해 주세요.')
        token = secrets.token_urlsafe(32)
        self.users[token] = {'user_id': UUID(int=list(ROLES).index(identifier)+1), 'dept_code': 'HR',
            'extra_depts': [], 'role': identifier, 'name': ROLES[identifier]}
        return token

    async def session(self, token, *, observe=False):
        account = self.users.get(token)
        if observe and account:
            return {**account, 'session_remaining_ms': 90000}
        return account

    async def logout(self, token):
        self.users.pop(token, None)


def run(*, required=True):
    os.environ['WEB_LOGIN_REQUIRED'] = str(required).lower()
    evidence = Path(tempfile.mkdtemp(prefix='web-login-')) if not os.getenv('WEB_SCREEN_DIR') else Path(os.environ['WEB_SCREEN_DIR'])
    evidence.mkdir(exist_ok=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1',0))
    origin = f'https://localhost:{sock.getsockname()[1]}'
    os.environ['WEB_LOCAL_LOGIN_ENABLED'] = 'true'
    os.environ['WEB_APPLICATION_STATUS_ENABLED'] = 'false'
    sessions = SyntheticSessions()
    api = FastAPI()
    api.state.login_service = sessions
    api.state.login_origin = origin
    install_error_handlers(api, lambda _: 'chrome-fixture')
    api.include_router(routes.router)

    business_calls = []

    @api.middleware("http")
    async def track(req, call_next):
        if not req.url.path.startswith(AUTH):
            business_calls.append(req.url.path)
        return await call_next(req)

    @api.get('/api/v1/ui/context')
    async def context(req: Request):
        user = await routes.current_account(req)
        return {'departments': {'HR': '인사팀'}, 'authenticated': bool(user), 'session_idle_s': 90,
                'account_user_id': user and str(user['user_id']), 'account_role': user and user['role'],
                'account_dept': user and user['dept_code']}

    @api.post('/api/v1/search/documents')
    async def public_search():
        return {'documents': [], 'total': 0, 'term_cards': [], 'notices': [],
                'reference_templates': [], 'reference_cases': [], 'status': {'is_fallback': False}}

    web = create_app(api_origin='https://app.fixture', public_origin=origin, transport=httpx.ASGITransport(app=api))
    web.mount('/', api)
    tls = tempfile.TemporaryDirectory()
    key = str(Path(tls.name) / 'loopback.key')
    cert = str(Path(tls.name) / 'loopback.crt')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048',
                    '-nodes', '-days', '1', '-keyout', key, '-out', cert, '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost'], check=True, stderr=subprocess.DEVNULL)
    server = uvicorn.Server(uvicorn.Config(web, log_level='error', access_log=False, proxy_headers=False,
                                           ssl_keyfile=key, ssl_certfile=cert))
    def serve():
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(server.serve(sockets=[sock]))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    for _ in range(75):
        if server.started:
            break
        time.sleep(.1)
    assert server.started, "The loopback fixture did not start"

    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(channel='chrome', headless=True,
                args=['--disable-background-networking', '--disable-sync', '--disable-extensions'])
            results = {'chrome': br.version, 'roles': [], 'screens': []}
            for width in (1440, 390):
                mobile = width < 500
                browser = br.new_context(viewport={'width': width, 'height': 845}, is_mobile=mobile,
                                         has_touch=mobile, locale='ko-KR', service_workers='block',
                                         ignore_https_errors=True)
                browser.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin+'/') else r.abort())
                page = browser.new_page()
                page.clock.install()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                business_calls.clear()
                if required:
                    assert page.goto(origin+'/').status == 200
                    assert page.url == origin+'/'
                    expect(page.locator('#credentials')).to_be_visible()
                    assert not page.locator('.gw-shell, #ui-logout, #signup-form').count()
                    assert not business_calls
                    assert page.request.get(origin+'/ui/groupware', max_redirects=0).status == 303
                    assert page.request.post(origin+'/ui/guest/search',
                        form={'query': '공개 규정'}, headers={'Origin': origin, 'HX-Request': 'true'}).status == 401
                    page.goto(origin+'/login?tab=signup')
                    expect(page.locator('#credentials')).to_be_visible()
                    page.goto(origin+'/login')
                    assert page.request.get(origin+'/ui/static/login/entry.css').status == 200
                else:
                    assert page.goto(origin+'/ui/groupware').status == 200
                    expect(page.get_by_role('link', name='임직원 로그인')).to_be_visible()
                    assert page.request.get(origin+AUTH+'me').status == 401
                    assert page.request.post(origin+'/ui/guest/search',
                        form={'query': '공개 규정'}, headers={'Origin': origin, 'HX-Request': 'true'}).status == 200
                    page.get_by_role('link', name='임직원 로그인').click()
                expect(page.get_by_role('heading', name='사내 계정 로그인')).to_be_visible()
                assert page.request.get(origin+'/ui/static/login/ui.css').status == 200
                assert page.request.get(origin+'/ui/static/login/login.js').status == 200
                page.wait_for_url('**/login', wait_until='load')
                page.evaluate("() => document.fonts.ready")
                page.wait_for_function("() => document.documentElement.scrollWidth <= innerWidth + 1")
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                shot = f'{width}-login.png'
                page.screenshot(path=evidence/shot, animations='disabled')
                results['screens'].append(shot)

                def submit(role, password):
                    page.locator('#identifier').fill(role)
                    page.locator('#password').fill(password)
                    page.locator('#credentials button[type=submit]').click()

                assert page.locator('#application-status-mode, input[type=checkbox]').count() == 0
                assert page.request.get(origin+'/ui/manager', max_redirects=0).status == 303
                page.locator('#toggle-pw').click()
                expect(page.locator('#password')).to_have_attribute('type','text')
                page.locator('#toggle-pw').click()
                expect(page.locator('#password')).to_have_attribute('type','password')
                submit('   ',PASSWORD)
                expect(page.locator('#notice')).to_contain_text('비밀번호')
                expect(page.locator('#password')).to_have_value('')
                submit('unknown',PASSWORD)
                expect(page.locator('#notice')).to_contain_text('비밀번호')
                expect(page.locator('#password')).to_have_value('')
                submit('employee','incorrect')
                expect(page.locator('#notice')).to_contain_text('비밀번호')
                assert page.request.get(origin+AUTH+'me').status == 401
                expect(page.locator('#password')).to_have_value('')
                page.screenshot(path=evidence/f'{width}-failure.png',animations='disabled')
                for account in ('inactive','pending'):
                    submit(account, PASSWORD)
                    expect(page.locator('#notice')).to_contain_text('이용할 수 없습니다')
                    expect(page.locator('#password')).to_have_value('')
                    expect(page.locator('#notice')).not_to_contain_text('diagnostic')
                endpoint = origin+AUTH+'login'
                page.route(endpoint, lambda r: r.fulfill(status=500, body='hidden diagnostic'))
                submit('employee', PASSWORD)
                expect(page.locator('#notice')).to_contain_text('인증 서비스')
                page.unroute(endpoint)
                page.route(endpoint, lambda r: r.abort())
                submit('employee', PASSWORD)
                expect(page.locator('#notice')).to_contain_text('인증 서비스')
                page.unroute(endpoint)
                page.route(endpoint, lambda r: r.fulfill(json={'authenticated': True}))
                submit('employee', PASSWORD)
                expect(page.locator('#notice')).to_contain_text('세션')
                assert page.url == origin+'/login'
                page.unroute(endpoint)
                if not required:
                    web.state.application_status_enabled = True
                    page.reload()
                    page.locator('#application-status-mode').click()
                    submit('pending', PASSWORD)
                    expect(page.locator('#notice')).to_have_text('승인 대기')
                    assert page.request.get(origin+AUTH+'me').status == 401
                    web.state.application_status_enabled = False
                    page.reload()
                submit('limited', PASSWORD)
                expect(page.locator('#notice')).to_contain_text('19초')
                assert page.request.post(origin+AUTH+'login', data={'identifier': 'employee', 'password': PASSWORD},
                                         headers={'Origin': 'https://different.invalid'}).status == 403

                if required:
                    assert not business_calls

                def signed_out(tab):
                    if required:
                        expect(tab.locator('#credentials')).to_be_visible()
                        assert tab.url == origin+'/login'
                        assert not tab.locator('.gw-shell, #ui-logout').count()
                    else:
                        expect(tab.get_by_role('link', name='임직원 로그인')).to_be_visible()

                # A second tab must never retain the previous user's privileged view.
                second = browser.new_page()
                second.on('pageerror', lambda error: errors.append(str(error)))
                second.goto(origin+'/ui/groupware')
                # Delay only the next module response, after admin HTML is visible.
                # The portal can switch users while the second tab is still loading.
                delayed = []
                if not required:
                    second.route('**/login/session.js*', lambda route: delayed.append(route), times=1)
                page.goto(origin+'/login?next=https://example.invalid')
                page.evaluate("document.querySelector('#credentials').dataset.successUrl='//example.invalid'")
                requests = []
                page.on('request',lambda req: requests.append(1) if req.url == endpoint else None)
                page.locator('#identifier').fill('admin')
                page.locator('#password').fill(PASSWORD)
                page.evaluate("const f=document.querySelector('#credentials'); f.requestSubmit(); f.requestSubmit();")
                page.wait_for_url(origin+'/ui/groupware')
                assert len(requests) == 1
                expect(second.get_by_text(ROLES['admin'],exact=False).first).to_be_visible()
                second.evaluate("sessionStorage.setItem('upmutok.gw.handoff.old','fixture')")
                page.goto(origin+'/login')
                if required:
                    assert page.url == origin+'/ui/groupware'
                    page.get_by_role('button',name='로그아웃').click()
                    signed_out(page)
                    signed_out(second)
                submit('employee', PASSWORD)
                page.wait_for_url(origin+'/ui/groupware')
                if not required:
                    assert len(delayed) == 1
                    delayed.pop().continue_()
                expect(second.get_by_text(ROLES['employee'],exact=False).first).to_be_visible()
                assert second.get_by_text(ROLES['admin'],exact=False).count() == 0
                assert second.get_by_role('link',name='전사 문서 검수').count() == 0
                assert not second.evaluate("sessionStorage.getItem('upmutok.gw.handoff.old')")
                assert page.request.get(origin+'/ui/manager',max_redirects=0).status == 403
                assert page.request.get(origin+'/ui/admin/documents',max_redirects=0).status == 403
                page.get_by_role('button',name='로그아웃').click()
                signed_out(second)
                signed_out(page)
                assert second.request.get(origin+'/ui/manager',max_redirects=0).status == 303
                second.close()
                for role, name in ROLES.items():
                    page.goto(origin+'/login')
                    with page.expect_response(origin+AUTH+'me') as confirmation:
                        submit(role, PASSWORD)
                    assert confirmation.value.status == 200
                    page.wait_for_url('**/ui/groupware')
                    expect(page.get_by_text(name, exact=False).first).to_be_visible()
                    me = page.request.get(origin+AUTH+'me')
                    assert me.status == 200 and me.json()['role'] == role
                    assert me.json()['account_writes_enabled'] is False
                    cookie = next(x for x in browser.cookies() if x['name'] == '__Host-upmutok_session')
                    assert cookie['secure'] and cookie['httpOnly'] and cookie['sameSite'] == 'Lax'
                    page.reload()
                    expect(page.get_by_role('button', name='로그아웃')).to_be_visible()
                    for menu_role, menu in (('dept_manager','부서 관리'), ('admin','전사 문서 검수')):
                        assert page.get_by_role('link', name=menu, exact=True).count() == int(menu_role == role)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                    shot = f'{width}-groupware-{role}.png'
                    page.screenshot(path=evidence/shot, animations='disabled')
                    results['screens'].append(shot)
                    if role == 'employee':
                        stale = browser.new_page()
                        stale.goto(origin+'/ui/groupware')
                        expect(stale.get_by_text(name, exact=False).first).to_be_visible()
                        page.bring_to_front()
                        page.evaluate("""() => {
                            const box = document.createElement('textarea');
                            box.id = 'draft-check';
                            document.body.append(box);
                            const file = document.createElement('input');
                            file.type = 'file';
                            file.id = 'file-check';
                            document.body.append(file);
                        }""")
                        draft = page.locator('#draft-check')
                        draft.fill('draft')
                        attachment = page.locator('#file-check')
                        attachment.set_input_files({'name': 'local.txt', 'mimeType': 'text/plain', 'buffer': b'local'})
                        for status in (503, 429):
                            page.route(origin+AUTH+'me', lambda route: route.fulfill(status=status), times=1)
                            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                            retry = page.get_by_role('button', name='로그인 상태 다시 확인')
                            expect(retry).to_be_visible()
                            expect(draft).not_to_be_visible()
                            retry.click()
                            expect(draft).to_have_value('draft')
                            expect(draft).to_be_visible()
                            assert attachment.evaluate("x=>x.files.length") == 1
                        page.clock.fast_forward(31000)
                        with page.expect_response(origin+AUTH+'me') as renewed:
                            draft.press('End')
                        renewal = renewed.value
                        assert renewal.status == 200 and renewal.finished() is None
                        assert 'x-upmutok-session' not in renewal.request.headers
                        # Let fetch finish consuming JSON and arm the next idle timer.
                        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => resolve()))")
                        page.wait_for_function("() => !document.querySelector('dialog[open]')")
                        expect(draft).to_be_visible()
                        # Both pages share Playwright's clock. Only the active tab
                        # may discover expiry, so the second must rely on its broadcast.
                        stale.route(origin+AUTH+'me', lambda route: route.fulfill(status=503))
                        sessions.users.clear()
                        assert page.request.get(origin+AUTH+'me').status == 401
                        if mobile:
                            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                        else:
                            # Hold the response until the expired view is masked.
                            page.evaluate("""() => {
                                const original = window.fetch;
                                window.fetch = async (...args) => {
                                    const result = await original(...args);
                                    if (result.url.endsWith('/api/v1/auth/me')) {
                                        window.fetch = original;
                                        await new Promise(resolve => { window.resumeCheck = resolve; });
                                    }
                                    return result;
                                };
                            }""")
                            with page.expect_response(origin+AUTH+'me') as observed:
                                page.clock.fast_forward(91000)
                            assert observed.value.status == 401
                            assert observed.value.request.headers.get('x-upmutok-session') == 'observe'
                            page.wait_for_function("() => !!window.resumeCheck")
                            expect(draft).not_to_be_visible()
                            expect(page.locator("dialog[open]")).to_be_visible()
                            page.evaluate("() => window.resumeCheck()")
                        signed_out(page)
                        assert not page.locator('#file-check,#draft-check').count()
                        signed_out(stale)
                        expect(stale.get_by_text(name, exact=False)).to_have_count(0)
                        stale.close()
                    else:
                        if role == 'admin':
                            endpoint = origin+AUTH+'logout'
                            page.route(endpoint, lambda route: route.fulfill(status=500, body='hidden diagnostic'))
                            page.get_by_role('button', name='로그아웃').click()
                            expect(page.locator('#ui-logout [role=alert]')).to_contain_text('인증 서비스')
                            assert page.request.get(origin+AUTH+'me').status == 200
                            page.unroute(endpoint)
                        page.get_by_role('button', name='로그아웃').click()
                        page.wait_for_url('**/login' if required else '**/ui/groupware')
                        signed_out(page)
                        assert page.request.get(origin+AUTH+'me').status == 401
                        assert not any(x['name'] == '__Host-upmutok_session' for x in browser.cookies())
                    signed_out(page)
                    if required:
                        page.go_back()
                        expect(page.locator('#credentials')).to_be_visible()
                        assert not page.locator('.gw-shell, #ui-logout').count()
                        assert page.reload().status == 200
                        expect(page.locator('#credentials')).to_be_visible()
                    results['roles'].append({'width': width, 'role': role, 'passed': True})
                assert page.request.get(origin+AUTH+'me').status == 401
                assert not errors, errors
                results['screens'].append(f'{width}-failure.png')
                browser.close()
            br.close()
            (evidence/'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
            print(json.dumps(results))
            print("Screens:", evidence)
    finally:
        server.should_exit = True
        thread.join(5)
        tls.cleanup()


if __name__ == '__main__':
    run(required='--portal' not in sys.argv)

"""Exercise the HTTPS onboarding boundary through the disposable WEB proxy."""
import asyncio
import re
import ssl
from uuid import uuid4

import asyncpg
import httpx

ORIGIN = "https://127.0.0.1:28443"
AUTH = "/api/v1/auth"
COOKIE = "__Host-upmutok_session"
DB = "postgresql://postgres:phase2-fixture@127.0.0.1:25432/rag_v21_teamdev"
FIXTURE_PASSWORD = "phase3-operator-fixture-only"


def login(client, identifier, password=FIXTURE_PASSWORD):
    return client.post(AUTH + "/login", json={"identifier": identifier, "password": password})


async def account_audit(*identifiers):
    conn = await asyncpg.connect(DB)
    try:
        rows = await conn.fetch(
            """SELECT u.login_id, a.action, a.ip_address
                 FROM auth_audit_log AS a JOIN user_account AS u ON u.user_id = a.target_user_id
                WHERE u.login_id = ANY($1::text[]) AND a.action IN ('signup', 'approve')
                ORDER BY u.login_id, a.action""", list(identifiers),
        )
        return [tuple(row) for row in rows]
    finally:
        await conn.close()


def main():
    ctx = ssl.create_default_context(cafile="/fixture/tls.crt")
    forged = {"Origin": ORIGIN, "X-Forwarded-For": "192.0.2.99", "Forwarded": "for=192.0.2.98"}
    options = {"base_url": ORIGIN, "verify": ctx, "trust_env": False, "timeout": 15, "headers": forged}
    manager_transport = httpx.HTTPTransport(verify=ctx, local_address="127.0.0.4")
    admin_transport = httpx.HTTPTransport(verify=ctx, local_address="127.0.0.5")
    with (httpx.Client(**options, transport=manager_transport) as manager,
          httpx.Client(**options, transport=admin_transport) as admin,
          httpx.Client(**options) as applicant):
        assert login(manager, "phase3manager").status_code == 200
        assert login(admin, "phase3admin").status_code == 200
        identifier = "account-" + uuid4().hex
        registration = {"identifier": identifier, "name": "Phase Three Fixture"}
        path = AUTH + "/applications"
        assert applicant.post(path, json=registration).status_code == 401
        assert admin.post(path, json=registration).status_code == 403
        assert manager.post(path, json=registration, headers={"Origin":"https://wrong.invalid"}).status_code == 403
        team = "/account-registration/team"
        admin_page = "/account-registration/admin"
        assert manager.get(team).status_code == 200
        assert manager.get(admin_page).status_code == 200
        assert admin.get(team).status_code == 403
        assert manager.post(team, data=registration, headers={"Origin":"https://wrong.invalid"}).status_code == 403
        signup = manager.post(team, data=registration)
        assert signup.status_code == 201, signup.status_code
        assert signup.headers["Cache-Control"] == "private, no-store"
        assert signup.headers["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in signup.headers["Content-Security-Policy"]
        assert "initial-password" not in signup.text
        assert manager.post(path, json=registration).status_code == 409
        assert login(applicant, identifier, FIXTURE_PASSWORD).status_code == 401
        assert all(row["requested_dept_code"] == "HR" for row in manager.get(path).json()["applications"])
        queue = admin.get(path).json()["applications"]
        record = next(item for item in queue if item["login_id"] == identifier)
        assert record["requested_dept_code"] == "HR"
        assert all("initial_password" not in item and "password_hash" not in item for item in queue)
        pending_page = admin.get(admin_page)
        assert pending_page.status_code == 200 and identifier in pending_page.text
        approval = f"{path}/{record['user_id']}/approve"
        approval_form = f"{admin_page}/{record['user_id']}/approve"
        grant = {"role": "employee", "dept_code": "HR"}
        assert manager.post(approval, json={**grant, "role": "admin"}).status_code == 400
        assert admin.post(approval, json={**grant, "role": "admin"}).status_code == 400
        assert admin.post(approval_form, data=grant).status_code == 303
        assert admin.post(approval, json=grant).status_code == 409
        assert login(applicant, identifier, FIXTURE_PASSWORD).status_code == 401
        setup_links = "/account-registration/password-setup"
        assert identifier in manager.get(setup_links).text
        issued = manager.post(f"{setup_links}/{record['user_id']}/issue", content="",
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert issued.status_code == 201
        token = re.search(r'/password-setup#([A-Za-z0-9_-]{43})', issued.text)[1]
        assert token not in manager.get(setup_links).text
        assert applicant.get("/password-setup").status_code == 200
        verified = applicant.post(path + "/password-setup/verify", json={"token": token})
        assert verified.json()["login_id"] == identifier
        password = "phase3-activation-fixture-only"
        payload = {"token": token, "password": password, "confirmation": password}
        assert applicant.post(path + "/password-setup/complete", json=payload).json() == {"status": "completed"}
        assert applicant.post(path + "/password-setup/complete", json=payload).json() == {"status": "used"}
        assert login(applicant, identifier, password).status_code == 200
        assert applicant.get(team).status_code == 403 and applicant.get(admin_page).status_code == 403
        assert applicant.post("/ui/search", data={"query": "phase2"}).status_code == 200
        assert applicant.post("/ui/qa", data={"question": "Fixture", "doc_ids": "P2-PRIVATE"}).status_code == 200
        assert applicant.get("/ui/documents/P2-PRIVATE").status_code == 200
        assert applicant.post(AUTH + "/logout").status_code == 204
        assert applicant.get(AUTH + "/me").status_code == 401

        direct_id = "direct-" + uuid4().hex
        # Direct WEB connections must ignore proxy headers from an untrusted socket peer.
        with httpx.Client(base_url="http://127.0.0.1:28010", trust_env=False,
                          transport=httpx.HTTPTransport(local_address="127.0.0.6"),
                          headers={**forged, "Cookie": f"{COOKIE}={manager.cookies[COOKIE]}"}) as direct:
            created = direct.post(team, data={**registration, "identifier": direct_id})
            assert created.status_code == 201, created.status_code

    assert asyncio.run(account_audit(identifier, direct_id)) == [
        (identifier, "approve", "127.0.0.5"), (identifier, "signup", "127.0.0.4"),
        (direct_id, "signup", "127.0.0.6"),
    ]
    print("PASS: signup, approval, role and CSRF checks, login, QA/ACL, and verified audit IPs")


if __name__ == "__main__":
    main()

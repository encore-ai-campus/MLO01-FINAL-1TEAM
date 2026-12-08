"""Exercise the HTTPS onboarding boundary through the disposable WEB proxy."""
import re
import ssl
from uuid import uuid4

import httpx

ORIGIN = "https://127.0.0.1:28443"
AUTH = "/api/v1/auth"
FIXTURE_PASSWORD = "phase3-operator-fixture-only"


def login(client, identifier, password=FIXTURE_PASSWORD):
    return client.post(AUTH + "/login", json={"identifier": identifier, "password": password})


def main():
    ctx = ssl.create_default_context(cafile="/fixture/tls.crt")
    options = {"base_url": ORIGIN, "verify": ctx, "trust_env": False, "timeout": 15,
               "headers": {"Origin": ORIGIN}}
    with httpx.Client(**options) as manager, httpx.Client(**options) as admin, httpx.Client(**options) as applicant:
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
        assert manager.get(admin_page).status_code == 403
        assert admin.get(team).status_code == 403
        assert manager.post(team, data=registration, headers={"Origin":"https://wrong.invalid"}).status_code == 403
        signup = manager.post(team, data=registration)
        assert signup.status_code == 201, signup.status_code
        assert signup.headers["Cache-Control"] == "private, no-store"
        assert signup.headers["Referrer-Policy"] == "no-referrer"
        assert "default-src 'none'" in signup.headers["Content-Security-Policy"]
        secret = re.search(r'<code id="initial-password">([A-Za-z0-9_-]+)</code>', signup.text)[1]
        assert secret not in manager.get(team).text
        assert manager.post(path, json=registration).status_code == 409
        assert login(applicant, identifier, secret).status_code == 403
        assert manager.get(path).status_code == 403
        queue = admin.get(path).json()["applications"]
        record = next(item for item in queue if item["login_id"] == identifier)
        assert record["requested_dept_code"] == "HR"
        assert all("initial_password" not in item and "password_hash" not in item for item in queue)
        pending_page = admin.get(admin_page)
        assert pending_page.status_code == 200 and identifier in pending_page.text
        assert secret not in pending_page.text
        approval = f"{path}/{record['user_id']}/approve"
        approval_form = f"{admin_page}/{record['user_id']}/approve"
        grant = {"role": "employee", "dept_code": "HR"}
        assert manager.post(approval, json=grant).status_code == 403
        assert admin.post(approval, json={**grant, "role": "admin"}).status_code == 400
        assert admin.post(approval_form, data=grant).status_code == 303
        assert admin.post(approval, json=grant).status_code == 409
        assert login(applicant, identifier, secret).status_code == 200
        assert applicant.get(team).status_code == 403 and applicant.get(admin_page).status_code == 403
        assert applicant.post("/ui/search", data={"query": "phase2"}).status_code == 200
        assert applicant.post("/ui/qa", data={"question": "Fixture", "doc_ids": "P2-PRIVATE"}).status_code == 200
        assert applicant.get("/ui/documents/P2-PRIVATE").status_code == 200
        assert applicant.post(AUTH + "/logout").status_code == 204
        assert applicant.get(AUTH + "/me").status_code == 401
    print("PASS: signup, pending, approval, duplicate/invalid-role/CSRF denial, login, QA and document ACL")


if __name__ == "__main__":
    main()

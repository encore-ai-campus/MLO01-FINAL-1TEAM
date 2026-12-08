"""Exercise the HTTPS onboarding boundary through the disposable WEB proxy."""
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
        assert manager.get("/account-registration/team").status_code == 200
        assert manager.get("/account-registration/admin").status_code == 403
        assert admin.get("/account-registration/team").status_code == 403
        identifier = "account-" + uuid4().hex
        registration = {"identifier": identifier, "name": "Phase Three Fixture"}
        path = AUTH + "/applications"
        assert applicant.post(path, json=registration).status_code == 401
        assert admin.post(path, json=registration).status_code == 403
        assert manager.post(path, json=registration, headers={"Origin":"https://wrong.invalid"}).status_code == 403
        signup = manager.post(path, json=registration)
        assert signup.status_code == 201, signup.status_code
        assert signup.headers["Cache-Control"] == "no-store"
        record = signup.json()
        secret = record["initial_password"]
        assert record["status"] == "pending" and record["requested_dept_code"] == "HR"
        assert manager.post(path, json=registration).status_code == 409
        assert login(applicant, identifier, secret).status_code == 403
        assert manager.get(path).status_code == 403
        queue = admin.get(path).json()["applications"]
        assert any(item["user_id"] == record["user_id"] for item in queue)
        pending_page = admin.get("/account-registration/admin")
        assert pending_page.status_code == 200 and identifier in pending_page.text
        assert secret not in pending_page.text
        assert all("initial_password" not in item and "password_hash" not in item for item in queue)
        approval = f"{path}/{record['user_id']}/approve"
        grant = {"role": "employee", "dept_code": "HR"}
        assert manager.post(approval, json=grant).status_code == 403
        assert admin.post(approval, json={**grant, "role": "admin"}).status_code == 400
        assert admin.post(approval, json=grant).status_code == 200
        assert admin.post(approval, json=grant).status_code == 409
        assert login(applicant, identifier, secret).status_code == 200
        assert applicant.post("/ui/qa", data={"question": "Fixture"}).status_code == 200
        assert applicant.get("/ui/documents/P2-PRIVATE").status_code == 200
    print("PASS: signup, pending, approval, duplicate/invalid-role/CSRF denial, login, QA and document ACL")


if __name__ == "__main__":
    main()

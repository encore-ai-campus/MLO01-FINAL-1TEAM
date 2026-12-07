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
        identifier = "account-" + uuid4().hex
        registration = {"identifier": identifier, "name": "Phase Three Fixture"}
        path = AUTH + "/applications"
        assert applicant.post(path, json=registration).status_code == 401
        assert admin.post(path, json=registration).status_code == 403
        assert manager.post(path, json=registration, headers={"Origin":"https://wrong.invalid"}).status_code == 403
        signup = manager.post(path, json=registration)
        assert signup.status_code == 409, signup.status_code
        assert signup.json()["error"]["code"] == "ACCOUNT_POLICY_PENDING"
        assert "initial_password" not in signup.json()
        assert manager.get(path).status_code == 403
        queue = admin.get(path).json()["applications"]
        assert all(item["login_id"] != identifier for item in queue)
        assert all("initial_password" not in item and "password_hash" not in item for item in queue)
        approval = f"{path}/{uuid4()}/approve"
        grant = {"role": "employee", "dept_code": "HR"}
        assert manager.post(approval, json=grant).status_code == 403
        assert admin.post(approval, json={**grant, "role": "admin"}).status_code == 400
        approval_result = admin.post(approval, json=grant)
        assert approval_result.status_code == 409
        assert approval_result.json()["error"]["code"] == "ACCOUNT_POLICY_PENDING"
    print("PASS: role and CSRF denial, pending queue, signup and approval policy gate")


if __name__ == "__main__":
    main()

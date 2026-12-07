"""Exercise real Compose, DB preflight and HTTP rollback on disposable runners."""
import importlib.util
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location("pull_deploy", root / "pull-deploy.py")
cd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cd)
from smoke_test import AUTH_LOGIN, AUTH_ME, SEARCH, SmokeCheckError, request, verify_search

app_dir, contract, database = sys.argv[1:]
app = Path(app_dir)
state = app / "state"
state.mkdir()
env_before = (app / ".env").read_bytes()
runtime = cd.Runtime(app)
# Hosted runners can install the Compose plugin in the runner's home.
runtime.env["HOME"] = str(Path.home())
subprocess.run(["docker", "compose", "version"], env=runtime.env, check=True)
source = cd.Deployment(runtime, state)


def smoke_with_fixture_login():
    smoke()
    headers = {"Origin": "https://app-ci.example.invalid"}
    password = (app / "login-password").read_text().strip()
    status, response_headers, body = request(AUTH_LOGIN, {"identifier": "app-ci", "password": password},
                                             headers=headers)
    cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
    if status != 200 or not cookie or body != {"authenticated": True}:
        raise SmokeCheckError(f"Fixture login failed (HTTP {status})")
    headers["Cookie"] = cookie
    status, _, _ = request(AUTH_ME, headers=headers)
    if status != 200:
        raise SmokeCheckError(f"Fixture session verification failed (HTTP {status})")
    status, _, result = request(SEARCH, {"query": "출장비"}, headers=headers)
    verify_search(status, result)
    status, _, _ = request("/api/v1/auth/logout", {}, headers=headers)
    if status != 204:
        raise SmokeCheckError(f"Fixture logout failed (HTTP {status})")


if contract == "v2.2":
    smoke = cd.smoke
    cd.smoke = smoke_with_fixture_login

print(f"Checking initial image against {contract}", flush=True)
initial = runtime.preserve()
runtime.preflight(initial)
runtime.verify(initial)

def image(ref, token):
    return {"ref": ref, "image_id": runtime.image_id(ref), "sha": token * 40,
            "digest": "sha256:" + token * 64, "run": 1}

good = image("rag-api:cd-good", "a")
bad = image("rag-api:cd-broken", "b")
incompatible = image("rag-api:cd-good", "c")

def apply(deployment, candidate):
    approved = {k: candidate[k] for k in ("sha", "digest")}
    with patch.object(runtime, "candidate", return_value=candidate):
        deployment.run("deploy", approved)

apply(source, good)
assert runtime.live()[0] == good["image_id"]
print("PASS: real image switch, DB preflight and HTTP verification", flush=True)

wait = cd.wait_healthy
# Keep the deliberately broken probe short. The restored image still needs
# the normal startup allowance to reconnect and warm its RAG dependencies.
probe_timeouts = iter((8,))
with patch.object(cd, "wait_healthy", side_effect=lambda check: wait(check, timeout=next(probe_timeouts, 90))):
    try:
        apply(source, bad)
    except RuntimeError as error:
        assert "did not stabilize" in str(error), error
        print(f"Expected broken-image failure: {error}", flush=True)
    else:
        raise AssertionError("broken HTTP image unexpectedly succeeded")
assert source.state["failed"][bad["digest"]] == bad["sha"]
assert runtime.live()[0] == good["image_id"]
runtime.verify(good)
print("PASS: real HTTP failure rolled back to the previous healthy image", flush=True)

sql = ["docker", "exec", "--user", "postgres", "rag-cd-db", "psql",
       "-X", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1", "-c"]
document_table = "documents" if contract == "v1.12" else "document"
subprocess.run(sql + [f"ALTER TABLE {document_table} RENAME COLUMN allowed_depts TO isolated_missing"], check=True)
try:
    try:
        apply(source, incompatible)
    except RuntimeError:
        assert source.state["failed"][incompatible["digest"]] == incompatible["sha"]
    else:
        raise AssertionError("incompatible schema did not block the deployment")
    assert runtime.live()[0] == good["image_id"]
finally:
    subprocess.run(sql + [f"ALTER TABLE {document_table} RENAME COLUMN isolated_missing TO allowed_depts"], check=True)
if contract == "v2.2":
    subprocess.run(sql + ["REVOKE UPDATE ON upmutok_auth.session FROM rag_auth"], check=True)
    try:
        try:
            runtime.preflight(good)
        except RuntimeError:
            pass
        else:
            raise AssertionError("v2.2 preflight accepted missing session UPDATE privilege")
    finally:
        subprocess.run(sql + ["GRANT UPDATE ON upmutok_auth.session TO rag_auth"], check=True)
    runtime.preflight(good)
    print("PASS: missing authentication privilege blocked v2.2 preflight", flush=True)
assert (app / ".env").read_bytes() == env_before
print("PASS: incompatible DB schema blocked the switch and .env stayed byte-identical", flush=True)

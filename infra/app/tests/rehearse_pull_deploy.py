"""Exercise real Compose, DB preflight and HTTP rollback on disposable runners."""
import importlib.util
import os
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
if os.environ.get("DOCKER_HOST") == "unix:///tmp/upmutok-phase2/docker.sock":
    runtime.env.update({key: os.environ[key] for key in ("PATH", "DOCKER_HOST", "DOCKER_CONFIG")
                        if key in os.environ})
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
    # The isolated fixture verified its original consumer against this DB above.
    # The two derived test images use that same consumer image.
    history = {entry["image_id"]: contract for entry in (initial, good, bad)}
    with (
        patch.object(runtime, "candidate", return_value=candidate),
        patch.object(cd, "read_rollback_contracts", return_value=history),
    ):
        deployment.run("deploy", approved)

apply(source, good)
assert runtime.live()[0] == good["image_id"]
print("PASS: real image switch, DB preflight and HTTP verification", flush=True)

wait = cd.wait_healthy
verify = runtime.verify


def verify_broken_image(target):
    if target["image_id"] != bad["image_id"]:
        return verify(target)
    with patch.object(cd, "wait_healthy", side_effect=lambda check: wait(check, timeout=8)):
        return verify(target)


with patch.object(runtime, "verify", side_effect=verify_broken_image):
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

if contract == "v1.12":
    wrong_contract = image("rag-api:ci", "d")
    try:
        apply(source, wrong_contract)
    except (RuntimeError, subprocess.CalledProcessError):
        assert source.state["failed"][wrong_contract["digest"]] == wrong_contract["sha"]
    else:
        raise AssertionError("candidate image was not blocked on v1.12")
    assert runtime.live()[0] == good["image_id"]
    print("PASS: candidate image blocked before switching the v1.12 consumer", flush=True)
table = {"v1.12": "documents", "v2.2": "document"}[contract]
sql = ["docker", "exec", "--user", "postgres", "rag-cd-db", "psql",
       "-X", "-U", "postgres", "-d", database, "-v", "ON_ERROR_STOP=1", "-c"]
subprocess.run(sql + [f"ALTER TABLE {table} RENAME COLUMN allowed_depts TO isolated_missing"], check=True)
try:
    try:
        apply(source, incompatible)
    except RuntimeError:
        assert source.state["failed"][incompatible["digest"]] == incompatible["sha"]
    else:
        raise AssertionError("incompatible schema did not block the deployment")
    assert runtime.live()[0] == good["image_id"]
finally:
    subprocess.run(sql + [f"ALTER TABLE {table} RENAME COLUMN isolated_missing TO allowed_depts"], check=True)
if contract == "v2.2":
    subprocess.run(sql + ["REVOKE UPDATE (expires_at) ON upmutok_auth.session FROM rag_auth"], check=True)
    try:
        try:
            runtime.preflight(good)
        except RuntimeError:
            pass
        else:
            raise AssertionError("v2.2 preflight accepted missing session UPDATE privilege")
    finally:
        subprocess.run(sql + ["GRANT UPDATE (expires_at) ON upmutok_auth.session TO rag_auth"], check=True)
    runtime.preflight(good)
    print("PASS: missing authentication privilege blocked v2.2 preflight", flush=True)

    def require_v23():
        probe = (root / "verify_database.py").read_text(encoding="utf-8")
        runtime.compose(good, ["run", "--rm", "-T", "--no-deps", "--pull", "never",
                               "-e", "RAG_DB_CONTRACT=v2.3", "--entrypoint", "python", "rag-api", "-"],
                        stdin=probe)

    try:
        require_v23()
    except RuntimeError:
        pass
    else:
        raise AssertionError("an explicit v2.3 configuration accepted the v2.2 database")
    for definition in ("text NOT NULL DEFAULT ''", "text[] DEFAULT '{}'",
                       "text[] NOT NULL", "text[] NOT NULL DEFAULT ARRAY['unexpected']"):
        subprocess.run(sql + [f"ALTER TABLE public.document_intake ADD COLUMN warnings {definition}"], check=True)
        try:
            try:
                runtime.preflight(good)
            except RuntimeError:
                pass
            else:
                raise AssertionError(f"preflight accepted malformed warnings column: {definition}")
        finally:
            subprocess.run(sql + ["ALTER TABLE public.document_intake DROP COLUMN warnings"], check=True)
    subprocess.run(sql + ["ALTER TABLE public.document_intake ADD COLUMN warnings text[] NOT NULL DEFAULT '{}'"], check=True)
    try:
        runtime.preflight(good)
        require_v23()
    finally:
        subprocess.run(sql + ["ALTER TABLE public.document_intake DROP COLUMN warnings"], check=True)
    print("PASS: v2.2 APP accepts the additive v2.3 contract and blocks malformed warnings columns", flush=True)
assert (app / ".env").read_bytes() == env_before
print("PASS: incompatible DB schema blocked the switch and .env stayed byte-identical", flush=True)

# Exercise the empty-host transaction on the disposable runner only.
runtime.compose(good, ["rm", "--stop", "--force", "rag-api"])
second = cd.Runtime(app, "app02")
second.env = runtime.env.copy()
second_state = app / "state-app02"
second_state.mkdir()
# Share only the disposable DB network and preserve the original fixture.
config = app / "compose.yml"
original = config.read_bytes()
try:
    with config.open("a") as stream:
        stream.write("\nnetworks:\n  default:\n    external: true\n    name: app_default\n")
    # Keep the default file byte-identical for this transaction. A legacy Compose
    # file must be rejected before a probe or container change is attempted.
    folder = app / "db-profiles"
    folder.mkdir(mode=0o700)
    profile = folder / (good["image_id"].split(":")[1] + ".env")
    profile.write_bytes(env_before + b"\nPROFILE_TRIAL=selected\n")
    profile.chmod(0o600)
    if contract == "v2.2":
        lines = profile.read_text().splitlines()
        profile.write_text("".join(
            "AUTH_HMAC_KEY='" + s.partition("=")[2] + "$literal$$end'\n"
            if s.startswith("AUTH_HMAC_KEY=") else s + "\n" for s in lines))
    reviewed = config.read_text()
    config.write_text(reviewed.replace("${RAG_SERVICE_ENV_FILE:-.env}", ".env"))
    try:
        second.preflight(dict(good))
    except RuntimeError as error:
        assert "Compose must use" in str(error)
    else:
        raise AssertionError("old Compose ignored the pinned service profile")
    config.write_text(reviewed)
    with patch.object(second, "candidate", return_value=good):
        cd.Deployment(second, second_state).run("bootstrap", {k: good[k] for k in ("sha", "digest")})
    assert second.live()[0] == good["image_id"]
    second.run(["docker", "exec", "rag-api", "python", "-c",
                "import os; assert os.environ.get('PROFILE_TRIAL') == 'selected'"])
    # Reconnect inside the running container and check current_database()
    # and current_user with the same verifier used by preflight.
    second.run(["docker", "exec", "-i", "rag-api", "python", "-"],
               stdin=(root / "verify_database.py").read_text(), timeout=90)
    print("PASS: selected profile, live PostgreSQL identity and settings", flush=True)
    cd.Deployment(second, second_state).run("rollback", None)
    second.require_empty()
    assert (app / ".env").read_bytes() == env_before
    print("PASS: APP02 initial deployment, smoke and rollback to empty host", flush=True)
finally:
    try:
        if (app / "db-profiles").exists():
            (app / "db-profiles").rename(app / "checked-profiles")
        second.compose({k: v for k, v in good.items() if k != "profile_sha256"},
                       ["rm", "--stop", "--force", "rag-api"])
    finally:
        config.write_bytes(original)

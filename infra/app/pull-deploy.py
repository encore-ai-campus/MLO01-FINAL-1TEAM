#!/usr/bin/env python3
"""Apply an explicitly approved image to an approved APP host using the installed Compose project."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from smoke_test import SmokeCheckError, smoke, wait_healthy

REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
IMAGE = "ghcr.io/encore-ai-campus/mlo01-final-1team/rag-api"
WORKFLOW = ".github/workflows/rag-ci.yml"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
LEGACY_DB_CONTRACTS = frozenset({"v1.12", "v2.1", "v2.2", "v2.3"})
DB_CONTRACTS = LEGACY_DB_CONTRACTS | {"v2.4"}
APP = Path("/opt/app")
STATE_DIR = APP / "cd-state"
APPROVAL = APP / "cd" / "approved.json"


@contextmanager
def locked(path):
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_state(path):
    return json.loads(path.read_text()) if path.exists() else {}


def write_state(path, state):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as handle:
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)
    sync_dir(path.parent)


def approval(path):
    if not path.exists():
        return None
    info = path.lstat()
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise RuntimeError("Approval file must be a root-owned, non-writable-by-others regular file")
    data = json.loads(path.read_text())
    if (set(data) != {"sha", "digest"} or not SHA.fullmatch(data["sha"])
            or not DIGEST.fullmatch(data["digest"])):
        raise RuntimeError("Approval must contain a full Git SHA and OCI sha256 digest")
    return data


def read_rollback_contracts(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise RuntimeError("Rollback history must be a root-owned, non-writable-by-others regular file")
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or any(
        not DIGEST.fullmatch(image_id) or not isinstance(contract, str) or contract not in LEGACY_DB_CONTRACTS
        for image_id, contract in data.items()
    ):
        raise RuntimeError("Rollback history requires image IDs and recognized DB contracts")
    return data


def command(args, *, env=None, stdin=None, timeout=90, capture=False):
    # Avoid returning raw errors or printing expanded Compose configuration.
    done = subprocess.run(args, env=env, input=stdin,
                          stdin=subprocess.DEVNULL if stdin is None else None, text=True, timeout=timeout,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)
    if done.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed ({done.returncode})")
    return done.stdout.strip() if capture else None


def private_bytes(path, label):
    # Inspect and read the same inode. Never block on a substituted FIFO.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError:
        raise RuntimeError(f"Unsafe {label}") from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise RuntimeError(f"Unsafe {label}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def deployment_token(app, *, optional=False):
    path = app / "cd" / "gh-token"
    try:
        raw = private_bytes(path, "GitHub deployment credential file")
    except FileNotFoundError:
        if optional:
            return None
        raise
    value = raw.decode("ascii", errors="replace").strip()
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise RuntimeError("Invalid GitHub deployment credential file")
    return value


def github_json(path, *, token=None):
    url = f"https://api.github.com/repos/{REPO}/{path}"
    request = Request(url, headers={"Accept": "application/vnd.github+json"})
    if token is not None:
        # Never forward a deployment credential on a redirect.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def successful_ci(sha, *, token=None):
    query = urlencode({"branch": "dev", "event": "push", "head_sha": sha, "per_page": 30})
    runs = github_json(f"actions/workflows/rag-ci.yml/runs?{query}", token=token)["workflow_runs"]
    for run in runs:
        if (run["head_sha"] == sha and run["head_branch"] == "dev" and run["event"] == "push"
                and run["head_repository"]["full_name"].lower() == REPO.lower()
                and run["path"].split("@")[0] == WORKFLOW):
            if run["status"] != "completed" or run["conclusion"] != "success":
                break
            jobs = github_json(f"actions/runs/{run['id']}/jobs?filter=latest", token=token)["jobs"]
            if any(job["name"] == "Publish tested RAG image" and job["conclusion"] == "success"
                   for job in jobs):
                return run["id"]
            break
    raise RuntimeError("No successful dev push RAG CI and image publication for the approved SHA")


# Never accept a caller-supplied hostname or Compose project.
PROJECTS = {"app01": "app", "app02": "app02"}


class Runtime:
    def __init__(self, app, host="app01"):
        self.project = PROJECTS[host]
        self.app = app
        self.env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root",
                    "DOCKER_HOST": "unix:///var/run/docker.sock", "LC_ALL": "C",
                    "GH_PROMPT_DISABLED": "1"}

    def run(self, args, **kwargs):
        env = self.env.copy()

        if args[:2] in (["docker", "buildx"], ["docker", "pull"], ["gh", "attestation"]):
            # Keep registry credentials out of Compose, DB probes and service profiles.
            folder = self.app / "cd" / "ghcr"
            try:
                info = folder.lstat()
            except FileNotFoundError:
                pass  # Existing installations use Docker's default credential store.
            else:
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077):
                    raise RuntimeError("Unsafe registry credential directory")
                config = private_bytes(folder / "config.json", "registry credential file")
                try:
                    registry = json.loads(config)
                    auth = registry["auths"]["ghcr.io"]["auth"]
                    if not isinstance(auth, str) or not auth.strip():
                        raise ValueError
                except (TypeError, KeyError, ValueError):
                    raise RuntimeError("Missing GHCR login in dedicated registry store") from None
                env["DOCKER_CONFIG"] = str(folder)

        if args[0] == "gh":
            env["GH_TOKEN"] = deployment_token(self.app)

        return command(args, env=env, **kwargs)

    def candidate(self, approved):
        sha, digest = approved["sha"], approved["digest"]
        ci = successful_ci(sha, token=deployment_token(self.app, optional=True))
        tag = f"{IMAGE}:sha-{sha}"
        manifest = self.run(["docker", "buildx", "imagetools", "inspect",
                             "--format", "{{.Manifest}}", tag], capture=True)
        if re.findall(r"(?m)^Digest:\s*(sha256:[0-9a-f]{64})\s*$", manifest) != [digest]:
            raise RuntimeError("Approved digest does not match the registry SHA tag")
        ref = f"{IMAGE}@{digest}"
        self.run(["gh", "attestation", "verify", f"oci://{ref}", "--repo", REPO,
                  "--signer-workflow", f"{REPO}/{WORKFLOW}", "--source-ref", "refs/heads/dev",
                  "--source-digest", sha, "--deny-self-hosted-runners"])
        self.run(["docker", "pull", ref], timeout=300)
        revision = self.run(["docker", "image", "inspect", "--format",
                             '{{index .Config.Labels "org.opencontainers.image.revision"}}', ref],
                            capture=True)
        if revision != sha:
            raise RuntimeError("Image revision label does not match the approved SHA")
        return {**approved, "ref": ref, "run": ci, "image_id": self.image_id(ref)}

    def image_id(self, ref):
        image = self.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref], capture=True)
        if not DIGEST.fullmatch(image):
            raise RuntimeError("Unexpected Docker image ID")
        return image

    def live(self):
        found = self.run(["docker", "inspect", "--type", "container", "--format",
                          '{{index .Config.Labels "com.docker.compose.project"}} {{.Image}} '
                          '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}} '
                          '{{.RestartCount}}', "rag-api"], capture=True).split()
        if (len(found) not in (4, 5) or found[0] != self.project or found[2] != "true"
                or not DIGEST.fullmatch(found[1]) or (len(found) == 5 and found[3] != "healthy")):
            raise SmokeCheckError("RAG container is not running as the expected Compose service")
        return found[1], int(found[-1])

    def require_empty(self):
        if self.project != "app02":
            raise RuntimeError("Bootstrap is restricted to APP02")
        for selector in ("name=^/rag-api$", "label=com.docker.compose.project=app02"):
            if self.run(["docker", "ps", "-aq", "--filter", selector], capture=True):
                raise RuntimeError("Existing container blocks bootstrap")

    def undo_initial(self, target):
        # Absence is only valid after a successful daemon query. Bind cleanup
        # to the exact container ID, project, service and verified image.
        if self.project != "app02":
            raise RuntimeError("Unexpected bootstrap recovery host")
        ids = self.run(["docker", "ps", "-aq", "--no-trunc", "--filter", "name=^/rag-api$"],
                       capture=True)
        if not ids:
            return
        if not re.fullmatch(r"[0-9a-f]{64}", ids):
            raise RuntimeError("Ambiguous bootstrap container")
        identity = self.run(["docker", "inspect", "--type", "container", "--format",
                             '{{index .Config.Labels "com.docker.compose.project"}} '
                             '{{index .Config.Labels "com.docker.compose.service"}} '
                             '{{index .Config.Labels "com.docker.compose.project.working_dir"}} '
                             '{{.Image}}', ids], capture=True)
        if identity != f"app02 rag-api {self.app} {target['image_id']}":
            raise RuntimeError("Refusing to remove an unrelated container")
        self.run(["docker", "stop", ids])
        self.run(["docker", "rm", ids])

    def service_env(self, target, *, pin=False):
        """Opt in per host. Never fall back to .env for a recorded profile."""
        folder = self.app / "db-profiles"
        expected = target.get("profile_sha256")
        try:
            info = folder.lstat()
        except FileNotFoundError:
            if "profile_sha256" in target:
                raise RuntimeError("Recorded database profile directory is missing") from None
            return None
        image = target["image_id"]
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or not DIGEST.fullmatch(image)):
            raise RuntimeError("Unsafe database profile directory or image ID")
        path = folder / (image.split(":")[1] + ".env")
        value = hashlib.sha256(private_bytes(path, "database profile")).hexdigest()
        if pin and "profile_sha256" not in target:
            target["profile_sha256"] = value
        elif expected != value:
            raise RuntimeError("Database profile changed or was not verified")
        return path

    def check_profile_source(self, target, profile):
        # --env-file alone only supplies interpolation. Inspect the service's
        # unresolved env_file before using this Compose file for a DB probe.
        model = self.compose(target, ["config", "--no-env-resolution", "--format", "json"],
                             capture=True)
        try:
            service = json.loads(model)["services"]["rag-api"]
            source, = service["env_file"]
            if (not isinstance(source, dict) or source.get("path") != str(profile)
                    or source.get("required", True) is not True or service.get("environment")):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError("Compose must use only the selected database profile") from None

    def check_live_database(self, target):
        if self.service_env(target) is None:
            return
        try:
            rendered = json.loads(self.compose(target, ["config", "--format", "json"], capture=True))
            desired = rendered["services"]["rag-api"]["environment"]
            variables = json.loads(self.run(["docker", "inspect", "--type", "container", "--format",
                                             "{{json .Config.Env}}", "rag-api"], capture=True))
            actual = dict(item.split("=", 1) for item in variables)
            if not isinstance(desired, dict):
                raise ValueError
            # Compose serializes each literal dollar twice. Inspect returns
            # the original bytes, so unescape only the rendered side, once.
            desired = {k: v.replace("$$", "$") if isinstance(v, str) else v
                       for k, v in desired.items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError("Cannot validate the running database binding") from None
        for name, default in (("DATABASE_URL", None), ("RAG_DB_NAME", "rag_dev"),
                              ("RAG_DB_CONTRACT", "v1.12")):
            if not actual.get(name, default) or actual.get(name, default) != desired.get(name, default):
                raise RuntimeError("Running database binding differs from the selected profile")
        # The RAG connection alone does not identify the active login service.
        # Compare in memory only. Never persist the separate auth DSN or key.
        for name in ("AUTH_MODE", "AUTH_REQUIRED", "AUTH_DATABASE_URL", "AUTH_PUBLIC_ORIGIN",
                     "AUTH_ACCOUNT_DATABASE_URL", "AUTH_ACCOUNT_WRITES_ENABLED", "AUTH_HMAC_KEY",
                     "FORWARDED_ALLOW_IPS"):
            if actual.get(name) != desired.get(name):
                raise RuntimeError("Running authentication settings differ from the selected profile")

    def preserve(self):
        image, _ = self.live()
        # Preserve the first deployment too, even if it was built locally.
        tag = "rag-api:cd-rollback-" + image.split(":")[1]
        self.run(["docker", "image", "tag", image, tag])
        target = {"ref": tag, "image_id": image}
        if self.service_env(target, pin=True):
            self.check_live_database(target)
            self.preflight(target, rollback=True)
        return target

    def compose(self, target, args, **kwargs):
        profile = self.service_env(target)
        env = {**self.env, "RAG_IMAGE": target["ref"]}
        if profile:
            env["RAG_SERVICE_ENV_FILE"] = str(profile)
        cmd = ["docker", "compose", "--project-name", self.project, "--project-directory", str(self.app),
               "--env-file", str(profile or self.app / ".env"), "-f", str(self.app / "compose.yml")]
        return command(cmd + args, env=env, **kwargs)

    def rollback_contract(self, image_id):
        variables = json.loads(self.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Env}}", image_id],
            capture=True,
        ))
        if variables is not None and (
            not isinstance(variables, list) or not all(isinstance(item, str) for item in variables)
        ):
            raise RuntimeError("Unexpected image environment")
        declared = [
            variable.partition("=")[2] for variable in (variables or [])
            if variable.startswith("APP_IMAGE_DB_CONTRACT=")
        ]
        features = [entry.partition("=")[2] for entry in (variables or [])
                    if entry.startswith("APP_IMAGE_DB_FEATURES=")]
        if len(features) > 1 or (features and declared != ["v2.4"]):
            raise RuntimeError("Rollback image has invalid DB capability metadata")
        if declared:
            if len(declared) != 1 or declared[0] not in DB_CONTRACTS:
                raise RuntimeError("Rollback image has an invalid DB contract")
            return declared[0], features[0] if features else ""
        history = read_rollback_contracts(self.app / "cd" / "rollback-contracts.json")
        if image_id not in history:
            raise RuntimeError("Rollback image DB contract could not be verified")
        return history[image_id], ""

    def preflight(self, target, *, rollback=False):
        if self.image_id(target["ref"]) != target["image_id"]:
            raise RuntimeError("Local image does not match the recorded image ID")
        profile = self.service_env(target, pin=not rollback)
        if profile:
            self.check_profile_source(target, profile)
        flags = ["run", "--rm", "-T", "--no-deps", "--pull", "never"]
        if rollback:
            contract, features = self.rollback_contract(target["image_id"])
            flags.extend(("-e", f"APP_IMAGE_DB_CONTRACT={contract}", "-e", f"APP_IMAGE_DB_FEATURES={features}"))
        self.compose(target, ["config", "--quiet"])
        probe = Path(__file__).with_name("verify_database.py").read_text()
        self.compose(target, flags + ["--entrypoint", "python", "rag-api", "-"], stdin=probe, timeout=90)

    def activate(self, target):
        if self.image_id(target["ref"]) != target["image_id"]:
            raise RuntimeError("Local image does not match the recorded image ID")
        profile = self.service_env(target)
        if profile:
            self.check_profile_source(target, profile)
        self.compose(target, ["up", "-d", "--no-build", "--no-deps", "--pull", "never", "rag-api"],
                     timeout=120)

    def verify(self, target):
        last_restart = None

        def check():
            nonlocal last_restart
            image, restart = self.live()
            binding = self.run(["docker", "port", "rag-api", "8000/tcp"], capture=True)
            if image != target["image_id"] or binding != "127.0.0.1:8000":
                raise SmokeCheckError("Unexpected running image or port binding")
            if last_restart is not None and restart != last_restart:
                last_restart = restart
                raise SmokeCheckError("Container restarted during verification")
            last_restart = restart
            smoke()

        wait_healthy(check)
        self.check_live_database(target)


class Deployment:
    def __init__(self, runtime, directory):
        self.runtime = runtime
        self.directory = directory
        self.path = directory / "state.json"
        self.state = read_state(self.path)

    def save(self):
        write_state(self.path, self.state)

    def audit(self, event, image):
        entry = {"time": datetime.now(timezone.utc).isoformat(), "event": event, **image}
        with (self.directory / "history.jsonl").open("a") as log:
            print(json.dumps(entry), file=log, flush=True)
            os.fsync(log.fileno())
        print(event, image.get("sha", image["image_id"]), flush=True)

    def recover(self, *, operator_retry=False):
        if self.state.get("recovery_required") and not operator_retry:
            raise RuntimeError("Recovery requires operator verification; deployment remains held")
        pending = self.state["pending"]
        target = {"image_id": "unknown"}
        try:
            if not isinstance(pending, dict):
                raise RuntimeError("Malformed pending recovery state")
            for key in ("target", "previous"):
                item = pending[key]
                if key == "previous" and item is None:
                    continue
                if (not isinstance(item, dict) or not DIGEST.fullmatch(item.get("image_id", ""))
                        or not isinstance(item.get("ref"), str) or not item["ref"]
                        or (item.get("digest") and (not DIGEST.fullmatch(item["digest"])
                                                    or not SHA.fullmatch(item.get("sha", ""))))):
                    raise RuntimeError("Malformed pending recovery image")
            previous, target = pending["previous"], pending["target"]
            if previous is None:
                if (pending.get("bootstrap") is not True or getattr(self.runtime, "project", None) != "app02"
                        or target["ref"].startswith("rag-api:cd-rollback-")):
                    raise RuntimeError("Missing recovery image outside APP02 bootstrap")
                self.runtime.undo_initial(target)
            else:
                if pending.get("bootstrap"):
                    raise RuntimeError("Conflicting bootstrap recovery state")
                self.runtime.preflight(previous, rollback=True)
                self.runtime.activate(previous)
                self.runtime.verify(previous)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            self.state["recovery_required"] = True
            self.save()
            self.audit("recovery-required", target)
            raise
        self.state.pop("recovery_required", None)
        if previous is None:
            self.state.pop("current", None)
            self.state.pop("previous", None)
        else:
            self.state["current"] = previous
            # Only a fresh APP02 bootstrap can be undone to an empty host.
            # Keep any real rollback target across a failed upgrade.
            if getattr(self.runtime, "project", None) == "app02" and self.state.get("previous") is None:
                self.state.pop("previous", None)
        if target.get("digest"):
            self.state.setdefault("failed", {})[target["digest"]] = target["sha"]
        del self.state["pending"]
        self.save()
        self.audit("rolled-back", target)

    def switch(self, target, current):
        self.state["pending"] = {"previous": current, "target": target}
        if current is None:
            self.state["pending"]["bootstrap"] = True
        self.save()  # Persist the recovery point before touching Compose.
        self.audit("switch-started", target)
        try:
            self.runtime.activate(target)
            self.runtime.verify(target)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            self.recover()  # Failed rollback preserves pending state for the next run.
            raise
        self.state.update(current=target, previous=current)
        del self.state["pending"]
        self.save()
        self.audit("deployed", target)

    def preserve_current(self, current):
        preserved = self.runtime.preserve()
        if current and current["image_id"] != preserved["image_id"]:
            raise RuntimeError("Running image differs from deploy state; review manual drift")
        if ("profile_sha256" in current
                and current["profile_sha256"] != preserved.get("profile_sha256")):
            raise RuntimeError("Database profile differs from deploy state")
        return {**current, **preserved}

    def run(self, mode, approved):
        if "pending" in self.state:
            if mode == "check":
                raise RuntimeError("Recovery pending; run the deployment service to recover")
            self.recover(operator_retry=mode == "rollback")
            return
        if mode == "rollback":
            current, previous = self.state.get("current"), self.state.get("previous")
            if (getattr(self.runtime, "project", None) == "app02"
                    and current and "previous" in self.state and previous is None
                    and isinstance(current.get("ref"), str)
                    and not current["ref"].startswith("rag-api:cd-rollback-")):
                self.state["pending"] = {"bootstrap": True, "target": current, "previous": None}
                self.save()
                self.recover(operator_retry=True)
                return
            if not current or not previous:
                raise RuntimeError("No recorded previous deployment")
            fallback = self.preserve_current(current)
            self.runtime.preflight(previous, rollback=True)
            if current.get("digest"):
                self.state.setdefault("failed", {})[current["digest"]] = current["sha"]
            self.switch(previous, fallback)
            return
        if mode == "bootstrap":
            if not approved or self.state.get("current"):
                raise RuntimeError("Bootstrap requires approval and no deployment")
            self.runtime.require_empty()
        if not approved:
            print("No locally approved release")
            return
        if (mode == "deploy" and getattr(self.runtime, "project", None) == "app02"
                and not self.state.get("current")):
            raise RuntimeError("APP02 requires explicit --bootstrap")
        if self.state.get("current", {}).get("digest") == approved["digest"]:
            print("Approved digest already deployed")
            return
        if approved["digest"] in self.state.get("failed", {}):
            print("Approved digest is on the failure list")
            return
        target = self.runtime.candidate(approved)
        try:
            self.runtime.preflight(target)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            if mode != "check":
                self.state.setdefault("failed", {})[target["digest"]] = target["sha"]
                self.save()
            self.audit("preflight-blocked", target)
            raise
        if mode == "check":
            self.audit("candidate-verified", target)
            return
        if mode == "bootstrap":
            self.runtime.require_empty()
            self.switch(target, None)
            return
        fallback = self.preserve_current(self.state.get("current", {}))
        self.runtime.verify(fallback)
        self.switch(target, fallback)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_const", dest="mode", const="check")
    modes.add_argument("--rollback", action="store_const", dest="mode", const="rollback")
    modes.add_argument("--bootstrap", action="store_const", dest="mode", const="bootstrap")
    parser.set_defaults(mode="deploy")
    options = parser.parse_args()
    host = socket.gethostname().split(".")[0]
    if os.geteuid() != 0 or host not in PROJECTS:
        raise RuntimeError("Requires root on an approved APP host")
    if options.mode == "bootstrap" and host != "app02":
        raise RuntimeError("Bootstrap is restricted to APP02")
    if host == "app02" and os.path.lexists(STATE_DIR / host):
        raise RuntimeError("Review legacy APP02 state before moving to the separate directory")
    directory = STATE_DIR if host == "app01" else STATE_DIR.with_name("cd-state-app02")
    path = APPROVAL if host == "app01" else APP / "cd" / "approved-app02.json"
    os.umask(0o077)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(directory / "deploy.lock") as acquired:
        if not acquired:
            print("Deployment lock held; skipping")
            return
        deployment = Deployment(Runtime(APP, host), directory)
        # Interrupted deployments take precedence over any new approval.
        approved = None if options.mode == "rollback" or "pending" in deployment.state else approval(path)
        deployment.run(options.mode, approved)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        # Network and JSON exceptions can carry response details; log only their type.
        print(str(error) if type(error) in (RuntimeError, SmokeCheckError) else type(error).__name__, file=sys.stderr)
        sys.exit(1)

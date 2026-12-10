"""Validate the artifacts and authorization for a teamdev release."""

import hashlib
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
SOURCE_REF = "refs/heads/dev"
WORKFLOWS = {
    "manifest": "release.yml",
    "db-revalidation": "database-cd.yml",
    "authorization": "release-approval.yml",
    "receipt": "release-receipts.yml",
}
IMAGES = {
    "APP01": "rag-api",
    "PIPE01": "upmutok-pipe",
    "WEB01": "upmutok-web",
}
SERVICES = frozenset((*IMAGES, "DB01", "MON01"))
MAX_SIZE = 128 * 1024
MAX_OBSERVATION_AGE = timedelta(minutes=5)


class InvalidRelease(ValueError):
    """An input could not be authenticated or did not match the release contract."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRelease(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _object(value, *fields):
    if not isinstance(value, dict) or value.keys() != set(fields):
        raise InvalidRelease("unexpected fields in release contract")
    return value


def _decode(raw, *fields):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_SIZE:
        raise InvalidRelease("invalid release document size")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise InvalidRelease("invalid release JSON") from exc
    document = _object(value, "schema_version", "environment", *fields)
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise InvalidRelease("unsupported release schema")
    if document["environment"] != "teamdev":
        raise InvalidRelease("unexpected release environment")
    return document


def _pattern(value, pattern, label):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise InvalidRelease(f"invalid {label}")
    return value


def _sequence(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise InvalidRelease("invalid release sequence")
    return value


def _time(value):
    _pattern(value, r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", "UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise InvalidRelease("invalid UTC timestamp") from exc


def _service(value):
    if not isinstance(value, str) or value not in SERVICES:
        raise InvalidRelease("unknown release target")
    return value


def _list(value, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise InvalidRelease("invalid release list")
    return value


def _contracts(values):
    contracts = [_pattern(v, r"[a-z0-9][a-z0-9_.-]{0,63}", "contract") for v in _list(values, 16)]
    if len(set(contracts)) != len(contracts):
        raise InvalidRelease("duplicate contract")
    return frozenset(contracts)


def _sha(value, size=64):
    return _pattern(value, rf"[0-9a-f]{{{size}}}", "SHA")


@dataclass(frozen=True)
class Dependency:
    service: str
    contract: str
    same_release: bool


@dataclass(frozen=True)
class Image:
    image: str
    digest: str

    @property
    def key(self):
        return "image:" + self.digest


@dataclass(frozen=True)
class Migrations:
    entries: tuple

    @property
    def key(self):
        return "sql:" + sha256(json.dumps(self.entries, separators=(",", ":")).encode("utf-8"))


@dataclass(frozen=True)
class MonitoringConfig:
    digest: str

    @property
    def key(self):
        return "config:" + self.digest


@dataclass(frozen=True)
class Target:
    service: str
    artifact: Image | Migrations | MonitoringConfig
    provides: frozenset[str]
    requires: tuple[Dependency, ...]

    @property
    def artifact_key(self):
        return self.artifact.key


@dataclass(frozen=True)
class Manifest:
    sequence: int
    previous_hash: str | None
    digest: str
    source_sha: str
    risk: str
    targets: tuple[Target, ...]

    def target(self, service):
        for target in self.targets:
            if target.service == service:
                return target
        raise InvalidRelease("service is absent from the release")


@dataclass(frozen=True)
class Authorization:
    sequence: int
    manifest_hash: str
    service: str
    decision: str
    mode: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class Receipt:
    service: str
    manifest_hash: str
    sequence: int
    artifact_key: str
    provides: frozenset[str]
    status: str
    observed_at: datetime


@dataclass(frozen=True)
class DBHistory:
    oid: int
    system_identifier: str
    sequence: int
    manifest_hash: str
    artifact_key: str
    digest: str
    observed_at: datetime
    entries: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class DBResolution:
    manifest_hash: str
    history_hash: str
    successor_hash: str | None
    issued_at: datetime
    expires_at: datetime


def read_db_history(raw, verifier):
    row = _decode(raw, "database", "oid", "system_identifier", "sequence", "manifest_sha256",
                  "artifact_key", "observed_at", "migrations")
    if row["database"] != "rag_v21_teamdev" or type(row["oid"]) is not int or not 1 <= row["oid"] <= 2**32 - 1:
        raise InvalidRelease("unexpected recovery database")
    system_identifier = _pattern(row["system_identifier"], r"[0-9]{1,20}", "database system identifier")
    versions = []
    for entry in _list(row["migrations"], 500):
        entry = _object(entry, "version", "sha256")
        version = _pattern(entry["version"], r"[0-9]{8}_[0-9]{2}", "migration version")
        versions.append((version, _sha(entry["sha256"])))
    ids = [version for version, _ in versions]
    if ids != sorted(set(ids)):
        raise InvalidRelease("database recovery history must be unique and ordered")
    proof = DBHistory(
        row["oid"], system_identifier, _sequence(row["sequence"]), _sha(row["manifest_sha256"]),
        _pattern(row["artifact_key"], r"sql:[0-9a-f]{64}", "migration batch"),
        sha256(raw), _time(row["observed_at"]), tuple(versions),
    )
    verifier.verify(raw, "receipt")
    return proof


def read_db_resolution(raw, verifier):
    row = _decode(raw, "manifest_sha256", "history_sha256", "successor_manifest_sha256",
                  "mode", "issued_at", "expires_at")
    if row["mode"] != "independent":
        raise InvalidRelease("database resolution requires independent approval")
    successor = row["successor_manifest_sha256"]
    approval = DBResolution(
        _sha(row["manifest_sha256"]), _sha(row["history_sha256"]),
        None if successor is None else _sha(successor),
        _time(row["issued_at"]), _time(row["expires_at"]),
    )
    if not timedelta(0) < approval.expires_at - approval.issued_at <= timedelta(hours=4):
        raise InvalidRelease("database resolution exceeds its approval window")
    verifier.verify(raw, "authorization")
    return approval


def _artifact(service, value):
    if service in IMAGES:
        image = _object(value, "image", "digest")
        expected = f"ghcr.io/{REPO.lower()}/{IMAGES[service]}"
        if image["image"] != expected:
            raise InvalidRelease("image does not belong to the target")
        return Image(expected, _pattern(image["digest"], r"sha256:[0-9a-f]{64}", "image digest"))
    if service == "MON01":
        config = _object(value, "sha256")
        return MonitoringConfig(_sha(config["sha256"]))

    batch = _object(value, "migrations")
    entries = []
    for row in _list(batch["migrations"], 100):
        migration = _object(row, "version", "path", "sha256")
        version = _pattern(migration["version"], r"[0-9]{8}_[0-9]{2}", "migration version")
        path = _pattern(
            migration["path"],
            rf"infra/database/migrations/v2\.1/{version}_[a-z0-9_]+\.sql",
            "migration path",
        )
        entries.append((version, path, _sha(migration["sha256"])))
    versions = [row[0] for row in entries]
    if not versions or versions != sorted(set(versions)):
        raise InvalidRelease("migration batch must be unique and ordered")
    return Migrations(tuple(entries))


def _dependency(raw):
    entry = _object(raw, "service", "contract", "same_release")
    if type(entry["same_release"]) is not bool:
        raise InvalidRelease("invalid dependency scope")
    service = _service(entry["service"])
    contract = _pattern(entry["contract"], r"[a-z0-9][a-z0-9_.-]{0,63}", "contract")
    return Dependency(service, contract, entry["same_release"])


def _target(raw):
    entry = _object(raw, "service", "artifact", "provides", "requires")
    service = _service(entry["service"])
    dependencies = tuple(_dependency(row) for row in _list(entry["requires"], 16))
    if len(set(dependencies)) != len(dependencies) or any(row.service == service for row in dependencies):
        raise InvalidRelease("duplicate or self-referencing dependency")
    return Target(service, _artifact(service, entry["artifact"]), _contracts(entry["provides"]), dependencies)


def _check_dependencies(targets):
    by_service = {target.service: target for target in targets}
    if not targets or len(by_service) != len(targets):
        raise InvalidRelease("release requires unique targets")
    remaining = {}
    for target in targets:
        required = set()
        for dep in target.requires:
            if dep.same_release or dep.service in by_service:
                provider = by_service.get(dep.service)
                if provider is None or dep.contract not in provider.provides:
                    raise InvalidRelease("release does not provide a required contract")
                required.add(dep.service)
        remaining[target.service] = required
    done = set()
    while remaining:
        ready = {service for service, requires in remaining.items() if requires <= done}
        if not ready:
            raise InvalidRelease("cyclic release dependencies")
        done.update(ready)
        for service in ready:
            del remaining[service]


class GitHubAttestations:
    """Use GitHub CLI's Sigstore verifier against a locally trusted workflow."""

    def verify(self, raw, purpose, *, source_sha=None):
        workflow = WORKFLOWS[purpose]
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / f"{purpose}.json"
            artifact.write_bytes(raw)
            command = [
                "gh", "attestation", "verify", str(artifact), "--repo", REPO,
                "--signer-workflow", f"{REPO}/.github/workflows/{workflow}",
                "--source-ref", SOURCE_REF, "--deny-self-hosted-runners",
            ]
            if source_sha is not None:
                command.extend(("--source-digest", source_sha))
            try:
                subprocess.run(command, check=True, timeout=45, capture_output=True)
            except (OSError, subprocess.SubprocessError) as exc:
                raise InvalidRelease(f"{purpose} attestation verification failed") from exc


def read_manifest(raw, verifier):
    entry = _decode(raw, "sequence", "previous_manifest_sha256", "source_sha", "risk", "targets")
    sequence = _sequence(entry["sequence"])
    previous = entry["previous_manifest_sha256"]
    if sequence == 1 and previous is not None:
        raise InvalidRelease("initial release cannot have a predecessor")
    if sequence > 1:
        previous = _sha(previous)
    source = _sha(entry["source_sha"], 40)
    risk = entry["risk"]
    if risk not in ("normal", "high"):
        raise InvalidRelease("unknown release risk")
    targets = tuple(_target(row) for row in _list(entry["targets"], len(SERVICES)))
    _check_dependencies(targets)
    if risk == "normal" and any(target.service == "DB01" for target in targets):
        raise InvalidRelease("database changes require high-risk authorization")
    verifier.verify(raw, "manifest", source_sha=source)
    return Manifest(sequence, previous, sha256(raw), source, risk, targets)


def read_authorization(raw, verifier, *, source_sha=None):
    item = _decode(raw, "sequence", "manifest_sha256", "service", "decision", "mode", "issued_at", "expires_at")
    auth = Authorization(
        _sequence(item["sequence"]), _sha(item["manifest_sha256"]), _service(item["service"]),
        item["decision"], item["mode"], _time(item["issued_at"]), _time(item["expires_at"]),
    )
    if auth.decision not in ("deploy", "hold", "revoke"):
        raise InvalidRelease("unknown approval decision")
    limits = {"protected-dev": timedelta(hours=24), "independent": timedelta(hours=4)}
    if not isinstance(auth.mode, str) or auth.mode not in limits:
        raise InvalidRelease("unknown approval method")
    if not timedelta(0) < auth.expires_at - auth.issued_at <= limits[auth.mode]:
        raise InvalidRelease("approval exceeds its permitted window")
    if auth.decision != "deploy" and auth.mode != "independent":
        raise InvalidRelease("holds and revocations require independent approval")
    verifier.verify(raw, "authorization", source_sha=source_sha)
    return auth


def parse_receipt(raw):
    row = _decode(raw, "service", "manifest_sha256", "sequence", "artifact_key", "provides", "status", "observed_at")
    if row["status"] not in ("DEPLOYED", "FAILED", "ROLLED_BACK", "RECOVERY_REQUIRED"):
        raise InvalidRelease("unknown deployment result")
    return Receipt(
        _service(row["service"]), _sha(row["manifest_sha256"]), _sequence(row["sequence"]),
        _pattern(row["artifact_key"], r"(?:image:sha256:|sql:|config:)[0-9a-f]{64}", "artifact identity"),
        _contracts(row["provides"]), row["status"], _time(row["observed_at"]),
    )


def read_receipt(raw, verifier):
    receipt = parse_receipt(raw)
    verifier.verify(raw, "receipt")
    return receipt


def require_eligible(manifest, service, authorization, receipts, *, observed_at, now):
    """Evaluate the latest verified authorization and current verified receipts."""
    target = manifest.target(service)
    if now.tzinfo is None or observed_at.tzinfo is None or not timedelta(0) <= now - observed_at <= MAX_OBSERVATION_AGE:
        raise InvalidRelease("approval feed is stale")
    if (authorization.manifest_hash, authorization.service) != (manifest.digest, service):
        raise InvalidRelease("approval is for another release or target")
    if authorization.decision != "deploy" or not authorization.issued_at <= now < authorization.expires_at:
        raise InvalidRelease("release is held, revoked or expired")
    if manifest.risk == "high" and authorization.mode != "independent":
        raise InvalidRelease("separate approval required")
    planned = {candidate.service for candidate in manifest.targets}
    for prerequisite in target.requires:
        receipt = receipts.get(prerequisite.service)
        if (
            receipt is None or receipt.service != prerequisite.service or receipt.status != "DEPLOYED"
            or not timedelta(0) <= now - receipt.observed_at <= MAX_OBSERVATION_AGE
            or prerequisite.contract not in receipt.provides
        ):
            raise InvalidRelease(f"dependency not verified: {prerequisite.service}")
        if prerequisite.same_release or prerequisite.service in planned:
            expected = manifest.target(prerequisite.service)
            if (receipt.manifest_hash, receipt.sequence, receipt.artifact_key) != (
                manifest.digest, manifest.sequence, expected.artifact_key
            ):
                raise InvalidRelease(f"dependency is on another release: {prerequisite.service}")

"""Offline selector check with synthetic GUIDs. Pass only the public CA+CRL PEM."""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from ad_worker.lab_policy import ROLES
from ad_worker.policy import DEPARTMENTS
from select_release import select


def blocked(fn):
    try:
        fn()
    except ValueError:
        return
    raise RuntimeError("expected rejection")


def exercise(public):
    if b"PRIVATE KEY" in public:
        raise ValueError("public input only")
    def digest(data):
        return hashlib.sha256(data).hexdigest()
    def build(roles):
        data = json.dumps({key: {code: str(uuid4()) for code in codes} for key, codes in (
            ("department_groups", DEPARTMENTS), ("department_ous", DEPARTMENTS),
            ("retired_ou", ["retired"]), ("role_groups", roles))}).encode()
        doc = json.dumps({"inventory": digest(data), "bundle": digest(public)}).encode()
        name = digest(doc)
        path = root / name
        (path / "trust").mkdir(parents=True)
        (path / "inventory").mkdir()
        (path / "inventory/routes.json").write_bytes(data)
        (path / "trust/bundle.pem").write_bytes(public)
        (path / "manifest.json").write_bytes(doc)
        return name
    def change(mode, old, new):
        select(root, mode, old, new, approved=f"{mode}:{old}:{new}")
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        active = root / "selected.json"
        bad, first, second = build([]), build(ROLES), build(ROLES)
        blocked(lambda: change("plan", "none", bad))
        change("plan", "none", first)
        blocked(lambda: select(root, "apply", "none", first))
        if active.exists():
            raise RuntimeError("unexpected write")
        change("apply", "none", first)
        blocked(lambda: change("apply", "none", second))
        change("apply", first, second)
        blocked(lambda: change("rollback", second, "none"))
        change("rollback", second, first)
        if json.loads(active.read_bytes())["current"] != first:
            raise RuntimeError("failed rollback")
        (root / second / "trust/bundle.pem").write_bytes(b"wrong")
        blocked(lambda: change("apply", first, second))
        if json.loads(active.read_bytes())["current"] != first:
            raise RuntimeError("failed safe state")
    print("manifest, missing role, approvals, stale version, rollback and bad bundle: ok")


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).read_bytes())

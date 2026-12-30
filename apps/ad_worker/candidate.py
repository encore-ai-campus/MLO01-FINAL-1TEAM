"""One-shot, non-writing candidate. Never imports an LDAP writer or production queue."""
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from uuid import UUID, uuid4

from . import probe
from .lab_policy import Event, ROLES, installation
from .lab_roster import Roster
from .lab_worker import Fixture, LabWorker
from .policy import DEPARTMENTS


def check_inventory(raw, digest):
    """Inventory is an approved export, not evidence of live ACLs or membership."""
    if len(raw) > 32768 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("inventory digest mismatch")

    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate key")
        return dict(pairs)

    data = json.loads(raw, object_pairs_hook=unique)
    expected = {"department_ous": set(DEPARTMENTS), "department_groups": set(DEPARTMENTS),
                "role_groups": set(ROLES), "retired_ou": {"retired"}}
    if not isinstance(data, dict) or data.keys() != expected.keys():
        raise ValueError("invalid manifest")
    targets = set()
    for section, codes in expected.items():
        mapping = data[section]
        if not isinstance(mapping, dict) or mapping.keys() != codes:
            raise ValueError("incomplete " + section)
        for value in mapping.values():
            if not isinstance(value, str):
                raise ValueError("GUID required")
            guid = UUID(value)
            if not guid.int or guid in targets or str(guid) != value:
                raise ValueError("ambiguous target")
            targets.add(guid)
    return len(targets)


def rehearse():
    """Self-contained synthetic run with a fresh temporary ledger and no secret volume."""
    if Path("/run/secrets").exists():
        raise RuntimeError("offline rehearsal accepts no secret mounts")
    co, person = installation(uuid4()), uuid4()
    day = date(2026, 12, 28)
    event = Event(co.key, person, uuid4(), 1, "join", "example", "E01", "ENG", uuid4(),
                  uuid4(), True, 1, "Test", "Sample", "P1", "employee", None, day)
    with tempfile.TemporaryDirectory() as tmp:
        roster = Roster(Path(tmp) / "lab.db", co, person, today=lambda: day)
        directory = Fixture()
        worker = LabWorker(roster, directory)
        if (roster.approve(event) != "accepted" or worker.run_job(event.key) != "succeeded"
                or worker.run_job(event.key) != "succeeded" or len(directory.entries) != 1
                or worker.inspect(event)):
            raise RuntimeError("rehearsal failed")
        return {"synthetic": True, "replay": "verified", "external_writes": False}


def main():
    probe.check_container()
    mode = os.environ.get("AD_CANDIDATE")
    if mode == "rehearsal":
        print(json.dumps(rehearse()))
        return
    if (mode != "preflight" or os.environ.get("COMPANY_AUTH_MODE") != "ad"
            or os.environ.get("PROBE_ROLE") != "worker"):
        raise RuntimeError("candidate mode refused")
    path = Path("/run/ad-inventory/routes.json")
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_size > 32768
            or not os.statvfs(path).f_flag & os.ST_RDONLY):
        raise RuntimeError("invalid inventory mount")
    count = check_inventory(path.read_bytes(), os.environ["AD_INVENTORY_SHA256"])
    probe.main()
    print(json.dumps({"inventory_targets": count, "external_writes": False, "bind": False}))


if __name__ == "__main__":
    main()

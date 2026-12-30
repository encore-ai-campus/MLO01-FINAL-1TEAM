"""Fixture only, executed inside a networkless container with an isolated /state mount."""
from datetime import date
import json
from pathlib import Path
import signal
import sys
from uuid import UUID

from ad_worker.candidate import probe
from ad_worker.lab_policy import Event, installation
from ad_worker.lab_roster import Roster
from ad_worker.lab_worker import Fixture, LabWorker


def require(ok):
    if not ok:
        raise RuntimeError("unexpected recovery state")


def main():
    probe.check_container()
    require(not Path("/run/secrets").exists())
    require({p.name for p in Path("/sys/class/net").iterdir()} <= {"lo"})
    day = date(2026, 12, 28)
    co = installation(UUID(int=1))
    event = Event(co.key, UUID(int=2), UUID(int=3), 1, "join", "example", "E01", "ENG",
                  UUID(int=4), UUID(int=5), True, 1, "Test", "Sample", "P1", "employee", None, day)
    root = Path("/state")
    phase = sys.argv[1]
    hr = Roster(root / "lab.sqlite", co, event.user, today=lambda: day,
                clock=lambda: 0 if phase == "wait" else 60)
    directory = Fixture()
    worker = LabWorker(hr, directory)
    if phase == "wait":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        require(hr.approve(event) in ("accepted", "duplicate"))
        directory.offline = True
        require(worker.run_job(event.key) == "retry_wait")
        require(not directory.entries)
        print("offline_checkpoint", flush=True)
        signal.pause()
        raise RuntimeError("unexpected wakeup")
    require(phase == "resume")
    require(worker.run_job(event.key) == "succeeded")
    with hr.tx() as db:
        guid = hr.mapping(db, event)
        events = [r[0] for r in db.execute("SELECT event FROM audit WHERE job=?", (event.key,))]
    require(guid and events.count("done_create_disabled") == 1 and events.count("retry_wait") == 1)
    if directory.entries:
        require(len(directory.entries) == 1 and str(next(iter(directory.entries))) == guid)
        require(not worker.inspect(event))
        outcome = "recovered"
    else:
        # A finished journal entry suppresses writes. No live directory persistence is assumed.
        outcome = "duplicate_suppressed"
    print(json.dumps({"result": outcome, "creations": 1, "retries": 1}))


if __name__ == "__main__":
    main()

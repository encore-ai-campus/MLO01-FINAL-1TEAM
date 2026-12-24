"""Offline rehearsal only. This module has no LDAP client, endpoint or credential path."""
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from .journal import fingerprint
from .lab_policy import Event, STATES, managed
from .lab_roster import Roster
from .worker import Entry, Review, Worker


@dataclass(frozen=True)
class Image(Entry):
    upn: str
    attributes: tuple


class Fixture:
    """Immutable directory images and independent, positive write receipts for fault injection."""

    def __init__(self):
        self.entries = {}
        self.receipts = {}
        self.offline = False
        self.lose_reply = None

    def read(self, guid):
        if self.offline:
            raise ConnectionError()
        if guid not in self.entries:
            raise Review()
        return self.entries[guid]

    def apply(self, event, step, before, after):
        if self.offline:
            raise ConnectionError()
        key = event.key, step
        if key in self.receipts or self.entries.get(after.guid) != before:
            raise Review()
        if before is None and any(
            x.login.casefold() == after.login or x.upn.casefold() == after.upn
            or x.employee.casefold() == after.employee.casefold() or x.user == event.user
            for x in self.entries.values()
        ):
            raise Review()
        self.entries[after.guid] = after
        self.receipts[key] = fingerprint(event), after
        if self.lose_reply == step:
            self.lose_reply = None
            raise TimeoutError()


class LabWorker(Worker):
    """Reuse claim, lease, journal, attempts and failure handling. Never invoke the pilot adapter."""

    def __init__(self, roster: Roster, fixture: Fixture):
        if type(fixture) is not Fixture or type(roster) is not Roster:
            raise TypeError("synthetic stores required")
        super().__init__(roster.company, fixture, roster)

    def process(self, decision):
        if type(decision) is not Event:
            raise TypeError("lab event required")
        decision.validate(self.policy)
        if not self.journal.current(decision):
            return "not_current"
        return super().process(decision)

    def _check(self, e):
        if not self.journal.current(e):
            raise Review()
        if self.directory.offline:
            raise ConnectionError()

    def _read(self, e, guid):
        item = self.directory.read(guid)
        if (item.guid != guid or item.company != self.policy.key or item.user != e.user
                or item.managed_ordinary_user is not True or item.employee != e.employee
                or item.login != e.login or item.upn != e.login + "@" + self.policy.suffix
                or item.ou not in {o for _, o, _ in self.policy.routes} | {self.policy.retired}):
            raise Review()
        return item

    def _reconcile(self, e, token):
        store, fixture = self.journal, self.directory
        self._check(e)
        target, wanted = e.target(self.policy)
        scope = managed(self.policy)
        active = STATES[e.action] == "active"
        guid, reserved, initialized = store.snapshot(e.key, token)

        def done(step):
            return store.completed(e.key, token, step)

        def apply(step, before, after):
            self._check(e)
            store.intent(e.key, token, step)
            fixture.apply(e, step, before, after)
            if self._read(e, after.guid) != after:
                raise Review()
            store.complete(e.key, token, step, after.guid if step == "create_disabled" else None)
            return after

        if guid is None:
            if e.action != "join":
                raise Review()
            # Separate simulated administrator receipt. Never grant CreateChild to the worker.
            guid = uuid4()
            apply("create_disabled", None,
                  Image(guid, e.company, e.user, e.login, e.employee, target, frozenset(),
                        False, False, True, e.login + "@" + self.policy.suffix, e.attributes))
        elif e.action == "join" and not done("create_disabled"):
            raise Review()
        if e.action == "rehire" and (not reserved or guid != e.verified_guid):
            raise Review()
        if reserved and e.action != "rehire":
            raise Review()

        item = self._read(e, guid)
        if initialized and not item.must_change:
            raise Review()
        if done("enable"):
            if not active or self._differences(e, item):
                raise Review()
            return "succeeded", False
        if e.action in ("join", "resume", "rehire") and item.enabled:
            raise Review()
        if e.action == "change" and not item.enabled and not done("disable"):
            raise Review()  # never undo an unexpected administrator suspension
        if item.enabled and (not active or self._differences(e, item)):
            item = apply("disable", item, replace(item, enabled=False))
        stale = (item.groups & scope) - (wanted if item.ou == target else frozenset())
        for group in sorted(stale):
            item = apply("remove_" + group.hex, item, replace(item, groups=item.groups - {group}))
        if item.ou != target:
            if item.enabled or item.groups & scope:
                raise Review()
            item = apply("admin_move", item, replace(item, ou=target))
        if item.attributes != e.attributes:
            item = apply("profile", item, replace(item, attributes=e.attributes))
        for group in sorted(wanted - item.groups):
            item = apply("add_" + group.hex, item, replace(item, groups=item.groups | {group}))
        if e.action in ("join", "rehire") and not initialized:
            item = apply("require_change", item, replace(item, must_change=True))
        if active and not item.enabled:
            if self._differences(e, replace(item, enabled=True)):
                raise Review()
            item = apply("enable", item, replace(item, enabled=True))
        self._check(e)
        if self._differences(e, self._read(e, guid)):
            raise Review()
        return "succeeded", e.action == "retire"

    def confirm_receipt(self, e: Event):
        """Explicit lab review after a lost reply. Never replay an uncertain external write."""
        store = self.journal
        e.validate(self.policy)
        self._check(e)
        with store.tx() as db:
            row = db.execute("SELECT * FROM work WHERE job=?", (e.key,)).fetchone()
            digest = fingerprint(e)
            if (not row or row["status"] != "manual_review" or not row["pending"]
                    or row["digest"] != digest or store.person(db, e.user)["digest"] != digest):
                raise Review()
            step = row["pending"]
            receipt = self.directory.receipts.get((e.key, step))
            if not receipt or receipt[0] != digest:
                raise Review()
            img = receipt[1]
            if self._read(e, img.guid) != img:
                raise Review()
            if step == "create_disabled":
                if img.enabled or img.ou != e.target(self.policy)[0] or img.attributes != e.attributes:
                    raise Review()
                db.execute("INSERT INTO identity_map(owner,guid) VALUES(?,?)", (row["owner"], str(img.guid)))
            elif store.mapping(db, e) != str(img.guid):
                raise Review()
            db.execute("""UPDATE work SET pending=NULL,status='retry_wait',until=0,
                initialized=? WHERE job=?""", (int(step == "require_change" or row["initialized"]), e.key))
            store.record(db, e.key, "receipt_confirmed")
            store.record(db, e.key, "done_" + step)

    def _differences(self, e, item):
        target, wanted = e.target(self.policy)
        checks = {"ou": item.ou != target,
                  "managed_groups": item.groups & managed(self.policy) != wanted,
                  "attributes": item.attributes != e.attributes,
                  "enabled": item.enabled != (STATES[e.action] == "active")}
        return {key for key, mismatch in checks.items() if mismatch}

    def inspect(self, e: Event):
        """Read HR and directory state only. Report fixed reason codes, never copy back."""
        e.validate(self.policy)
        self._check(e)
        with self.journal.tx() as db:
            guid = self.journal.mapping(db, e)
        if not guid:
            return {"unlinked"}
        try:
            return self._differences(e, self._read(e, UUID(guid)))
        except Review:
            return {"identity_or_scope"}

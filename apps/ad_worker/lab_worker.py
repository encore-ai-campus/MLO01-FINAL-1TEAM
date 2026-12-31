"""Offline rehearsal only. This module has no LDAP client, endpoint or credential path."""
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from .journal import fingerprint
from .lab_policy import Event, STATES, managed
from .lab_roster import AuditUnavailable, Roster
from .lab_hire import RegisteredHire, check_leader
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
        self.reject_step = None
        self.refusals = {}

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
        if self.reject_step == step and step.startswith(("remove_", "add_")):
            self.refusals[key] = fingerprint(event), before
            raise PermissionError("synthetic directory rejected membership change")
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

    def run_job(self, key):
        try:
            event = self.journal.load_event(key)
        except ValueError:
            return "invalid_approval"
        return self.process(event)

    def process(self, decision):
        if type(decision) not in (Event, RegisteredHire):
            raise TypeError("lab event required")
        decision.validate(self.policy)
        if not self.journal.current(decision):
            return "not_current"
        if STATES[decision.action] == "active":
            if decision.hire_date > self.journal.today():
                return "waiting_hire_date"
            with self.journal.tx() as db:
                if self.journal.security(db, decision.user)[0]:
                    return "waiting_unlock"
        try:
            return super().process(decision)
        except AuditUnavailable:
            # Keep the durable intent and the lease. Never assume the write was undone.
            return "audit_unavailable"

    def _check(self, e):
        if not self.journal.current(e):
            raise Review()
        if self.directory.offline:
            raise ConnectionError()

    def _check_hire(self, db, e):
        if type(e) is not RegisteredHire:
            return
        leader = check_leader(self.journal, db, e)
        item = self._read(leader, e.manager_guid)
        if not item.enabled or self._differences(leader, item):
            raise Review()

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
            # Serialize only the in-memory fixture with the last HR check.
            # Production LDAP cannot share this transaction.
            with store.tx() as db:
                store._current(db, e.key, token)
                if store.person(db, e.user)["digest"] != fingerprint(e) or store.hold(db, e.user):
                    raise Review()
                if active and store.security(db, e.user)[0]:
                    raise Review()
                self._check_hire(db, e)
                fixture.apply(e, step, before, after)
            if self._read(e, after.guid) != after:
                raise Review()
            store.complete(e.key, token, step, after.guid if step == "create_disabled" else None)
            return after

        if type(e) is RegisteredHire:
            with store.tx() as db:
                self._check_hire(db, e)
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

    def confirm_refusal(self, e: Event):
        """Operator confirms a definite, unchanged group refusal. A timeout is not proof."""
        store = self.journal
        e.validate(self.policy)
        self._check(e)
        with store.tx() as db:
            row = db.execute("SELECT * FROM work WHERE job=?", (e.key,)).fetchone()
            if not row or row["status"] != "manual_review" or not row["pending"]:
                raise Review()
            step = row["pending"]
            key = e.key, step
            refusal = self.directory.refusals.get(key)
            if (not step.startswith(("remove_", "add_")) or not refusal
                    or key in self.directory.receipts or step == self.directory.reject_step
                    or row["digest"] != fingerprint(e) or refusal[0] != row["digest"]
                    or store.person(db, e.user)["digest"] != row["digest"] or store.hold(db, e.user)
                    or store.mapping(db, e) != str(refusal[1].guid)
                    or self._read(e, refusal[1].guid) != refusal[1] or refusal[1].enabled):
                raise Review()
            store.record(db, e.key, "confirmed_no_write_" + step)
            db.execute("UPDATE work SET pending=NULL,status='retry_wait',until=0 WHERE job=?", (e.key,))
        self.directory.refusals.pop(key, None)

    def confirm_receipt(self, e: Event):
        """Explicit lab review after a lost reply. Never replay an uncertain external write."""
        store = self.journal
        e.validate(self.policy)
        self._check(e)
        with store.tx() as db:
            row = db.execute("SELECT * FROM work WHERE job=?", (e.key,)).fetchone()
            digest = fingerprint(e)
            if (not row or row["status"] != "manual_review" or not row["pending"]
                    or row["digest"] != digest or store.person(db, e.user)["digest"] != digest
                    or store.hold(db, e.user)):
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

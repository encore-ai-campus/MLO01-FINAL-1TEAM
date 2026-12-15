"""One approved decision per invocation. The isolated queue supplies a live approval guard."""
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID
import sqlite3
import ssl

from .journal import Journal, Stale
from .policy import Company, Decision


@dataclass(frozen=True)
class Entry:
    guid: UUID
    company: UUID
    user: UUID
    login: str
    employee: str
    ou: UUID
    groups: frozenset[UUID]
    enabled: bool
    must_change: bool
    managed_ordinary_user: bool


class Directory(Protocol):
    """Implementations must check target GUIDs, deny privileged paths and verify readback."""
    def current(self, decision: Decision) -> bool: ...
    def ready(self, decision: Decision) -> bool: ...
    def identifiers_free(self, decision: Decision, upn: str) -> bool: ...
    def create_disabled(self, decision: Decision, ou: UUID, upn: str) -> UUID: ...
    def read(self, guid: UUID) -> Entry: ...
    def enabled(self, guid: UUID, value: bool) -> None: ...
    def membership(self, guid: UUID, group: UUID, add: bool) -> None: ...
    def initialize_and_require_change(self, guid: UUID) -> None: ...


class Review(Exception):
    pass


class Worker:
    def __init__(self, policy: Company, directory: Directory, journal: Journal, *, guard=None):
        self.policy, self.directory, self.journal = policy, directory, journal
        self.guard = guard

    def process(self, decision: Decision) -> str:
        decision.validate(self.policy)
        status, token = self.journal.claim(decision)
        if not token:
            return status
        try:
            try:
                result, reserve = self._reconcile(decision, token)
            except (Review, ValueError, ssl.SSLError, PermissionError, sqlite3.IntegrityError):
                result, reserve = "manual_review", None
            except (TimeoutError, ConnectionError):
                # Unconfirmed writes are converted to manual review by finish().
                result, reserve = "retry_wait", None
            return self.journal.finish(decision.key, token, result, reserve=reserve)
        except Stale:
            return "lease_lost"

    def _reconcile(self, d, token):
        store, policy, port = self.journal, self.policy, self.directory
        ou, group = policy.route(d.department)
        managed = {target for _, _, target in policy.routes}
        permitted = {branch for _, branch, _ in policy.routes} | {policy.retired}

        def check():
            if (self.guard is not None and self.guard(d) is not True) or port.current(d) is not True:
                raise Review

        def mutate(step, op, *args):
            check()
            store.intent(d.key, token, step)
            receipt = op(*args)
            store.complete(d.key, token, step, receipt)

        check()
        guid, reserved, initialized = store.snapshot(d.key, token)
        if not guid:
            upn = d.login + "@" + policy.suffix
            if d.action != "join":
                raise Review
            if getattr(port, "verified_disabled", None) is not None:
                receipt = port.verified_disabled(d, ou, upn)
                check()
                store.intent(d.key, token, "link_disabled")
                store.complete(d.key, token, "link_disabled", receipt)
            else:
                if port.identifiers_free(d, upn) is not True:
                    raise Review
                mutate("create_disabled", port.create_disabled, d, ou, upn)
            guid, reserved, initialized = store.snapshot(d.key, token)
        elif d.action == "join" and not any(store.completed(d.key, token, step)
                                           for step in ("create_disabled", "link_disabled")):
            raise Review

        def read():
            entry = port.read(guid)
            if (entry.managed_ordinary_user is not True or entry.guid != guid
                    or entry.company != policy.key or entry.user != d.user or entry.ou not in permitted
                    or entry.login != d.login or entry.employee != d.employee):
                raise Review
            return entry

        obj = read()
        retire = d.action == "retire"
        if reserved and d.action not in ("retire", "rehire", "disable"):
            raise Review
        if d.action == "rehire" and not reserved:
            raise Review
        if d.action == "join" and obj.ou != ou:
            raise Review
        # A completed enable is never permission to undo a subsequent admin disable.
        already_enabled = store.completed(d.key, token, "enable")
        if already_enabled and (not obj.enabled or obj.ou != ou or obj.groups & managed != {group}):
            raise Review
        if d.action in ("join", "rehire") and obj.enabled and not already_enabled:
            raise Review
        if d.action == "change":
            if not obj.enabled and not store.completed(d.key, token, "disable"):
                raise Review
            if obj.ou == ou and obj.groups & managed == {group} and obj.enabled:
                return "succeeded", None
        if d.action in ("disable", "retire", "change", "rehire") and obj.enabled:
            if d.action == "rehire" and not initialized:
                raise Review
            if d.action != "rehire":
                mutate("disable", port.enabled, guid, False)
                if read().enabled:
                    raise Review
        if d.action == "disable":
            return "succeeded", None

        target = policy.retired if retire else ou
        stale = (obj.groups & managed) - ({group} if not retire and obj.ou == target else set())
        for old in sorted(stale):
            if old in read().groups:
                mutate("remove_group", port.membership, guid, old, False)
        obj = read()
        if obj.groups & stale:
            raise Review
        # Moving an object can require delete rights. The worker does not have them.
        if obj.ou != target:
            if obj.enabled:
                raise Review
            return "awaiting_move", True if retire else None
        if retire:
            if obj.enabled or obj.groups & managed:
                raise Review
            return "succeeded", True

        if obj.enabled and not initialized and d.action in ("join", "rehire"):
            raise Review
        if group not in obj.groups:
            mutate("add_group", port.membership, guid, group, True)
        if d.action in ("join", "rehire") and not initialized:
            mutate("require_change", port.initialize_and_require_change, guid)
        obj = read()
        if (obj.groups & managed != {group} or obj.ou != target
                or (d.action in ("join", "rehire") and obj.must_change is not True)):
            raise Review
        if not obj.enabled:
            if already_enabled or port.ready(d) is not True:
                raise Review
            mutate("enable", port.enabled, guid, True)
        final = read()
        check()
        if (not final.enabled or final.ou != target or final.groups & managed != {group}
                or (d.action in ("join", "rehire") and final.must_change is not True)):
            raise Review
        return "succeeded", False

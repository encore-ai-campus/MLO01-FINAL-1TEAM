"""One approved identity. Only the in-memory fixture can be mutated by this runner."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from uuid import UUID

from .lab_policy import installation
from .pilot_ldap import Scope, require
from .policy import Decision
from .worker import Entry


@dataclass(frozen=True)
class Target:
    """Server-side inventory, independent of the incoming job and the login form."""
    scope: Scope
    user: UUID
    guid: UUID
    login: str
    employee: str
    department: str
    ou: UUID
    group: UUID

    def check(self, d):
        require(type(d) is Decision)
        self.scope.subject(d)
        require(self.user == d.user and self.login == d.login and self.employee == d.employee)
        require(self.department == d.department and
                self.scope.policy.route(d.department) == (self.ou, self.group))
        ids = [self.scope.anchor, self.guid, self.scope.policy.retired]
        ids.extend(key for _, ou, group in self.scope.policy.routes for key in (ou, group))
        require(all(type(key) is UUID and key.int for key in ids) and len(set(ids)) == len(ids))


class OneFixture:
    """Pre-existing disabled subject only. No create, move, delete, secret or ACL interface."""
    def __init__(self, target: Target, original: Entry):
        policy = target.scope.policy
        require(policy == installation(policy.key))
        require(type(original) is Entry and original == Entry(
            target.guid, policy.key, target.user, target.login, target.employee,
            target.ou, frozenset(), False, original.must_change, True))
        require(type(original.groups) is frozenset and type(original.must_change) is bool
                and original.enabled is False and original.managed_ordinary_user is True)
        self.target = target
        self.original = self.item = original
        self.history = []
        self.closed = False

    def current(self, d):
        self.target.check(d)
        return not self.closed and d.action in ('join', 'disable')

    def ready(self, d):
        return self.current(d) and d.action == 'join'

    def read(self, guid):
        require(not self.closed and self.item.guid == guid == self.target.guid)
        return self.item

    def verified_disabled(self, decision, ou, upn):
        require(self.ready(decision) and self.item == self.original and ou == self.target.ou)
        require(upn == self.target.login + '@' + self.target.scope.policy.suffix)
        return self.target.guid

    def membership(self, guid, group, add):
        item = self.read(guid)
        require(not item.enabled and group == self.target.group and add is True)
        self.item = replace(item, groups=frozenset({group}))
        self.history.append('group')

    def initialize_and_require_change(self, guid):
        item = self.read(guid)
        require(not item.enabled)
        self.item = replace(item, must_change=True)
        self.history.append('require_change')

    def enabled(self, guid, value):
        item = self.read(guid)
        require(type(value) is bool and (not value or
                (item.groups == {self.target.group} and item.must_change)))
        self.item = replace(item, enabled=value)
        self.history.append('enable' if value else 'disable')

    def restore(self):
        # Model only. Never claim that a password can be rolled back by restoring flags.
        require(self.item.guid == self.original.guid and self.item.user == self.original.user)
        self.item = replace(self.item, enabled=False)
        self.closed = True
        require(self.item == replace(self.original, enabled=self.item.enabled,
                                     groups=self.item.groups, must_change=self.item.must_change))
        require(self.item.groups <= {self.target.group})
        if not self.history or self.history[-1] != 'restored':
            self.item = replace(self.item, groups=self.original.groups,
                                must_change=self.original.must_change)
            self.history.append('restored')
        require(self.item == self.original)


def run_one(queue, fixture, decision):
    """No batch selector. The queue atomically checks the DB snapshot before dispatch."""
    require(type(fixture) is OneFixture and queue.company == fixture.target.scope.policy)
    require(fixture.current(decision))
    return queue.run(decision.key, fixture, expected=decision)


@contextmanager
def rehearsal(queue, target, original, decision):
    """New isolated fixture per exercise. Never resume a closed pilot as an active account."""
    target.check(decision)
    fixture = OneFixture(target, original)
    try:
        status = run_one(queue, fixture, decision)
        yield status, fixture
    finally:
        fixture.restore()

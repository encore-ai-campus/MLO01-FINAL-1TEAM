"""Server-side AD pilot adapter. Receives one DB snapshot, never issues a cookie."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from uuid import UUID
import re

from .app_contract import login_response
from .lab_access import Outcome
from .pilot_ldap import BindDenied, PilotDirectory, attrs, bind, guid, require
from .policy import Access, Decision, access_gate
from .single import Target
from .transport import check_role_mount
from .worker import Review


@dataclass(frozen=True)
class Snapshot:
    decision: Decision
    mapped_guid: UUID
    approved: bool
    active: bool
    ready: bool
    starts: date
    ends: date | None
    epoch: int


@dataclass(frozen=True)
class Endpoint:
    host: str
    bundle: str
    bundle_sha256: str
    leaf_sha256: str
    auth_login: str
    worker_login: str

    @contextmanager
    def connection(self, principal, secret):
        require(type(secret) is str and bool(secret) and "\x00" not in secret)
        conn = bind(self.host, self.bundle, self.bundle_sha256,
                    self.leaf_sha256, principal, secret)
        try:
            yield conn
        finally:
            conn.unbind()


def _account(conn, target, d):
    directory = PilotDirectory(conn, target.scope, d)
    directory._check(target.scope.group(target.group), target.group, "group")
    dn, ou, row, groups = directory._identity(target.guid)
    require(ou == target.ou and groups == {target.group})
    require(row.get("department") == [target.department.encode()])
    require(row.get("useraccountcontrol") == [b"512"])
    require(len(row.get("pwdlastset", ())) == 1 and int(row["pwdlastset"][0]) > 0)
    return dn


def authenticate(target: Target, endpoint: Endpoint, load_snapshot, login, password, today):
    """Trusted APP loads by company and internal UUID. Return eligibility, never a session.

    The caller must recheck revision, access and epoch in the session transaction.
    Never dispatch LOCAL from here, even if configuration, trust or transport fails.
    """
    try:
        policy = target.scope.policy
        if policy.mode != 'ad' or policy.pilot is not True:
            return Outcome(403, 'deny')
        if (type(login) is not str or login != target.login or type(password) is not str
                or not password or "\x00" in password):
            return Outcome(401, 'deny')
        record = load_snapshot(policy.key, target.user)
        if type(record) is not Snapshot:
            return Outcome(403, 'deny')
        d = record.decision
        target.check(d)
        if (record.mapped_guid != target.guid or d.action not in ('join', 'change', 'rehire')
                or type(record.epoch) is not int
                or record.epoch < 0 or type(today) is not date or type(record.starts) is not date
                or (record.ends is not None and type(record.ends) is not date)
                or record.approved is not True or record.active is not True or record.ready is not True
                or today < record.starts or (record.ends is not None and today >= record.ends)):
            return Outcome(403, 'deny')
        names = (endpoint.auth_login, endpoint.worker_login, target.login)
        if (not all(re.fullmatch('[a-z0-9][a-z0-9_-]{0,19}', n) for n in names)
                or len(set(names)) != 3
                or not endpoint.host.endswith('.' + policy.suffix)
                or not re.fullmatch(r'[a-z0-9-]+', endpoint.host[:-(len(policy.suffix)+1)])
                or not all(re.fullmatch('[a-f0-9]{64}', pin) for pin in
                           (endpoint.bundle_sha256, endpoint.leaf_sha256))):
            return Outcome(503, 'unavailable')
        # Only the auth projection is legal. The provisioning identity is never a fallback.
        path = check_role_mount('auth')
        principal = endpoint.auth_login + '@' + policy.suffix
        with endpoint.connection(principal, path.read_text(encoding='utf-8')) as lookup:
            dn = _account(lookup, target, d)
            try:
                with endpoint.connection(dn, password) as user:
                    row = attrs(user, dn, ('objectGUID',))
                    require(len(row.get('objectguid', ())) == 1 and guid(row) == target.guid)
            except BindDenied:
                return Outcome(401, 'deny')
            require(_account(lookup, target, d) == dn)
        if load_snapshot(policy.key, target.user) != record:
            return Outcome(403, 'deny')
        state = Access(policy.key, 'ad', record.mapped_guid, guid(row), True, record.approved,
                       record.active, True, record.ready, False, record.starts, record.ends)
        gate = access_gate(policy, state, today)
        if gate == 'continue_existing_auth_context':
            return Outcome(200, gate, record.epoch)
        return Outcome(403, 'deny')
    except BindDenied:
        # Lookup identity failure is a service fault.
        return Outcome(503, 'unavailable')
    except Review:
        return Outcome(403, 'deny')
    except Exception:
        # LDAP libraries can embed sensitive bind and server diagnostics in exceptions.
        return Outcome(503, 'unavailable')


def login_candidate(*args, **kwargs):
    return login_response('ad', authenticate(*args, **kwargs))

"""Optional LDAP adapter for a closed, synthetic pilot inventory. No generic DN writes."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import secrets
import ssl
from uuid import UUID

from .policy import Company, Decision
from .worker import Entry, Review
from .transport import context


def require(test):
    if not test:
        raise Review()


class BindDenied(Review):
    """Directory rejected credentials. Never propagate diagnostic details."""


def verified_server(host, bundle, digest, leaf):
    """Same TLS path for credential-free preflight and the actual pilot bind."""
    import ldap3 as l
    require(re.fullmatch(r"[A-Za-z0-9.-]+", host))
    tls = context(Path(bundle), digest)
    tls.verify_flags |= ssl.VERIFY_X509_STRICT

    class Verified(l.Tls):
        def wrap_socket(self, connection, do_handshake=False):
            require(connection.server.host == host and connection.server.port == 636)
            wrapped = tls.wrap_socket(connection.socket, server_hostname=host)
            if hashlib.sha256(wrapped.getpeercert(binary_form=True)).hexdigest() != leaf:
                wrapped.close()
                raise ssl.SSLCertVerificationError("unexpected directory certificate")
            connection.socket = wrapped

    return l.Server(host, port=636, use_ssl=True, tls=Verified(validate=ssl.CERT_REQUIRED),
                    connect_timeout=8, get_info=l.NONE)


def bind(host, bundle, digest, leaf, principal, password):
    """Only used with a role-specific secret, never attached to a decision or journal."""
    import ldap3 as l
    require(password and principal)
    server = verified_server(host, bundle, digest, leaf)
    c = l.Connection(server, user=principal, password=password, authentication=l.SIMPLE,
                     auto_referrals=False, check_names=False, receive_timeout=10,
                     auto_range=False, raise_exceptions=False)
    try:
        ok = c.bind()
        if not ok and (c.result or {}).get("result") == 49:
            raise BindDenied()
        require(ok and c.bound and isinstance(c.socket, ssl.SSLSocket))
        return c
    except Exception:
        c.unbind()
        raise
    finally:
        c.password = None


def attrs(c, dn, names):
    import ldap3 as l
    require(c.search(dn, "(objectClass=*)", search_scope=l.BASE, attributes=list(names),
                     size_limit=1, time_limit=6))
    require(c.result["result"] == 0 and len(c.response) == 1 and
            c.response[0]["dn"].casefold() == dn.casefold())
    return {k.lower(): v for k, v in c.response[0]["raw_attributes"].items()}


def one(row, key, default=None):
    values = row.get(key.lower(), [])
    if not values and default is not None:
        return default
    require(len(values) == 1)
    return values[0].decode("utf-8")


def guid(row):
    return UUID(bytes_le=row["objectguid"][0])


@dataclass(frozen=True)
class Scope:
    policy: Company
    root: str
    anchor: UUID
    prefix: str

    def __post_init__(self):
        require(self.policy.mode == "ad" and self.policy.pilot is True and self.anchor.int)
        require(re.fullmatch(r"p3t[0-9]{6}x", self.prefix))
        prefix = r"OU=ProvisioningTest,OU=[a-zA-Z0-9_-]+,"
        require(re.fullmatch(prefix + re.escape(self.base), self.root, re.I))

    @property
    def base(self):
        return ",".join("DC=" + x for x in self.policy.suffix.split("."))

    def subject(self, d):
        d.validate(self.policy)
        require(re.fullmatch(self.prefix + r"(?:0[1-9]|1[01])", d.login))
        require(d.employee == d.login.upper())

    def ou(self, key):
        if key == self.policy.retired:
            return "OU=Retired," + self.root
        for code, target, _ in self.policy.routes:
            if key == target:
                return "OU=" + code + ",OU=Users," + self.root
        raise Review()

    def group(self, key):
        for code, _, target in self.policy.routes:
            if key == target:
                return "CN=P3_GRP_" + code + ",OU=DepartmentGroups," + self.root
        raise Review()


class PilotDirectory:
    """A single DB identity and approval revision. Moving and deleting are deliberately absent."""
    def __init__(self, connection, scope, decision, permitted_to_enable=False, *, expected_disabled=None):
        scope.subject(decision)
        self.c, self.scope, self.d = connection, scope, decision
        self.enable_gate = permitted_to_enable
        self.policy = scope.policy
        self.expected_disabled = expected_disabled

    def _check(self, dn, expected, kind):
        row = attrs(self.c, dn, ("objectGUID", "objectClass", "adminCount", "memberOf", "groupType"))
        require(guid(row) == expected and kind.encode() in row["objectclass"])
        require(one(row, "adminCount", "0") != "1")
        if kind == "group":
            require(not row.get("memberof") and int(one(row, "groupType")) == -2147483646)

    def current(self, d):
        require(self.d == d)
        self._check(self.scope.root, self.scope.anchor, "organizationalUnit")
        return True

    def ready(self, d):
        return self.enable_gate is True and self.current(d)

    def _matches(self, d, upn):
        import ldap3 as l
        from ldap3.protocol.controls import build_control
        self.current(d)
        require(upn == d.login + "@" + self.policy.suffix)
        query = f"(|(sAMAccountName={d.login})(employeeID={d.employee})(userPrincipalName={upn}))"
        # Domain scope is critical. Do not follow or silently discard referrals.
        domain = build_control("1.2.840.113556.1.4.1339", True, None)
        self.c.search(self.scope.base, query, l.SUBTREE, attributes=["objectGUID"], size_limit=2,
                      time_limit=5, controls=[domain])
        require(self.c.result["result"] == 0 and all(r["type"] == "searchResEntry" for r in self.c.response))
        return [guid({k.lower(): v for k, v in r["raw_attributes"].items()}) for r in self.c.response]

    def identifiers_free(self, d, upn):
        return not self._matches(d, upn)

    def create_disabled(self, decision, ou, upn):
        # Creating a directory child can give the creator implicit control over its DACL.
        raise Review()

    def verified_disabled(self, decision, ou, upn):
        """Match a separately approved creation receipt. Never attach by login alone."""
        key = self.expected_disabled
        require(isinstance(key, UUID) and key.int and decision.action == "join")
        require(self._matches(decision, upn) == [key])
        obj = self.read(key)
        require(obj.ou == ou and not obj.enabled and not obj.groups)
        return key

    def _identity(self, key):
        import ldap3 as l
        self.current(self.d)
        value = "".join("\\%02x" % b for b in key.bytes_le)
        require(self.c.search(self.scope.root, f"(&(objectClass=user)(objectGUID={value}))", l.SUBTREE,
                              attributes=["objectGUID"], size_limit=1, time_limit=5))
        require(self.c.result["result"] == 0 and len(self.c.response) == 1)
        dn = self.c.response[0]["dn"]
        candidates = [self.policy.retired] + [ou for _, ou, _ in self.policy.routes]
        found = [ou for ou in candidates if dn.lower() ==
                 ("CN=" + self.d.login + "," + self.scope.ou(ou)).lower()]
        require(len(found) == 1)
        ou = found[0]
        self._check(self.scope.ou(ou), ou, "organizationalUnit")
        row = attrs(self.c, dn, ("objectGUID", "objectClass", "sAMAccountName", "userPrincipalName",
                                "employeeID", "adminCount", "primaryGroupID", "memberOf", "userAccountControl",
                                "pwdLastSet", "sIDHistory", "servicePrincipalName", "accountExpires",
                                "sDRightsEffective", "department"))
        require(guid(row) == key and row["objectclass"][-1] == b"user")
        require(one(row, "sAMAccountName") == self.d.login and one(row, "employeeID") == self.d.employee)
        require(one(row, "userPrincipalName").lower() == self.d.login + "@" + self.policy.suffix)
        require(one(row, "adminCount", "0") != "1" and one(row, "primaryGroupID") == "513")
        require(not row.get("sidhistory") and not row.get("serviceprincipalname"))
        require(int(one(row, "sDRightsEffective")) == 0)
        require(int(one(row, "userAccountControl")) in (512, 514))
        expiry = int(one(row, "accountExpires")) / 10_000_000 - 11644473600
        require(0 < expiry - datetime.now(timezone.utc).timestamp() <= 3600)
        group_map = {self.scope.group(g).lower(): g for _, _, g in self.policy.routes}
        memberships = {dn.decode().lower() for dn in row.get("memberof", [])}
        require(memberships <= group_map.keys())
        return dn, ou, row, frozenset(group_map[g] for g in memberships)

    def read(self, key):
        _, ou, row, groups = self._identity(key)
        return Entry(key, self.d.company, self.d.user, self.d.login, self.d.employee, ou, groups,
                     one(row, "userAccountControl") == "512", one(row, "pwdLastSet") == "0", True)

    def _replace(self, key, name, value):
        import ldap3 as l
        dn, ou, row, _ = self._identity(key)
        require(ou != self.policy.retired)
        if name == "userAccountControl":
            require(value in ("512", "514"))
            if value == "512":
                require(self.ready(self.d) and ou == self.policy.route(self.d.department)[0])
        elif name == "pwdLastSet":
            require(value == "0" and one(row, "userAccountControl") == "514")
        elif name == "department":
            require(value == self.d.department and ou == self.policy.route(value)[0])
        else:
            raise Review()
        require(self.c.modify(dn, {name: [(l.MODIFY_REPLACE, [value])]}))

    def enabled(self, key, value):
        self._replace(key, "userAccountControl", "512" if value else "514")

    def update_department(self, key):
        if one(self._identity(key)[2], "department", "") != self.d.department:
            self._replace(key, "department", self.d.department)
        require(one(self._identity(key)[2], "department") == self.d.department)

    def membership(self, key, group, add):
        import ldap3 as l
        target = self.scope.group(group)
        self._check(target, group, "group")
        dn, ou, row, groups = self._identity(key)
        require(one(row, "userAccountControl") == "514")
        if add:
            require((ou, group) == self.policy.route(self.d.department) and not groups)
        else:
            require(group in groups)
        op = l.MODIFY_ADD if add else l.MODIFY_DELETE
        require(self.c.modify(target, {"member": [(op, [dn])]}))

    def initialize_and_require_change(self, key):
        dn, ou, row, _ = self._identity(key)
        require(self.d.action in ("join", "rehire") and one(row, "userAccountControl") == "514")
        require(ou == self.policy.route(self.d.department)[0])
        # Synthetic accounts only. No password delivery or storage.
        require(self.c.extend.microsoft.modify_password(dn, secrets.token_urlsafe(34) + "!aA9"))
        self._replace(key, "pwdLastSet", "0")

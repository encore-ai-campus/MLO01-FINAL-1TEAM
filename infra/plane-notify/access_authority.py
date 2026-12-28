"""Local ACL v1 candidate. Import-only, caller supplies authoritative data and a local socket.
No HTTP client, provisioning, cache, background worker or permissive default.
"""
from dataclasses import dataclass
import json
import math
import os
import re
import socket
import struct
import time
from uuid import UUID


KEYS = {"v", "workspace", "project", "item", "kind", "event", "channel", "audience", "recipients"}
CAP = 8192


def valid_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value and UUID(value).int != 0
    except ValueError:
        return False


def snow(value):
    return isinstance(value, str) and bool(re.fullmatch("[1-9][0-9]{16,19}", value))


def valid_scope(q):
    if (type(q) is not dict or set(q) != KEYS or type(q["v"]) is not int or q["v"] != 1
            or not all(valid_uuid(q[k]) for k in ("workspace","project","item","event"))
            or q["kind"] not in ("assignment","ticket","comment")
            or (q["kind"] == "ticket" and q["item"] != q["event"])
            or not snow(q["channel"]) or type(q["recipients"]) is not dict):
        return False
    r = q["recipients"]
    if q["audience"] == "archive":
        return not r
    return (q["audience"] == "personal" and len(r) == 1
            and all(valid_uuid(p) and snow(d) for p, d in r.items()))


@dataclass(frozen=True)
class Member:
    discord: str
    roles: frozenset
    admin_or_owner: bool = False


@dataclass(frozen=True)
class Channel:
    # Only ordinary guild text channels. Complete member inventory includes bots and administrators.
    members: tuple
    base_view_roles: frozenset   # includes 'everyone' when base VIEW_CHANNEL is set
    everyone: int               # -1 deny, 0 inherit, 1 allow
    role_overrides: dict
    user_overrides: dict
    complete: bool = False


def viewers(ch):
    if (not isinstance(ch, Channel) or ch.complete is not True or not ch.members
            or not all(type(x) is int and x in (-1,0,1)
                       for x in (ch.everyone,*ch.role_overrides.values(),*ch.user_overrides.values()))
            or "everyone" in ch.role_overrides):
        raise ValueError("incomplete channel")
    seen, result = set(), set()
    for m in ch.members:
        if (not snow(m.discord) or m.discord in seen or type(m.admin_or_owner) is not bool
                or type(m.roles) is not frozenset or "everyone" in m.roles):
            raise ValueError("incomplete member")
        seen.add(m.discord)
        base = bool((m.roles | {"everyone"}) & ch.base_view_roles)
        access = ch.everyone or (1 if base else -1)
        overrides = {ch.role_overrides.get(role,0) for role in m.roles}
        if 1 in overrides:
            access = 1
        elif -1 in overrides:
            access = -1
        access = ch.user_overrides.get(m.discord,0) or access
        if m.admin_or_owner or access == 1:
            result.add(m.discord)
    if set(ch.user_overrides) - seen:
        raise ValueError("unknown override")
    return result


@dataclass(frozen=True)
class Evidence:
    # Trusted provider must bind every fact to this exact scope, never copy grants from the request.
    workspace: str
    project: str
    item: str
    kind: str
    event: str
    channel: str
    audience: str
    inventory: Channel
    mapping: dict                 # Discord user -> Plane user
    active: frozenset
    readers: frozenset            # effective per-item AND event read access
    owners: frozenset
    registered: tuple             # (Plane ID, Discord ID) for this physical channel or () for archive
    revision_time: float          # monotonic collection timestamp on this host
    item_public: bool = False
    event_public: bool = False
    complete: bool = False
    actor: str = ""
    mentions: frozenset = frozenset()  # confirmed original and still present


def decide(q, provider, now=time.monotonic):
    """Read on every request. A negative result never discloses which user lacks access."""
    try:
        if not valid_scope(q):
            return False
        x = provider(dict(q, recipients=dict(q["recipients"])))
        if not isinstance(x,Evidence) or x.complete is not True:
            return False
        age = now() - x.revision_time
        if (type(x.revision_time) not in (int,float) or not math.isfinite(age) or not 0 <= age <= 2 or x.item_public is not True
                or x.event_public is not True or any(q[k] != getattr(x,k) for k in KEYS-{"v","recipients"})
                or any(type(s) is not frozenset for s in (x.active,x.readers,x.owners,x.mentions))
                or type(x.mapping) is not dict or len(set(x.mapping.values())) != len(x.mapping)):
            return False
        visible = viewers(x.inventory)
        if not visible or any(not valid_uuid(x.mapping.get(uid)) or x.mapping[uid] not in x.active
                              or x.mapping[uid] not in x.readers for uid in visible):
            return False
        if q["audience"] == "archive":
            return x.registered == ()
        (pid,uid), = q["recipients"].items()
        if (x.registered != (pid,uid) or uid not in visible or x.mapping.get(uid) != pid):
            return False
        if q["kind"] == "comment":
            return valid_uuid(x.actor) and x.actor != pid and pid in (x.owners | x.mentions)
        return pid in x.owners
    except Exception:
        return False


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate keys")
    return obj


def handle(conn, provider, trusted_uid):
    """Serve a single bounded v1 request. Caller closes the connection after return."""
    conn.settimeout(0.8)
    try:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if type(trusted_uid) is not int or uid != trusted_uid:
            return
        with conn.makefile("rb") as stream:
            line = stream.readline(CAP+1)
        if not line.endswith(b"\n") or len(line)>CAP:
            return
        q = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
        if not valid_scope(q):
            return
        try:
            proof = provider(dict(q,recipients=dict(q["recipients"])))
            allowed = decide(q,lambda _: proof)
            reply = (dict(scope=q, all_viewers_can_read=True, not_private=True, mapping_verified=True,
                          valid_until=proof.revision_time+2) if allowed else {})
        except (TimeoutError,ConnectionError,FileNotFoundError):
            reply = dict(scope=q,pending=True)
        except Exception:
            reply = {}
        data = json.dumps(reply,separators=(",",":")).encode()+b"\n"
        conn.sendall(data if len(data)<=CAP else b"{}\n")
    except (OSError,ValueError,TypeError,RecursionError):
        return


def serve_once(listener, provider, trusted_uid):
    if listener.family != socket.AF_UNIX:
        raise ValueError("local socket required")
    conn,_ = listener.accept()
    with conn:
        handle(conn,provider,trusted_uid)


def ask(path, scope, *, server_uid=0):
    """Used by isolated tests and the Notice adapter. Production requires the default UID 0."""
    if not valid_scope(scope):
        return False
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(os.fspath(path))
            if struct.unpack("3i",client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1] != server_uid:
                return False
            client.sendall(json.dumps(scope).encode()+b"\n")
            with client.makefile("rb") as stream:
                line = stream.readline(CAP+1)
            if len(line)>CAP or not line.endswith(b"\n"):
                return False
            r = json.loads(line.decode("utf8"), object_pairs_hook=unique)
            return (type(r) is dict and valid_scope(r.get("scope")) and r["scope"] == scope
                    and 0 < r["valid_until"]-time.monotonic() <= 2
                    and all(r.get(k) is True for k in ("mapping_verified","not_private","all_viewers_can_read")))
    except (OSError,ValueError,TypeError,KeyError,RecursionError):
        return False

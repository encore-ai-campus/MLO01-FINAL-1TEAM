"""One-shot bridge for approved read APIs. No polling, credential discovery or message transport."""
import fcntl
import http.client
import json
import os
import re
import secrets
import stat
from urllib.parse import urlencode, urlsplit

import access_authority as acl
import access_provider as provider
from access_provider import require
from access_worker import MAX_SIZE, ROOT


def readers(plane_origin, bot_header, personal_headers, connection=http.client.HTTPSConnection):
    """Inject already approved, identity-bound headers. Never reuse the owner's key for another user."""
    target = urlsplit(plane_origin)
    require(target.scheme == "https" and not target.username and not target.password
            and target.hostname and not (target.path or target.query or target.fragment)
            and re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", plane_origin))

    def get(host, port, path, headers):
        require(type(headers) is dict and len(headers) == 1
                and set(headers) <= {"Authorization", "X-API-Key"}
                and all(isinstance(v, str) and v.strip() and "\n" not in v and "\r" not in v
                        for v in headers.values()))
        client = connection(host, port=port, timeout=0.7)
        try:
            client.request("GET", path, headers={**headers, "Accept":"application/json"})
            reply = client.getresponse()
            require(reply.status == 200)
            body = reply.read(4 * 1024 * 1024 + 1)
            require(len(body) <= 4 * 1024 * 1024)
            return json.loads(body.decode("utf-8"), object_pairs_hook=acl.unique)
        finally:
            client.close()

    def discord(path, params):
        require(re.fullmatch(r"/(guilds/[0-9]+(/members)?|channels/[0-9]+)", path))
        require(set(params) <= {"limit", "after"} and all(str(v).isdecimal() for v in params.values()))
        query = "?" + urlencode(params) if params else ""
        headers = bot_header()
        require(type(headers) is dict and headers.get("Authorization","").startswith("Bot "))
        return get("discord.com", 443, "/api/v10" + path + query, headers)

    def plane(user, path):
        require(acl.valid_uuid(user) and re.fullmatch(
            r"/api/v1/(users/me/|workspaces/[a-zA-Z0-9_-]+/projects/[a-f0-9-]+/"
            r"(?:project-members-lite/|work-items/[a-f0-9-]+/(comments/[a-f0-9-]+/)?))", path))
        return get(target.hostname, target.port or 443, path, personal_headers(user))

    return discord, plane


def _atomic(directory, name, obj, gid):
    data = json.dumps(obj, allow_nan=False, separators=(",",":")).encode()
    require(len(data) <= MAX_SIZE)
    tmp = ".pending-" + secrets.token_hex(12)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            if os.fstat(fd).st_gid != gid:
                os.fchown(fd, -1, gid)
            os.fchmod(fd, 0o640)
            os.fsync(fd)
        os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(tmp, dir_fd=directory)
        except FileNotFoundError:
            pass


def publish_batch(batch, discord_get, plane_get_as, generation, *, root=ROOT, owner=0):
    """Replace the COMPLETE current set; a failed collection must invalidate the prior grant.

    The approved source supplies a changing ACL generation and fresh routing/event evidence.
    The producer calls this on every change/revocation. An empty batch revokes everything.
    No timer is created. Production input directory must be root:plane-access-input 0750.
    """
    try:
        d = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            meta = os.fstat(d)
            require(meta.st_uid == os.geteuid() == owner and stat.S_IMODE(meta.st_mode) == 0o750)
            if owner == 0:
                import grp
                require(meta.st_gid == grp.getgrnam("plane-access-input").gr_gid)
            fcntl.flock(d, fcntl.LOCK_EX)
            _atomic(d, "generation.json", 0, meta.st_gid)
            for name in os.listdir(d):
                if re.fullmatch(r"[a-f0-9-]+-(assignment|ticket|comment)-[a-f0-9-]+-[0-9]+\.json",name):
                    os.unlink(name, dir_fd=d)
            if not batch:
                return False
            revision = generation()
            require(type(revision) is int and revision > 0)
            serial = secrets.randbits(127) + 1
            seen = set()
            proofs = []
            for q, route, event in batch:
                require(acl.valid_scope(q))
                require(route["generation"] == revision == event["generation"])
                proof = provider.collect(q, route, event, discord_get, plane_get_as, generation)
                require(acl.decide(q, lambda _: proof))
                key = "-".join(q[k] for k in ("workspace","project","item","kind","event","channel"))
                require(key not in seen)
                seen.add(key)
                proofs.append((q,proof))
                _atomic(d, key + ".json", provider.snapshot(proof, serial), meta.st_gid)
            require(proofs and generation() == revision)
            for q, proof in proofs:
                require(acl.decide(q, lambda _: proof))
            _atomic(d, "generation.json", serial, meta.st_gid)
            return True
        finally:
            os.close(d)
    except Exception:
        # Do not log request bodies or authentication failures containing secrets.
        return False

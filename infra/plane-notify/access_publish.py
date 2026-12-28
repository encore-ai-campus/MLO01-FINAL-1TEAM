"""One-shot bridge for approved read APIs. No polling, credential discovery or message transport."""
import fcntl
import http.client
import json
import os
import re
import secrets
import stat
import socket
import struct
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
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
            if reply.status in (408,429) or 500 <= reply.status < 600:
                raise TimeoutError()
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


COLLECTORS = ThreadPoolExecutor(max_workers=4)


def serve_collection(conn, trusted_uid, inputs, discord_get, plane_get_as, generation):
    """Handle one authenticated worker request. Only the trusted source supplies route/event facts."""
    require(conn.family==socket.AF_UNIX and conn.type==socket.SOCK_STREAM)
    uid=struct.unpack("3i",conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]
    require(type(trusted_uid) is int and trusted_uid==uid)
    conn.settimeout(0.5)
    with conn.makefile("rb") as stream:
        line=stream.readline(acl.CAP+1)
    require(len(line)<=acl.CAP and line.endswith(b"\n"))
    q=json.loads(line,object_pairs_hook=acl.unique)
    require(acl.valid_scope(q))
    end=time.monotonic()+1.65

    def fresh():
        route,event=inputs(dict(q,recipients=dict(q["recipients"])))
        if route is None or event is None:
            raise TimeoutError()
        proof=provider.collect(q,route,event,discord_get,plane_get_as,generation,deadline=end)
        require(acl.decide(q,lambda _:proof))
        result=provider.snapshot(proof,route["generation"])
        require(generation()==result["generation"])
        return result["proof"]

    job=COLLECTORS.submit(fresh)
    try:
        reply=dict(scope=q,proof=job.result(timeout=provider.remaining(end)))
        provider.remaining(end)
    except (TimeoutError,ConnectionError):
        reply=dict(scope=q,pending=True)
    except Exception:
        reply=dict(scope=q)
    finally:
        job.cancel()
    data=json.dumps(reply,allow_nan=False,separators=(",",":")).encode()+b"\n"
    require(len(data)<=MAX_SIZE)
    conn.sendall(data)


def shared_discord(get):
    # One read per unique resource/page in this generation only.
    lock=threading.Lock()
    pages={}
    def request(path,params):
        key=path,tuple(sorted(params.items()))
        with lock:
            first=key not in pages
            page=pages.setdefault(key,Future())
        if first:
            try:
                page.set_result(get(path,params))
            except Exception as exc:
                page.set_exception(exc)
        return page.result(timeout=1.5)
    return request


def publish_batch(batch, discord_get, plane_get_as, generation, *, root=ROOT, owner=0, report=None):
    """Replace the COMPLETE current set; a failed collection must invalidate the prior grant.

    The approved source supplies a changing ACL generation and fresh routing/event evidence.
    True means at least one proof was published, never blanket authorization.
    Optional report maps input ordinals to outcomes, with no user or event data.
    """
    end=time.monotonic()+1.75
    stage="open"
    jobs={}
    if report is not None:
        report.clear()
    try:
        d = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            meta = os.fstat(d)
            require(meta.st_uid == os.geteuid() == owner and stat.S_IMODE(meta.st_mode) == 0o750)
            if owner == 0:
                import grp
                require(meta.st_gid == grp.getgrnam("plane-access-input").gr_gid)
            stage="lock"
            fcntl.flock(d, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stage="invalidate"
            try:
                os.unlink("generation.json",dir_fd=d)
            except FileNotFoundError:
                pass
            os.fsync(d)
            for name in os.listdir(d):
                if (re.fullmatch(r"[a-f0-9-]+-(assignment|ticket|comment)-[a-f0-9-]+-[0-9]+\.json",name)
                        or re.fullmatch(r"\.pending-[0-9a-f]{24}",name)):
                    os.unlink(name, dir_fd=d)
            if not batch:
                if report is not None:
                    report["status"]="revoked"
                return False
            stage="collect"
            revision = generation()
            require(type(revision) is int and revision > 0)
            serial = secrets.randbits(127) + 1
            shared=shared_discord(discord_get)
            entries={}
            outcomes={}
            for i,entry in enumerate(batch):
                outcomes[i]="denied"
                try:
                    q,route,event=entry
                    require(acl.valid_scope(q))
                    key="-".join(q[k] for k in ("workspace","project","item","kind","event","channel"))
                    if key in entries:
                        entries[key]=None  # Ambiguous scope. Reject both copies.
                    else:
                        entries[key]=(i,q,route,event)
                except (TypeError,KeyError,ValueError):
                    continue
            for key,entry in entries.items():
                if entry is None:
                    continue
                i,q,route,event=entry
                jobs[key]=COLLECTORS.submit(provider.collect,q,route,event,shared,plane_get_as,
                                             generation,deadline=end-0.1)
            wait(jobs.values(),timeout=max(0,end-0.08-time.monotonic()))
            stage="write"
            proofs=[]
            for key,job in jobs.items():
                i,q,route,event=entries[key]
                try:
                    proof=job.result(timeout=0)
                    require(route["generation"]==revision==event["generation"])
                    require(acl.decide(q,lambda _:proof))
                except (TimeoutError,ConnectionError):
                    outcomes[i]="pending"
                    continue
                except Exception:
                    continue
                _atomic(d,key+".json",provider.snapshot(proof,serial),meta.st_gid)
                proofs.append((key,i,q,proof))
            stage="commit"
            for key,i,q,proof in proofs:
                if acl.decide(q,lambda _:proof):
                    outcomes[i]="published"
                else:
                    os.unlink(key+".json",dir_fd=d)
            require(generation()==revision)
            provider.remaining(end)
            success="published" in outcomes.values()
            if success:
                _atomic(d,"generation.json",serial,meta.st_gid)
            if report is not None:
                report.update(outcomes,status="published" if success else "no-grants")
            return success
        finally:
            for job in jobs.values():
                job.cancel()
            os.close(d)
    except Exception:
        # Do not log request bodies or authentication failures containing secrets.
        if report is not None:
            report["status"]="failed-"+stage
        return False

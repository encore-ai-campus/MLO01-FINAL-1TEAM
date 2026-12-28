"""systemd Accept=yes worker. No network APIs, writable state, shell execution or grants cache."""
import json
import os
import pwd
import signal
import socket
import stat
import struct
from pathlib import Path
import access_authority as acl
from access_provider import decode, require

ROOT=Path("/run/plane-access-input")
MAX_SIZE=2*1024*1024


def read_only_snapshot(q, root=ROOT, owner=0):
    require(acl.valid_scope(q))
    flags=os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW
    d=os.open(root,flags|os.O_DIRECTORY)
    try:
        def trusted(st):
            require(st.st_uid==owner and not st.st_mode & 0o027)
        trusted(os.fstat(d))
        require(not os.fstat(d).st_mode & 0o002)
        def read(name,limit):
            fd=os.open(name,flags|os.O_NONBLOCK,dir_fd=d)
            with os.fdopen(fd,"rb") as stream:
                info=os.fstat(fd)
                trusted(info)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_size<=limit)
                body=stream.read(limit+1)
                require(len(body)==info.st_size)
                return json.loads(body.decode("utf8"),object_pairs_hook=acl.unique)
        epoch=read("generation.json",64)
        require(type(epoch) is int and epoch>0)
        key="-".join(q[k] for k in ("workspace","project","item","kind","event","channel"))
        data=read(key+".json",MAX_SIZE)
        require(type(data["generation"]) is int and data["generation"]==epoch)
        proof=decode(data["proof"])
        final=read("generation.json",64)
        require(type(final) is int and final==epoch)
        return proof
    finally:
        os.close(d)


class Deadline(BaseException):
    pass


def one(conn,provider,uid,seconds=1.9):
    def expired(*_):
        raise Deadline()
    previous=signal.signal(signal.SIGALRM,expired)
    try:
        signal.setitimer(signal.ITIMER_REAL,seconds)
        acl.handle(conn,provider,uid)
    except Deadline:
        return
    finally:
        signal.setitimer(signal.ITIMER_REAL,0)
        signal.signal(signal.SIGALRM,previous)


def bound_provider(uid, source=read_only_snapshot):
    """Limit an authenticated peer to the matching event family. No caller-supplied UID."""
    def read(q):
        require(acl.valid_scope(q))
        require(q["kind"] == "assignment" if uid == 0 else q["kind"] in ("comment","ticket"))
        return source(q)
    return read


def request_proof(q, path=ROOT/"collect.sock", server_uid=0):
    """Ask the credential-isolated collector on every attempt. Never reuse a file on failure."""
    require(acl.valid_scope(q))
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(1.8)
        client.connect(os.fspath(path))
        require(struct.unpack("3i",client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]==server_uid)
        client.sendall(json.dumps(q).encode()+b"\n")
        with client.makefile("rb") as stream:
            data=stream.readline(MAX_SIZE+1)
    if not data:
        raise TimeoutError()
    require(data.endswith(b"\n") and len(data)<=MAX_SIZE)
    reply=json.loads(data,object_pairs_hook=acl.unique)
    require(reply["scope"]==q)
    if reply.get("pending") is True:
        raise TimeoutError()
    return decode(reply["proof"])


def dispatch(incoming, source=request_proof, resolve=pwd.getpwnam):
    require(incoming.family == socket.AF_UNIX and incoming.type == socket.SOCK_STREAM)
    _, peer, _ = struct.unpack("3i", incoming.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    # Authenticate the peer before forwarding a scoped read.
    require(peer == 0 or (peer > 0 and peer == resolve("plane-notify").pw_uid))
    one(incoming, bound_provider(peer, source), peer)


def main():
    try:
        with socket.socket(fileno=0) as incoming:
            require(os.getuid()!=0)
            dispatch(incoming)
    except Exception:
        raise SystemExit(1) from None


if __name__=="__main__":
    main()

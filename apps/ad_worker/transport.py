"""Dedicated directory trust. Nothing here binds or sends credentials."""
import hashlib
import os
from pathlib import Path
import socket
import ssl
import stat

START_TLS = b"1.3.6.1.4.1.1466.20037"


def context(bundle: Path, digest: str) -> ssl.SSLContext:
    # Pin one version of the CA+CRL file. Recheck after loading to detect replacement.
    def check():
        data = bundle.read_bytes()
        if (hashlib.sha256(data).hexdigest() != digest.lower()
                or data.count(b"-----BEGIN ") != 2 or b"PRIVATE KEY" in data):
            raise ValueError("unapproved trust bundle")

    check()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.hostname_checks_common_name = False
    ctx.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
    ctx.load_verify_locations(cafile=str(bundle))
    check()
    if ctx.cert_store_stats() != {"x509": 1, "x509_ca": 1, "crl": 1}:
        raise ValueError("one public CA and one CRL required")
    return ctx


def _read_exact(stream, size):
    buf = bytearray()
    while len(buf) < size:
        part = stream.recv(size - len(buf))
        if not part:
            raise EOFError("incomplete LDAP response")
        buf.extend(part)
    return bytes(buf)


def _length(read):
    first = read(1)[0]
    if first < 128:
        return first
    count = first & 127
    if not 1 <= count <= 4:
        raise ValueError("invalid LDAP length")
    return int.from_bytes(read(count), "big")


def _upgrade(stream):
    # RFC 4511 §4.14, message ID 1. Never perform a bind on this clear connection.
    from io import BytesIO
    req = b"\x80" + bytes([len(START_TLS)]) + START_TLS
    extended = b"\x77" + bytes([len(req)]) + req
    stream.sendall(b"\x30" + bytes([3 + len(extended)]) + b"\x02\x01\x01" + extended)
    if _read_exact(stream, 1) != b"\x30":
        raise ValueError("expected LDAPMessage")
    size = _length(lambda n: _read_exact(stream, n))
    if size > 8192:
        raise ValueError("response size")

    def field(data, tag):
        def read(n):
            value = data.read(n)
            if len(value) != n:
                raise ValueError("invalid LDAP response")
            return value
        if read(1) != tag:
            raise ValueError("unexpected LDAP tag")
        return read(_length(read))

    message = BytesIO(_read_exact(stream, size))
    if field(message, b"\x02") != b"\x01":
        raise ValueError("wrong message ID")
    response = BytesIO(field(message, b"\x78"))
    if message.read() or field(response, b"\x0a") != b"\0":
        raise ValueError("StartTLS not accepted")
    field(response, b"\x04")
    field(response, b"\x04")
    if response.tell() < len(response.getbuffer()):
        if field(response, b"\x8a") != START_TLS or response.read():
            raise ValueError("unexpected extension")


def connect(ctx, fqdn, port, *, verify_name=None):
    if port not in (389, 636, 3268, 3269) or not ctx.check_hostname or ctx.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("strict TLS required")
    if not ctx.verify_flags & ssl.VERIFY_CRL_CHECK_LEAF:
        raise ValueError("revocation checking required")
    raw = socket.create_connection((fqdn, port), timeout=7)
    try:
        if port in (389, 3268):
            _upgrade(raw)
        return ctx.wrap_socket(raw, server_hostname=verify_name or fqdn)
    except BaseException:
        raw.close()
        raise


def check_role_mount(role: str, root=Path("/run/secrets")):
    """Enforce separate projected files; the API must never see the worker secret."""
    names = {"auth": "ad_auth", "worker": "ad_prov"}
    if role not in names:
        raise ValueError("unknown role")
    target = root / names[role]
    if any((root / name).exists() for name in names.values() if name != names[role]):
        raise ValueError("mixed credential mounts")
    meta = target.lstat()
    if not stat.S_ISREG(meta.st_mode) or not meta.st_size or meta.st_mode & 0o007:
        raise ValueError("unsafe secret projection")
    if not os.access(target, os.R_OK):
        raise PermissionError("role cannot read its projection")
    return target

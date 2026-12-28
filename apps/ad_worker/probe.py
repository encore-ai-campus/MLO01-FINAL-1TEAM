"""Isolated integration test. No directory writes or binds."""
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl

from .transport import context, connect, check_role_mount


def check_container():
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    if (os.getuid() == 0 or int(fields["CapEff"], 16) or int(fields["NoNewPrivs"]) != 1
            or not os.statvfs("/").f_flag & os.ST_RDONLY):
        raise RuntimeError("privilege policy failed")


def main():
    check_container()
    env = os.environ
    role = env["PROBE_ROLE"]
    secret = check_role_mount(role)
    bundle = Path(env["AD_TLS_TRUST_FILE"])
    for path in [secret, bundle]:
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise RuntimeError("writable mount")
    trusted = context(bundle, env["AD_BUNDLE_SHA256"])
    # An empty private store must reject this server. No verification bypass.
    empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    empty.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
    host = env["AD_SERVER_NAME"]
    checks = {}
    for port in (636, 3269, 389, 3268):
        with connect(trusted, host, port) as ch:
            if hashlib.sha256(ch.getpeercert(binary_form=True)).hexdigest() != env["AD_LEAF_SHA256"]:
                raise ValueError("unexpected endpoint")
            checks[str(port)] = ch.version()
        for label, ctx, name, codes in (
            ("untrusted", empty, host, {18, 19, 20, 21}),
            ("mismatch", trusted, "negative-control.invalid", {62}),
        ):
            try:
                with connect(ctx, host, port, verify_name=name):
                    raise RuntimeError("negative control unexpectedly connected")
            except ssl.SSLCertVerificationError as exc:
                if exc.verify_code not in codes:
                    raise
                checks[f"{port}_{label}"] = exc.verify_code
    print(json.dumps(dict(role=role, run=hashlib.sha256(socket.gethostname().encode()).hexdigest()[:12],
                          readonly=True, unprivileged=True, separated=True, tls=checks)))


if __name__ == "__main__":
    main()

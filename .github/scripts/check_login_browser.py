"""Check the real WEB fixtures in a disposable loopback-only Linux namespace."""

from collections import Counter
import json
import os
import re
from pathlib import Path
import socket
import subprocess
import sys
import tempfile


def diagnostics(name, stdout, stderr):
    # Child output can include page text, cookies or request details. Allow only known markers.
    if name == "verify_pack_lock.py":
        for line in stdout.splitlines():
            if re.fullmatch(r"(retry|idle|expired) (PASS|FAIL: password retained)", line):
                print(line)
    for line in stderr.splitlines():
        if name in line and (match := re.search(r'", line ([0-9]+)', line)):
            print(f"{name} line {match[1]}")
        if match := re.search(r"^(?:[\w.]+\.)?(AssertionError|TimeoutError|ValueError|Error|OSError|TypeError|RuntimeError|FileNotFoundError)(?:$|:)", line):
            print(f"{name} {match[1]}")


def verify_matrix(data):
    roles = ("new_hire", "employee", "dept_manager", "admin")
    expected = Counter((role, width) for role in roles for width in (390, 1440))
    rows = data["roles"]
    if (not data["chrome"] or Counter((x["role"], x["width"]) for x in rows) != expected
            or any(x["passed"] is not True for x in rows)):
        raise ValueError("Incomplete Chrome role or viewport coverage")


def verify_pack_lock(output):
    expected = Counter(f"{case} PASS" for case in ("retry", "idle", "expired"))
    if Counter(output.splitlines()) != expected:
        raise ValueError("Incomplete administrator session lock coverage")


def verify_tls(output):
    cases = [row.split() for row in output.splitlines() if row.startswith("127.")]
    # Two requests repeat against different listeners. The output omits ports.
    if (len(set(map(tuple, cases))) != 34 or any(len(row) != 4 for row in cases)
            or Counter(row[-1] for row in cases) != {"200": 15, "403": 17, "404": 4}):
        raise ValueError("Incomplete TLS proxy coverage")
    # Management writes belong behind WEB, never the public authentication proxy.
    direct = [peer for peer, verb, path, status in cases
              if (verb, path, status) == ("POST", "/api/v1/auth/applications", "404")]
    if len(set(direct)) != 2:
        raise ValueError("Expected both proxy listeners to deny direct registration")
    for method, resource in (("POST", "login"), ("POST", "logout"), ("GET", "me")):
        wrong = "GET" if method == "POST" else "POST"
        path = "/api/v1/auth/" + resource
        for verb, result in ((method, "200"), (wrong, "403")):
            if not any(row[1:] == [verb, path, result] for row in cases):
                raise ValueError(f"Missing TLS request: {verb} {resource} {result}")


def main():
    if not __debug__ or os.geteuid() == 0 or [x for _, x in socket.if_nameindex()] != ["lo"]:
        raise SystemExit("Run as non-root with assertions and only loopback enabled")
    with tempfile.TemporaryDirectory() as temp:
        env = dict(PATH=os.environ["PATH"], LANG="C.UTF-8", HOME=temp, TMPDIR=temp,
                   PYTHONPATH=str(Path("apps").resolve()), NGINX_BIN=os.environ["NGINX_BIN"])

        def run(name, *args):
            script = Path("infra/web") / name
            if not script.is_file() or script.is_symlink():
                raise SystemExit(f"Missing fixture: {name}")
            result = subprocess.run([sys.executable, "-B", str(script), *args],
                                    env=env, capture_output=True, timeout=240, text=True)
            diagnostics(name, result.stdout, result.stderr)
            if result.returncode:
                raise SystemExit(f"{name} {args} failed with exit {result.returncode}")
            return result.stdout

        verify_tls(run("verify_web01_tls.py"))
        print("TLS: 36 proxy checks passed")
        verify_pack_lock(run("verify_pack_lock.py"))
        print("Chrome: retry, idle and expired administrator session checks passed")
        for mode, flags in (("required", []), ("portal", ["--portal"])):
            folder = Path(temp) / mode
            folder.mkdir()
            env["WEB_SCREEN_DIR"] = str(folder)
            run("verify_local_login.py", *flags)
            data = json.loads((folder / "results.json").read_text(encoding="utf-8"))
            verify_matrix(data)
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", data["chrome"]):
                raise ValueError("Invalid Chrome version")
            print(f"Chrome {data['chrome']}")
            print(f"{mode}: 8 synthetic Chrome checks passed")


if __name__ == "__main__":
    main()

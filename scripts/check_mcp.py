"""Run every MCP SDK test file of a mode, with a disposable local v2.3 database if requested."""

import argparse
import asyncio
from contextlib import contextmanager, suppress
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import weakref
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
V23_SHA256 = "17ae611359385ddcabc7b0652fe02f12d30e55899d4bb85bfead2de2b627063b"
ROLES = ("rag_app", "rag_pipeline", "rag_auth", "rag_batch")
TIMEOUT_SECONDS = 180
CASES = {
    "contract": {
        "tests/unit/test_mcp_transport.py": (
            "test_mcp_requires_one_modern_protocol_header_and_post",
            "test_mcp_auth_callback_cannot_read_the_sdk_body",
            "test_mcp_sdk_origin_host_and_declared_or_split_request_limit",
            "test_mcp_rejects_non_loopback_peer_before_auth",
            "test_mcp_checks_credentials_and_bound_subject_before_input_or_service",
            "test_qa_tool_enforces_active_before_validating_arguments",
            "test_mcp_tools_list_and_rest_openapi_contract",
            "test_qa_tool_schema_and_validation_enforce_strict_from_ojt",
        ),
    },
    "integration": {
        "tests/integration/test_mcp_search.py": (
            "test_sdk_search_matches_rest_acl_pack_and_fallback",
            "test_sdk_and_rest_share_minute_day_and_system_quota",
        ),
        "tests/integration/test_mcp_qa.py": (
            "test_sdk_qa_matches_rest_acl_laws_citations_and_egress",
            "test_qa_sdk_and_rest_share_one_charge_per_call_and_keep_search_independent",
            "test_sdk_qa_from_ojt_excludes_grade_a_matching_rest",
        ),
    },
}
FILES = {"contract": "tests/unit/test_mcp_*.py", "integration": "tests/integration/test_mcp_*.py"}
ENV = {
    "PATH": os.defpath,
    "LC_ALL": "C",
    "TZ": "Asia/Seoul",
    "NO_PROXY": "127.0.0.1",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": os.devnull,
    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
}


def runtime():
    # These are test helpers outside the application packages.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT / "infra/database/tests"))
    import rag_v23_smoke_runtime
    return rag_v23_smoke_runtime


def required_sdk():
    from importlib.metadata import PackageNotFoundError, distribution
    from importlib.util import find_spec

    pins = [line.removeprefix("mcp==") for line in (ROOT / "requirements-mcp.txt").read_text().splitlines()
            if line.startswith("mcp==")]
    if len(pins) != 1 or not pins[0]:
        raise ValueError("requirements-mcp.txt must pin exactly one MCP SDK version")
    try:
        sdk = distribution("mcp")
    except PackageNotFoundError:
        raise ValueError(f"MCP SDK missing; install requirements-mcp.txt (mcp=={pins[0]})") from None
    if sdk.version != pins[0]:
        raise ValueError(f"MCP SDK {sdk.version}; install requirements-mcp.txt (mcp=={pins[0]})")
    spec = find_spec("mcp")
    if not spec or not spec.origin or Path(spec.origin).resolve() != sdk.locate_file("mcp/__init__.py").resolve():
        raise ValueError("MCP package does not match the pinned installation in requirements-mcp.txt")
    return sdk.version


def selected_files(mode):
    """Every MCP test file of the mode; an empty list would make pytest fall back to all of tests/."""
    files = sorted(path.relative_to(ROOT).as_posix() for path in ROOT.glob(FILES[mode]))
    if not files or not set(CASES[mode]) <= set(files):
        raise ValueError(f"{FILES[mode]} must include the required files {', '.join(CASES[mode])}")
    return files


def isolated_python(entry, *args):
    return [sys.executable, "-I", "-B", "-c", entry, str(Path(__file__).resolve()), *args]


def probe_sdk():
    entry = """import runpy, sys
try:
    print(runpy.run_path(sys.argv[1])['required_sdk']())
except ValueError as error:
    sys.exit(str(error))
"""
    probe = subprocess.run(isolated_python(entry), env=ENV, cwd=ROOT, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=10)
    if probe.returncode:
        raise ValueError(probe.stderr.strip() or "isolated MCP SDK check failed")
    return probe.stdout.strip()


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args],
                                   cwd=ROOT, env=ENV | {"GIT_NO_LAZY_FETCH": "1"})


def temporary_root():
    entries = git("worktree", "list", "--porcelain", "-z").split(b"\0")
    worktrees = {Path(os.fsdecode(field.removeprefix(b"worktree "))).resolve()
                 for field in entries if field.startswith(b"worktree ")}
    if ROOT not in worktrees:
        raise ValueError("could not determine the registered Git worktrees")
    temp_root = Path(tempfile.gettempdir()).resolve()
    candidates = [temp_root]
    if declared := os.environ.get("TMPDIR"):
        candidates.append(Path(declared).resolve())
    if any(path.is_relative_to(tree) for path in candidates for tree in worktrees):
        raise ValueError("the temporary directory must be outside all registered Git worktrees")
    return temp_root


async def prepare_roles(host, port, system_id):
    import asyncpg

    owner = await asyncpg.connect(host=host, port=port, user="postgres", password="", database="postgres",
                                  ssl=False, timeout=5, command_timeout=5)
    try:
        if await owner.fetchval("SELECT system_identifier::text FROM pg_control_system()") != system_id:
            raise ValueError("PostgreSQL system identifier does not match the disposable cluster")
        pg_version = await owner.fetchval("SHOW server_version_num")
        if not pg_version.startswith("17") or len(pg_version) != 6:
            raise ValueError("PostgreSQL 17 is required for the v2.3 tests")
        for role in ROLES:
            await owner.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
        return pg_version
    finally:
        await owner.close()


@contextmanager
def prepared_environment(args, scratch, stop, smoke):
    if args.mode == "contract":
        yield ENV.copy(), None
        return
    ddl = args.v23_sql.read_bytes()
    if hashlib.sha256(ddl).hexdigest() != V23_SHA256:
        raise ValueError("v2.3 DDL SHA-256 does not match the approved input")
    sql = scratch / "init-v2.3.sql"
    sql.write_bytes(ddl)
    with smoke.postgres(args, scratch, ENV, stop.check) as (port, system_id):
        pg_version = asyncio.run(stop.run(prepare_roles(smoke.HOST, port, system_id)))
        print(f"PostgreSQL {pg_version}, system identifier matched; roles prepared: {', '.join(ROLES)}",
              flush=True)
        print(f"v2.3 DDL SHA-256 {V23_SHA256}", flush=True)
        yield ENV | {
            "RAG_INIT_SQL": str(sql),
            "RAG_TEST_DATABASE_URL": f"postgresql://postgres@{smoke.HOST}:{port}/postgres",
        }, port


def pytest_child(scratch, port, *files):
    """Install the socket guard before any test modules load."""
    smoke = runtime()
    owned = weakref.WeakSet()

    def observe(event, args):
        if port and event == "socket.bind" and args[1] == (smoke.HOST, 0):
            owned.add(args[0])

    class Ports(set):
        def __contains__(self, target):
            return super().__contains__(target) or any(
                target and sock.fileno() >= 0 and sock.getsockname() == (smoke.HOST, target)
                for sock in owned
            )

    sys.addaudithook(observe)
    work = Path(scratch)
    smoke.install_network_guard(Ports({int(port)} if port else ()), work / "network-violations.log")

    try:
        required_sdk()
    except ValueError as error:
        sys.exit(str(error))

    import pytest

    return pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", "-o", "junit_family=xunit2",
                        f"--junitxml={work / 'pytest.xml'}", "--", *files])


def run_pytest(files, scratch, port, env, stop):
    entry = "import runpy, sys; sys.exit(runpy.run_path(sys.argv[1])['pytest_child'](*sys.argv[2:]))"
    stop.check()
    child = subprocess.Popen(isolated_python(entry, str(scratch), str(port or ""), *files),
                             env=env, cwd=ROOT, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        while True:
            stop.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"pytest exceeded {TIMEOUT_SECONDS} seconds")
            try:
                return child.wait(timeout=min(remaining, 0.1))
            except subprocess.TimeoutExpired:
                continue
    finally:
        if child.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
        print("pytest process exited", flush=True)


def verify_results(mode, files, report, pytest_status):
    """Every case of the selected files passed once, and the required CASES are among them."""
    required = {
        (file.removesuffix(".py").replace("/", "."), name)
        for file, names in CASES[mode].items() for name in names
    }
    modules = {file.removesuffix(".py").replace("/", ".") for file in files}
    if pytest_status:
        print(f"pytest exit status: {pytest_status}", file=sys.stderr)
    root = ElementTree.parse(report).getroot()
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("JUnit must contain one pytest testsuite in testsuites")
    suite = root[0]
    if any(case.tag != "testcase" or case.find(".//testcase") is not None for case in suite):
        raise ValueError("JUnit testsuite must contain direct testcase elements")
    outcome_fields = {"skipped": "skipped", "failure": "failures", "error": "errors"}
    totals = {"tests": len(suite), "skipped": 0, "failures": 0, "errors": 0}
    observed = set()
    invalid = False
    for case in suite:
        key = (case.get("classname", ""), case.get("name", ""))
        outcomes = [item.tag for item in case if item.tag in outcome_fields]
        for outcome in outcomes:
            totals[outcome_fields[outcome]] += 1
        inside = any(key[0] == module or key[0].startswith(f"{module}.") for module in modules)  # .TestClass
        if not inside or key in observed or outcomes:
            invalid = True
            print(f"JUnit rejected {'.'.join(key)}: {', '.join(outcomes) or 'duplicate or outside the selected files'}",
                  file=sys.stderr)
        observed.add(key)
    for key in sorted(required - observed):
        print(f"JUnit missing {'.'.join(key)}", file=sys.stderr)
    if any(suite.get(field) != str(total) for field, total in totals.items()):
        raise ValueError("JUnit tests/errors/failures/skipped totals do not match the testcases")
    if pytest_status or invalid or not required <= observed:
        raise ValueError("MCP cases did not all pass or required cases are missing")
    return len(required), len(observed)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    required = {mode: sum(map(len, files.values())) for mode, files in CASES.items()}
    contract = modes.add_parser("contract", help=f"run every {FILES['contract']} case "
                                f"({required['contract']} required) without a database")
    integration = modes.add_parser("integration", help=f"run every {FILES['integration']} case "
                                   f"({required['integration']} required) in a disposable PG 17")
    integration.add_argument("--v23-sql", type=Path, required=True, help="approved v2.3 SQL; verified by SHA-256")
    integration.add_argument("--pg-bin", type=lambda value: Path(value).resolve(), required=True)
    integration.add_argument("--pg-library", type=lambda value: Path(value).resolve(),
                             help="local PostgreSQL library directory, if needed")
    for mode in (contract, integration):
        mode.add_argument("--junit", type=Path, help="save the pytest JUnit to a new file, only when the check passes")
    return parser.parse_args()


def main():
    args = parse_args()
    smoke = runtime()
    scratch = None
    try:
        sdk = probe_sdk()
        revision = git("rev-parse", "HEAD").decode().strip()
        if args.junit and args.junit.exists():
            raise ValueError("--junit output already exists")
        files = selected_files(args.mode)
        print(f"MCP {args.mode}: Git {revision}, Python {sys.version.split()[0]}, SDK {sdk}", flush=True)
        temp_root = temporary_root()
        scratch = Path(tempfile.mkdtemp(prefix="rag-mcp-", dir=temp_root))
        with smoke.termination_signals() as stop, prepared_environment(args, scratch, stop, smoke) as (env, port):
            status = run_pytest(files, scratch, port, env, stop)
            report = scratch / "pytest.xml"
            if (scratch / "network-violations.log").exists():
                raise ValueError("test attempted a network connection outside this run")
            required, total = verify_results(args.mode, files, report, status)
            if args.junit:  # only a passing run leaves JUnit evidence
                with args.junit.open("xb") as output:
                    output.write(report.read_bytes())
        print(f"MCP {args.mode}: all {total} cases passed ({required} required, {len(files)} file(s)); "
              "unexpected network attempts: 0", flush=True)
    except (ValueError, OSError, subprocess.SubprocessError, ElementTree.ParseError) as error:
        print(f"MCP check failed: {error}", file=sys.stderr)
        return 1
    except smoke.StopRequested as error:
        print(f"MCP check interrupted (signal {error.args[0]})", file=sys.stderr)
        return 128 + error.args[0]
    finally:
        if scratch is not None:
            if (scratch / "pg/postmaster.pid").exists():
                raise RuntimeError(f"PostgreSQL stop could not be confirmed; kept {scratch}")
            shutil.rmtree(scratch)
            print("Temporary files removed; no owned PostgreSQL remains", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

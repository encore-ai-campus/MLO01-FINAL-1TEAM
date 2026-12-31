"""Exercise the selected CI steps without a daemon, a database or a browser."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase
from unittest.mock import patch

import check_login_browser as browser


ROOT = Path(__file__).resolve().parents[2]
FLOWS = ROOT / ".github/workflows"


def workflow(service):
    return (FLOWS / f"{service}-ci.yml").read_text(encoding="utf8")


def step(flow, name):
    header = f"      - name: {name}\n"
    if flow.count(header) != 1:
        raise AssertionError(f"Expected one {name} step")
    return flow.split(header)[1].split("\n      - ")[0].split("\n\n  ")[0]


class LoginWorkflows(TestCase):
    def test_no_failure_overrides(self):
        for service in ("database", "web", "plane-notify"):
            with self.subTest(service=service):
                flow = workflow(service)
                self.assertNotRegex(flow, r"(?m)^\s*(?:- )?continue-on-error\s*:")
                self.assertNotRegex(flow, r"\|\|\s*(?:true\b|:|exit\s+0\b)")

    def test_database_wiring(self):
        db = workflow("database")
        for line in (
            "      first_admin: ${{ steps.scope.outputs.first_admin }}",
            "          CHECK_FIRST_ADMIN: '1'",
            "          FIRST_ADMIN_CI: ${{ needs.changes.outputs.first_admin }}",
            "          ADMIN: ${{ needs.changes.outputs.first_admin }}",
            "          MIGRATIONS: ${{ needs.migrations.result }}",
            '          case "$ADMIN" in',
        ):
            self.assertIn(line, db.splitlines())
        self.assertIn("  required:\n    name: Verify versioned DB migrations\n"
                      "    if: ${{ always() }}\n    needs: [changes, validate, rehearse, migrations, backend]", db)
        migrations = db.split("\n  migrations:\n")[1].split("\n  backend:")[0]
        self.assertEqual(re.findall(r"^ +if: (.*)$", migrations, re.M),
                         ["needs.changes.outputs.suite == 'full' || needs.changes.outputs.suite == 'versioned'"])
        self.assertIn("          set -euo pipefail\n", migrations)
        self.assertIn('          bash infra/database/tests/rehearse-versioned.sh | tee "$log"\n', migrations)

    def test_database_proof_and_exit_status(self):
        body = step(workflow("database"), "Rehearse versioned migrations in disposable PostgreSQL")
        script = dedent(body.split("        run: |\n")[1])
        cases = "full delivery expired rollback existing locked lifecycle demo personnel reviewed"
        lines = [f"PASS first administrator: {case}" for case in cases.split()]
        lines.append("PASS isolated history, single bootstrap, single consumption, activation audit, last admin")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "infra/rehearsal/first_admin/exercise_reviewed.py"
            marker.parent.mkdir(parents=True)
            marker.touch()
            stub = root / "infra/database/tests/rehearse-versioned.sh"
            stub.parent.mkdir(parents=True)
            stub.write_text('cat evidence\nexit "$STATUS"\n', encoding="utf8")
            for scope, rows, rc, expected in [
                ("required", lines, 0, True), ("required", lines, 17, False),
                ("required", [], 0, False), ("required", lines[:-1], 0, False),
                ("required", lines[:-2] + lines[-1:], 0, False),
                ("required", lines[:-1] + ["PASS first administrator: reviewed-proof"], 0, False),
                ("required", lines[:-1] + ["PASS first administrator: postgres:reviewed"], 0, False),
                ("required", lines + lines[-1:], 0, False),
                ("required", lines[:-2] + [lines[-2] + " partial", lines[-1]], 0, False),
                ("required", lines + lines[:1], 0, False), ("required", lines[1:], 0, False),
                ("waiting-for-local", lines, 0, False), ("", lines, 0, False),
            ]:
                with self.subTest(scope=scope, count=len(rows), rc=rc):
                    (root / "evidence").write_text("\n".join(rows) + "\n", encoding="utf8")
                    run = subprocess.run(["bash", "-c", script], cwd=root, timeout=10,
                                         env={"PATH": os.environ["PATH"], "STATUS": str(rc),
                                              "FIRST_ADMIN_CI": scope}, capture_output=True, text=True)
                    self.assertEqual(run.returncode == 0, expected, run.stderr)
                    if rc:
                        self.assertIn(lines[-1], run.stdout)

    def test_web_wiring(self):
        web = workflow("web")
        contract = step(web, "Check LOCAL and account management contracts with synthetic inputs")
        chrome = step(web, "Verify TLS and both Chrome login modes on loopback only")
        for part in (contract, chrome):
            self.assertEqual(re.findall(r"^ +if: (.*)$", part, re.M), ["steps.scope.outputs.web_ci == 'true'"])
        self.assertIn("        run: PYTHONPATH=apps python .github/scripts/check_login.py --require-forwarding",
                      contract.splitlines())
        for command in ("set -euo pipefail", "sudo /usr/bin/unshare --net /bin/bash -ec",
                        "--no-new-privs", '"$5" -B .github/scripts/check_login_browser.py'):
            self.assertIn(command, chrome)
        fixture = (ROOT / "infra/web/verify_pack_lock.py").read_text(encoding="utf8")
        self.assertIn('page.wait_for_function("window.initialPending === true"', fixture)
        self.assertIn('assert page.evaluate("window.initialReleased === true")', fixture)
        login = (ROOT / ".github/scripts/check_login.py").read_text(encoding="utf8")
        self.assertIn("    asyncio.run(account_contract())", login.splitlines())

    def test_browser_runs_both_modes_and_checks_their_results(self):
        invocations = []

        def execute(argv, *, env, **kwargs):
            invocations.append((Path(argv[2]).name, *argv[3:]))
            if "WEB_SCREEN_DIR" in env:
                (Path(env["WEB_SCREEN_DIR"]) / "results.json").write_text(
                    json.dumps({"chrome": "123.4.5.6"}), encoding="utf8")
            return subprocess.CompletedProcess(argv, 0, "fixture", "")

        with patch.object(browser.os, "geteuid", return_value=123, create=True), \
                patch.object(browser.socket, "if_nameindex", return_value=[(1, "lo")]), \
                patch.dict(os.environ, NGINX_BIN="stub"), patch.object(browser.subprocess, "run", execute), \
                patch.object(browser, "verify_tls") as tls, patch.object(browser, "verify_pack_lock") as lock, \
                patch.object(browser, "verify_inbox") as inbox, \
                patch.object(browser, "verify_matrix") as matrix, redirect_stdout(io.StringIO()):
            browser.main()
        expected = [("verify_web01_tls.py",), ("verify_pack_lock.py",)]
        if browser.needs_inbox():
            expected.append(("check_onboarding_inbox_browser.py", "-v"))
        expected.extend([("verify_local_login.py",), ("verify_local_login.py", "--portal")])
        self.assertEqual(invocations, expected)
        tls.assert_called_once_with("fixture")
        lock.assert_called_once_with("fixture")
        self.assertEqual(matrix.call_count, 2)
        self.assertEqual(inbox.call_count, int(browser.needs_inbox()))

    def test_inbox_proof_rejects_skipped_missing_and_duplicate_rows(self):
        methods = ("test_ad_result_does_not_change_account_status",
                   "test_local_does_not_show_directory_placement",
                   "test_hr_does_not_show_technical_fields")
        rows = [f"{name} (__main__.OnboardingInbox.{name}) ... ok" for name in methods]
        browser.verify_inbox("\n".join(rows + ["OK"]))
        for broken in (["OK"], rows[1:] + ["OK"], rows + rows[:1] + ["OK"], rows + ["OK (skipped=1)"]):
            with self.assertRaises(ValueError):
                browser.verify_inbox("\n".join(broken))

    def test_inbox_cannot_disappear_with_the_ui_present(self):
        with patch.object(browser.os.path, "lexists", return_value=True), \
                patch.object(Path, "is_file", lambda p: p.name != "check_onboarding_inbox_browser.py"):
            with self.assertRaises(SystemExit):
                browser.needs_inbox()

    def test_only_safe_diagnostics(self):
        output = io.StringIO()
        with redirect_stdout(output):
            browser.diagnostics("verify_pack_lock.py", "retry PASS\nidle PASS private\nexpired FAIL: password retained",
                                'File "private/verify_pack_lock.py", line 91, in private\n'
                                'playwright._impl._errors.TimeoutError: private')
        self.assertEqual(output.getvalue().splitlines(),
                         ["retry PASS", "expired FAIL: password retained", "verify_pack_lock.py line 91",
                          "verify_pack_lock.py TimeoutError"])

    def test_plane_offline_and_bundle_checks(self):
        plane = workflow("plane-notify")
        trigger = plane.split("  pull_request:\n")[1].split("\npermissions:")[0]
        self.assertIn("    types: [opened, synchronize, reopened, edited]", trigger.splitlines())
        self.assertIn("    branches: [main, dev]", trigger.splitlines())
        self.assertEqual(trigger.split("    paths:\n")[1].splitlines(),
                         ["      - 'infra/plane-notify/**'", "      - '.github/workflows/plane-notify-ci.yml'"])
        self.assertNotRegex(plane, r"(?m)^\s*if:")
        for command in ("fetch-depth: 2", "git ls-tree --name-only HEAD^1 -- access_provider.py",
                        'if [[ -n "$previous" ]]; then test -s access_provider.py; fi',
                        'systemd-analyze verify --man=no "${units[@]}"',
                        "docker run --rm --network none --read-only --cap-drop ALL",
                        '--security-opt no-new-privileges --user "$(id -u):$(id -g)"',
                        "python:3.14-slim python -B verify_offline.py"):
            self.assertIn(command, plane)
        runner = (ROOT / "infra/plane-notify/verify_offline.py").read_text(encoding="utf8")
        for check in ("if any(os.path.lexists(name) for name in ACCESS):",
                      "for name in ACCESS:\n            regular(name)",
                      "required.update(test_access_provider=23, test_access_publish=23)",
                      "if not result.wasSuccessful() or result.skipped or result.expectedFailures:",
                      "if passed[name] < minimum:", 'if __name__ == "__main__":\n    main()'):
            self.assertIn(check, runner)

import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

from check_settings_result import check
from classify_changes import classify, contract_jobs, plane_cards, settings_contract, skip_legacy_app
from require_new_image import require_new
from verify_inputs import kind, verify


class CurrentContractTests(TestCase):
    def test_offline_feature_scopes(self):
        for path in ("apps/ui/static/login/local-auth.js", "apps/ui/static/login/session.js",
                     "infra/web/tests/test_web01_session.py", ".github/scripts/web_session_contract.mjs"):
            self.assertIn("web_ci", classify([path]), path)
        for path in ("infra/plane-notify/regression14.py", "infra/plane-notify/test_manager.py",
                     ".github/workflows/plane-notify-ci.yml"):
            self.assertTrue(plane_cards(["README.md"] * 3100 + [path]))
            self.assertFalse(classify([path]) & {"app_image", "pipe_image", "web_image"})
        for path in ("infra/monitoring/tests/test_dns_probe.py", "infra/monitoring/rules.yml",
                     "infra/monitoring/render.py", "infra/dns/config.json"):
            self.assertEqual(contract_jobs([path]), {"monitoring"})
            self.assertFalse(plane_cards([path]))

    def test_missing_windows_contract_is_not_silently_skipped(self):
        with patch.object(Path, "is_file", return_value=False), patch("verify_inputs.subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "WinRM"):
                verify([".github/workflows/winrm-ci.yml"])
            run.assert_not_called()

    def test_settings_scope(self):
        for path in ("apps/rag_api/auth/pack_reauth.py", "apps/rag_api/adapters/rest/admin_settings.py",
                     "apps/rag_shared/auth_context.py", "tests/integration/test_api_settings.py",
                     "tests/integration/test_api_rate_limits.py", "apps/rag_pipeline/internal_sync.py",
                     "apps/ui/static/js/pack-switch.js", "db/init.sql", "requirements.txt",
                     ".github/workflows/rag-ci.yml", ".github/scripts/prepare-settings.sh"):
            self.assertTrue(settings_contract(["README.md", path]), path)
        self.assertFalse(settings_contract(["README.md", "infra/plane-notify/relay.py",
                                            ".github/scripts/discord_cards.py", "infra/app/pull-deploy.py"]))

    def test_cannot_succeed_with_missing_skipped_or_failed_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tests.xml"
            def report(cases):
                path.write_text("<testsuites><testsuite>" + cases + "</testsuite></testsuites>")
                check(path)
            with self.assertRaises(FileNotFoundError):
                check(path)
            for bad in ("", "<testcase/>" * 3, *("<testcase/>" * 4 + f"<testcase><{x}/></testcase>"
                                                 for x in ("skipped", "error", "failure"))):
                with self.assertRaises(ValueError):
                    report(bad)
            report("<testcase/>" * 4)
            with self.assertRaises(ValueError):
                check(path, reauth=True)
            report("<testcase/>" * 4 + '<testcase name="test_local_pack_reauthentication_and_audit"/>')
            check(path, reauth=True)

    def test_registration_lock_cannot_replace_settings_or_be_skipped(self):
        settings = '<testcase classname="test_api_settings"/>' * 4
        lock = ('<testcase classname="tests.integration.test_hire_locks" '
                'name="test_registration_waits_for_password_writer"></testcase>')
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "suite.xml"
            def run(body):
                report.write_text(f"<testsuite>{body}</testsuite>", encoding="utf8")
                check(report, hires=True)
            run(settings + lock)
            for rows in (settings, settings + lock * 2, settings + lock.replace("test_hire_locks", "other"),
                         '<testcase/>' * 3 + lock, settings + lock.replace("</testcase>", "<skipped/></testcase>")):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    run(rows)

    def test_registration_lock_runs_with_the_database(self):
        for path in ("apps/rag_api/auth/hires.py", "tests/integration/test_hire_locks.py"):
            self.assertTrue(settings_contract([path]))
        workflow = (Path(__file__).resolve().parents[1] / "workflows/rag-ci.yml").read_text(encoding="utf8")
        fixture = workflow.split("Exercise current settings API with disposable PostgreSQL")[1].split("      - name:")[0]
        self.assertIn("suites=(tests/integration/test_api_settings.py)", fixture)
        self.assertIn("suites+=(tests/integration/test_hire_locks.py)", fixture)
        self.assertIn('python -m pytest -q "${suites[@]}" --junitxml="$RUNNER_TEMP/settings.xml"', fixture)
        self.assertIn("--ignore=tests/integration/test_hire_locks.py", workflow)

    def test_only_web_overlay_can_skip_legacy(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request"):
            paths = ["infra/app/compose.web02-local.yml", "apps/ui/main.py",
                     "infra/reverse-proxy/app01-internal-tls.conf.example"]
            self.assertTrue(skip_legacy_app(paths))
            self.assertTrue(skip_legacy_app(paths + ["docs/server-boundaries.md", "doc/login.rst"]))
            self.assertFalse(skip_legacy_app(paths + ["docs/example.py"]))
            self.assertFalse(skip_legacy_app(paths + ["docs/server-boundaries.md", "infra/app/compose.yml"]))
            for other in ("infra/app/compose.yml", "infra/app/pull-deploy.py",
                          "infra/app/tests/test_db_profiles.py", "infra/app/tests/test_pull_deploy.py"):
                self.assertFalse(skip_legacy_app(paths + [other]))

    def test_parse_powershell_as_data(self):
        self.assertEqual(kind("infra/ad/Example.PSM1"), "powershell")
        with tempfile.TemporaryDirectory() as directory, patch("verify_inputs.subprocess.run") as run:
            file = Path(directory) / "Check.ps1"
            file.write_text("throw 'do not run this'")
            verify([str(file)])
            self.assertIn("ParseInput", run.call_args.args[0][-1])
            self.assertEqual(run.call_args.kwargs["input"], file.read_bytes())
            self.assertTrue(run.call_args.kwargs["check"])

    @patch("require_new_image.subprocess.run")
    def test_immutable_tag_probe(self, run):
        image = "ghcr.io/encore-ai-campus/mlo01-final-1team/rag-api"
        sha = "1" * 40
        tag = f"{image}:sha-{sha}"
        for code, message in [(0, ""), (1, "denied"), (1, "connection refused"),
                              (1, "no such manifest: other")]:
            run.return_value = subprocess.CompletedProcess([], code, stderr=message)
            with self.assertRaises(RuntimeError):
                require_new(image, sha)
        run.return_value = subprocess.CompletedProcess([], 1, stderr=f"no such manifest: {tag}\n")
        require_new(image, sha)
        self.assertEqual(run.call_args.args[0][-1], tag)
        for bad in (image + "/untrusted", "registry.invalid"):
            with self.assertRaises(ValueError):
                require_new(bad, sha)

    def test_pipeline_has_no_shared_cache_writer(self):
        workflows = Path(__file__).resolve().parents[1] / "workflows"
        rag, pipe = [(workflows / name).read_text(encoding="utf-8") for name in ("rag-ci.yml", "pipeline-ci.yml")]
        self.assertEqual([line.strip() for line in rag.splitlines() if "key: services-" in line],
                         [line.strip() for line in pipe.splitlines() if "key: services-" in line])
        self.assertIn("actions/cache/save@", rag)
        self.assertNotIn("actions/cache/save@", pipe)
        for name in ("rag-ci.yml", "container-publish.yml"):
            body = (workflows / name).read_text(encoding="utf-8")
            self.assertLess(body.index("require_new_image.py"), body.index("docker push"))
            self.assertLess(body.index("docker push"), body.index("gh attestation verify"))

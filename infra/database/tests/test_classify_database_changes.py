import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
from unittest import TestCase
from unittest.mock import patch

from classify_database_changes import (ADMIN_DIR, ADMIN_FILES, LOCAL_SQL, ZERO_SHA,
                                       changed_paths, classify, database_input, first_admin_scope, main)


class DatabaseChangeTests(TestCase):
    def test_registration_selects_versioned_migrations_and_first_admin(self):
        root = Path(__file__).resolve().parents[3]
        for path in ("apps/ui/account_gateway.py", "apps/ui/enrollment_entry.py",
                     "apps/ui/static/js/onboarding.js", "apps/ui/static/js/people-center.js",
                     "apps/ui/static/js/onboarding-profile.js",
                     "apps/ui/password_setup.py", "apps/ad_worker/login_id.py",
                     "apps/ad_worker/onboarding.py", "apps/rag_api/auth/hires.py"):
            with self.subTest(path=path):
                self.assertEqual(classify([path], allow_scoped=True, current_pr=True), "versioned")
                self.assertEqual(first_admin_scope([path], root), "required")
                self.assertEqual(classify([path, "infra/database/compose.yml"], allow_scoped=True,
                                          current_pr=True), "full")

    def test_personnel_and_new_scenarios_cannot_be_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lab = root / ADMIN_DIR
            lab.mkdir(parents=True)
            for name in ADMIN_FILES:
                (lab / name).write_text("pass")
            sql = root / LOCAL_SQL
            sql.parent.mkdir(parents=True)
            sql.write_text("select 1")
            self.assertEqual(first_admin_scope([ADMIN_DIR + "personnel.py"], root), "required")
            for name in ("personnel.py", "exercise_personnel.py", "exercise_reviewed.py"):
                (lab / name).unlink()
                with self.assertRaises(ValueError):
                    first_admin_scope([ADMIN_DIR + name], root)
                (lab / name).write_text("pass")
            (lab / "exercise_other.py").write_text("pass")
            with self.assertRaises(ValueError):
                first_admin_scope([ADMIN_DIR + "exercise_other.py"], root)

    def test_admin_requires_both_features_and_rejects_partial_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            changed = [ADMIN_DIR + "candidate.py"]
            self.assertEqual(first_admin_scope([LOCAL_SQL], root), "absent")
            (root / ADMIN_DIR).mkdir(parents=True)
            for name in ADMIN_FILES:
                (root / ADMIN_DIR / name).write_text("pass")
            self.assertEqual(first_admin_scope(changed, root), "waiting-for-local")
            with self.assertRaises(ValueError):
                first_admin_scope([LOCAL_SQL], root)
            sql = root / LOCAL_SQL
            sql.parent.mkdir(parents=True)
            sql.write_text("SELECT 1;")
            for path in (LOCAL_SQL, *changed, "apps/rag_api/auth/login.py", "apps/rag_shared/errors.py",
                         "infra/database/tests/rehearse-first-admin.sh", "requirements.txt"):
                self.assertEqual(first_admin_scope([path], root), "required")
            self.assertEqual(first_admin_scope(["README.md", "infra/plane-notify/relay.py"], root), "unrelated")
            (root / ADMIN_DIR / "exercise.py").unlink()
            with self.assertRaises(ValueError):
                first_admin_scope(changed, root)

    def test_admin_only_promotes_db_without_narrowing_mixed_changes(self):
        for event, paths, expected in [
            ("pull_request", [ADMIN_DIR + "candidate.py"], "versioned"),
            ("push", [ADMIN_DIR + "candidate.py"], "full"),
            ("pull_request", [ADMIN_DIR + "candidate.py", "apps/ui/main.py"], "full"),
        ]:
            self.assertEqual(classify(paths, allow_scoped=event == "pull_request", first_admin=True),
                             expected)

    def test_admin_runner_rejects_non_fixture_before_docker(self):
        runner = Path(__file__).with_name("rehearse-first-admin.sh")
        result = subprocess.run(["/bin/bash", runner, "rag-postgres", "/tmp"],
                                env={"PATH": "/no-tools"}, capture_output=True)
        self.assertEqual(result.returncode, 1)

    def test_database_and_dependent_inputs(self):
        for path in (
            "db/init.sql",
            "infra/database/migrations/v2.1/20261204_01_example.sql",
            "apps/rag_pipeline/storage.py",
            "tests/integration/test_db.py",
            ".github/workflows/database-cd.yml",
            ".github/scripts/classify_changes.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(database_input(path))

    def test_auth_contracts_reach_database(self):
        for path in (".env.example", "infra/app/.env.example", "infra/database/.env.example",
                     "infra/reverse-proxy/web01-local-auth.conf.example",
                     "infra/reverse-proxy/web02-local-auth.conf.example",
                     "infra/reverse-proxy/app01-web02-local-auth.conf.example"):
            self.assertEqual(classify([path], allow_scoped=True), "full")
        for path in ("apps/ui/templates/layout.html", "apps/ui/templates/_sidebar.html",
                     "apps/ui/templates/groupware.html", "apps/ui/templates/partials/search.html",
                     "apps/ui/templates/partials/document.html", "apps/ui/templates/new.html",
                     "apps/ui/main.py", "apps/rag_shared/image_db.py", "apps/rag_shared/db_contract_v24.py",
                     "apps/rag_api/auth/login.py", "apps/rag_shared/auth_context.py",
                     "apps/ui/templates/login.html", "apps/ui/api_client.py", "apps/ui/static/js/ui.js",
                     "apps/ui/templates/_local_login.html", "apps/ui/templates/login_entry.html",
                     "apps/ui/templates/session_unavailable.html", "apps/rag_api/adapters/rest/public.py"):
            self.assertEqual(classify([path], allow_scoped=True), "full")
        self.assertEqual(classify(["apps/ui/static/css/upmutok.css", "infra/plane-notify/relay.py"]), "none")

    def test_docs_and_unrelated_inputs(self):
        for path in ("infra/database/README.md", "infra/monitoring/render.py", "README.md"):
            with self.subTest(path=path):
                self.assertFalse(database_input(path))

    def test_current_auth_pr_never_skips_migrations_or_mixed_inputs(self):
        paths = ["apps/ui/templates/_sidebar.html", "apps/rag_api/auth/login.py",
                 "apps/rag_pipeline/auth.py", "tests/integration/test_api_settings.py"]
        for first in (True, False):
            self.assertEqual(classify(paths, allow_scoped=True, current_pr=True, first_admin=first),
                             "versioned")
            self.assertEqual(classify(paths, allow_scoped=False, current_pr=True, first_admin=first), "full")
            self.assertEqual(classify(paths, allow_scoped=True, first_admin=first), "full")
        for dependency in ("db/init.sql", "infra/database/new.py", "infra/database/compose.yml",
                           "infra/database/releases/rag-v2.4.5.json", "requirements.txt", ".env.example",
                           "apps/rag_pipeline/worker.py", "apps/rag_pipeline/auth.py.bak"):
            self.assertEqual(classify(paths + [dependency], allow_scoped=True, current_pr=True), "full")

    @patch("classify_database_changes.subprocess.check_output")
    def test_full_diff_reports_paths_on_both_sides_of_renames(self, git):
        git.return_value = b"db/old.sql\0renamed.sql\0"
        self.assertEqual(changed_paths("a" * 40, "b" * 40), ["db/old.sql", "renamed.sql"])
        self.assertIn("--no-renames", git.call_args.args[0])

    @patch("classify_database_changes.subprocess.check_output")
    def test_new_push_uses_merge_base_including_deletions(self, git):
        git.side_effect = ["a" * 40 + "\n", b"db/init.sql\0"]
        self.assertEqual(changed_paths(ZERO_SHA, "b" * 40, new_ref=True), ["db/init.sql"])
        self.assertEqual(git.call_args_list[0].args[0], ["git", "merge-base", "origin/dev", "b" * 40])
        self.assertIn("a" * 40, git.call_args.args[0])

    def test_only_allowlisted_changes_can_skip_legacy_coverage(self):
        paths = ["infra/database/migrations/v2.1/20261212_01_example.sql",
                 "infra/database/tests/contracts/20261212_01.sh",
                 "infra/rehearsal/fixtures/prepare-rag-v22-owners.sql",
                 "infra/database/tests/rehearse-versioned.sh", "apps/rag_pipeline/worker.py"]
        for path in paths:
            self.assertEqual(classify([path], allow_scoped=True), "versioned", path)
        self.assertEqual(classify(paths + ["README.md"], allow_scoped=True), "versioned")
        self.assertEqual(classify(paths), "full")
        self.assertEqual(classify(["docs/db.md", "apps/ui/index.html"]), "none")
        self.assertEqual(classify(["infra/database/migrations/v2.1/invalid.md"]), "full")
        for path in ("db/init.sql", "db/legacy/init-v1.12.sql", "infra/database/compose.yml",
                     "infra/database/schema-v2.1-roles.sql", "infra/app/verify_database.py",
                     "infra/database/tests/start-fixture.sh", "infra/database/tests/new.sh",
                     "infra/database/tests/classify_database_changes.py", "infra/release/contract.py",
                     ".github/workflows/database-ci.yml", ".github/workflows/database-cd.yml",
                     "infra/database/tests/verify-backend-service-logins.py", "requirements.txt"):
            with self.subTest(path=path):
                self.assertEqual(classify(paths + [path], allow_scoped=True), "full")

    def test_command_emits_suite_and_plan_base(self):
        for event, ref, expected in (("pull_request", "refs/pull/123/merge", "versioned"),
                                     ("push", "refs/heads/infra/example", "versioned"),
                                     ("push", "refs/heads/dev", "full"),
                                     ("merge_group", "refs/heads/gh-readonly-queue/dev", "full")):
            with self.subTest(event=event, ref=ref), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "outputs"
                env = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "GITHUB_OUTPUT": str(output),
                       "CHECK_FIRST_ADMIN": "0"}
                with (patch.dict(os.environ, env), patch("sys.argv", ["scope", "a"*40, "b"*40]),
                      patch("ci_diff.comparison_base", return_value="c"*40),
                      patch("classify_database_changes.changed_paths",
                            return_value=["infra/database/tests/contracts/20261212_01.sh"])):
                    main()
                self.assertEqual(output.read_text().splitlines(),
                                 ["database=true", f"suite={expected}", "base=" + "c"*40])

    def test_missing_base_fails_without_new_ref(self):
        with self.assertRaises(ValueError):
            changed_paths(ZERO_SHA, "b" * 40)


class RequiredJobTests(TestCase):
    """Exercise the actual required job, including errors, without a YAML dependency."""

    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[3] / ".github/workflows/database-ci.yml"
        job = path.read_text(encoding="utf-8").split("  required:\n", 1)[1]
        cls.script = textwrap.dedent(job.split("        run: |\n", 1)[1])

    def check(self, expected, scope, states, event="pull_request", ref="refs/pull/1/merge",
              result="success", admin="absent"):
        keys = ["VALIDATION", "REHEARSAL", "MIGRATIONS", "BACKEND"]
        env = dict(zip(keys, states, strict=True), SCOPE=scope, CLASSIFICATION=result, ADMIN=admin,
                   GITHUB_EVENT_NAME=event, GITHUB_REF=ref, GITHUB_STEP_SUMMARY=os.devnull)
        process = subprocess.run(["bash", "-c", self.script], env=env, capture_output=True)
        self.assertEqual(process.returncode == 0, expected, (env, process.stderr))

    def test_admin_proof_requires_migrations(self):
        for admin in ("required", "waiting-for-local", "", "unknown"):
            self.check(False, "none", ["skipped"] * 4, admin=admin)
            self.check(admin == "required", "versioned",
                       ["success", "skipped", "success", "skipped"], admin=admin)
        self.check(True, "none", ["skipped"] * 4, admin="unrelated")

    def test_exact_results_only(self):
        for suite, states in [
            ("none", ["skipped"] * 4), ("full", ["success"] * 4),
            ("versioned", ["success", "skipped", "success", "skipped"]),
        ]:
            self.check(True, suite, states)
            self.check(False, suite, states, result="failure")
            for index, expected in enumerate(states):
                for other in {"success", "skipped", "failure", "cancelled", ""} - {expected}:
                    self.check(False, suite, states[:index] + [other] + states[index + 1:])
        self.check(False, "", ["skipped"] * 4)
        self.check(False, "unknown", ["success"] * 4)

    def test_previews_only(self):
        states = ["success", "skipped", "success", "skipped"]
        self.check(True, "versioned", states, "push", "refs/heads/infra/demo")
        self.check(False, "versioned", states, "push", "refs/heads/dev")
        self.check(False, "versioned", states, "merge_group")

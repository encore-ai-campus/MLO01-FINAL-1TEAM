from pathlib import Path
from unittest import TestCase

from classify_changes import SCOPES, changed_paths, classify, database_changed


class ChangeScopeTests(TestCase):
    root = Path(__file__).resolve().parents[2]

    def test_database_scope_includes_sql_test_and_ci_inputs(self):
        for path in ("db/new.sql", "infra/database/migrations/20261203_01_example.sql",
                     "infra/database/tests/rehearse-v2.1.sh", "infra/app/verify_database.py",
                     ".github/scripts/classify_changes.py", ".github/workflows/database-ci.yml"):
            with self.subTest(path=path):
                self.assertTrue(database_changed([path]))
        self.assertFalse(database_changed(["README.md", ".plane-sync-integration-89.txt"]))

    def test_docs_discord_database_policy_and_monitoring_do_not_publish(self):
        for path in ("README.md", "apps/rag_api/README.md", "infra/app/README.md",
                     ".github/workflows/discord-notify.yml", "infra/database/pg_hba.conf.template",
                     "infra/monitoring/compose.yml"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set())

    def test_api_shared_and_bundled_ui_affect_the_image(self):
        for path in ("apps/rag_api/main.py", "apps/rag_shared/processing.py", "apps/ui/static/ui.js",
                     "requirements.txt", "infra/app/Dockerfile", ".dockerignore",
                     "infra/app/Dockerfile.dockerignore"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set(SCOPES))

    def test_changes_outside_the_image_run_only_relevant_checks(self):
        self.assertEqual(classify(["infra/app/pull-deploy.py"]), {"app_ci"})
        self.assertEqual(classify(["tests/unit/test_processing.py"]), {"rag_ci"})
        self.assertEqual(classify(["apps/rag_pipeline/worker.py"]), {"rag_ci"})
        self.assertEqual(classify(["db/legacy/init-v1.12.sql"]), {"app_ci", "rag_ci"})
        self.assertEqual(classify([".github/workflows/app-ci.yml", ".github/workflows/rag-ci.yml"]),
                         {"app_ci", "rag_ci"})

    def test_app_workflow_starts_for_db_fixture_and_classifier_pushes(self):
        workflow = (self.root / ".github/workflows/app-ci.yml").read_text(encoding="utf-8")
        push = workflow.split("  push:\n", 1)[1].split("  merge_group:", 1)[0]
        self.assertIn("- '**'", push)
        self.assertNotIn("paths-ignore:", push)
        for path in ("db/init.sql", "db/legacy/init-v1.12.sql", "infra/database/compose.yml",
                     "infra/database/schema-v2.1-roles.sql", "infra/database/v2.2/login.sql",
                     ".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), {"app_ci", "rag_ci"})

    def test_dockerfile_copy_and_context_allowlist_are_covered(self):
        app_dir = self.root / "infra/app"
        dockerfile = (app_dir / "Dockerfile").read_text(encoding="utf-8")
        self.assertEqual([line for line in dockerfile.splitlines() if line.startswith(("COPY ", "ADD "))],
                         ["COPY requirements.txt .", "COPY apps ./apps"])
        allow = {line.removeprefix("!") for line in
                 (app_dir / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
                 if line.startswith("!")}
        self.assertEqual(allow, {"requirements.txt", "apps/", "apps/rag_api/", "apps/rag_api/**",
                                 "apps/rag_shared/", "apps/rag_shared/**", "apps/ui/", "apps/ui/**"})

    def test_mixed_change_still_builds_the_image(self):
        self.assertEqual(classify(["README.md", "apps/rag_api/main.py",
                                   ".github/workflows/discord-notify.yml"]), set(SCOPES))

    def test_missing_base_does_not_silently_skip_checks(self):
        with self.assertRaises(ValueError):
            changed_paths("0" * 40, "a" * 40)

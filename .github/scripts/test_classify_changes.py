from unittest import TestCase

from classify_changes import SCOPES, changed_paths, classify


class ChangeScopeTests(TestCase):
    def test_docs_discord_database_policy_and_monitoring_do_not_publish(self):
        for path in ("README.md", "apps/rag_api/README.md", "infra/app/README.md",
                     ".github/workflows/discord-notify.yml", "infra/database/pg_hba.conf.template",
                     "infra/monitoring/compose.yml"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set())

    def test_api_shared_and_bundled_ui_affect_the_image(self):
        for path in ("apps/rag_api/main.py", "apps/rag_shared/processing.py", "apps/ui/static/ui.js",
                     "requirements.txt", "infra/app/Dockerfile", ".dockerignore"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set(SCOPES))

    def test_changes_outside_the_image_run_only_relevant_checks(self):
        self.assertEqual(classify(["infra/app/pull-deploy.py"]), {"app_ci"})
        self.assertEqual(classify(["tests/unit/test_processing.py"]), {"rag_ci"})
        self.assertEqual(classify(["apps/rag_pipeline/worker.py"]), {"rag_ci"})
        self.assertEqual(classify(["db/legacy/init-v1.12.sql"]), {"app_ci", "rag_ci"})
        self.assertEqual(classify([".github/workflows/app-ci.yml", ".github/workflows/rag-ci.yml"]),
                         {"app_ci", "rag_ci"})

    def test_mixed_change_still_builds_the_image(self):
        self.assertEqual(classify(["README.md", "apps/rag_api/main.py",
                                   ".github/workflows/discord-notify.yml"]), set(SCOPES))

    def test_missing_base_does_not_silently_skip_checks(self):
        with self.assertRaises(ValueError):
            changed_paths("0" * 40, "a" * 40)

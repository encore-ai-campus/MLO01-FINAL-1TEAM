from unittest import TestCase
from unittest.mock import patch

from classify_database_changes import ZERO_SHA, changed_paths, database_input


class DatabaseChangeTests(TestCase):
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

    def test_docs_and_unrelated_inputs(self):
        for path in ("infra/database/README.md", "infra/monitoring/render.py", "README.md"):
            with self.subTest(path=path):
                self.assertFalse(database_input(path))

    @patch("classify_database_changes.subprocess.check_output")
    def test_full_diff_reports_paths_on_both_sides_of_renames(self, git):
        git.return_value = b"db/old.sql\0renamed.sql\0"
        self.assertEqual(changed_paths("a" * 40, "b" * 40), ["db/old.sql", "renamed.sql"])
        self.assertIn("--no-renames", git.call_args.args[0])

    @patch("classify_database_changes.subprocess.check_output")
    def test_new_push_classifies_checked_out_tree(self, git):
        git.return_value = b"db/init.sql\0"
        self.assertEqual(changed_paths(ZERO_SHA, "b" * 40, new_ref=True), ["db/init.sql"])
        self.assertEqual(git.call_args.args[0][1], "ls-tree")

    def test_missing_base_fails_without_new_ref(self):
        with self.assertRaises(ValueError):
            changed_paths(ZERO_SHA, "b" * 40)

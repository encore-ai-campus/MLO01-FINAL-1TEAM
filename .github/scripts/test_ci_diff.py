import json
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

from ci_diff import changed_paths, comparison_base
from classify_changes import classify, classify_mcp


class MergeScopeTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.event = self.root / "event.json"
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request",
                                     GITHUB_EVENT_PATH=str(self.event), GITHUB_SHA="d"*40))
        self.payload("a"*40, "c"*40)

    def payload(self, base, head):
        pr = {"base": {"sha": base}, "head": {"sha": head}}
        self.event.write_text(json.dumps({"pull_request": pr}), encoding="utf-8")

    def test_pr210_merge_after_base_advanced(self):
        # Construct a real Git history without changing the runner's checkout.
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                 "-c", "commit.gpgsign=false", *args], cwd=repo, text=True
            ).strip()

        def commit(prefix, count):
            (repo / prefix).mkdir(parents=True)
            for i in range(count):
                (repo / prefix / f"{i}.py").write_text("pass\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", prefix)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "dev")
        git("commit", "--allow-empty", "-qm", "base")
        old = git("rev-parse", "HEAD")
        git("switch", "-qc", "topic")
        topic = commit("infra/plane-notify", 15)
        git("switch", "-q", "dev")
        target = commit("apps/rag_api", 35)
        git("merge", "--no-ff", "-qm", "test merge", topic)
        merge = git("rev-parse", "HEAD")
        self.payload(old, topic)
        os.environ["GITHUB_SHA"] = merge
        from contextlib import chdir
        with chdir(repo):
            self.assertEqual(len(changed_paths(old, merge)), 50)
            self.assertTrue(classify(changed_paths(old, merge)))
            base = comparison_base(old, merge)
            self.assertEqual(base, target)
            paths = changed_paths(base, merge)
            self.assertEqual(set(paths), {f"infra/plane-notify/{i}.py" for i in range(15)})
            self.assertFalse(classify(paths))
            self.assertFalse(classify_mcp(paths))
            self.payload(old, target)
            with self.assertRaises(ValueError):
                comparison_base(old, merge)

    def test_invalid_parent_count_revision_or_checkout(self):
        for row in ("d", "db", "dbcx", "dbb", "abc", "d0c"):
            with self.subTest(row=row), patch("subprocess.check_output", return_value=" ".join(c*40 for c in row)):
                with self.assertRaises(ValueError):
                    comparison_base("a"*40, "d"*40)

    def test_missing_history_or_event_fails(self):
        with patch("subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                comparison_base("a"*40, "d"*40)
        for base, head in (("", "d"), ("0", "d"), ("a", "0"), ("a", "b"), ("b", "d")):
            with self.assertRaises(ValueError):
                comparison_base(base*40, head*40)
        self.event.unlink()
        with self.assertRaises(FileNotFoundError):
            comparison_base("a"*40, "d"*40)

    def test_non_pr_push_force_push_and_merge_group_keep_event_base(self):
        for event in ("push", "merge_group"):
            os.environ["GITHUB_EVENT_NAME"] = event
            self.assertEqual(comparison_base("a"*40, "d"*40), "a"*40)

    def test_unpaginated_diff_preserves_unusual_names_and_both_sides(self):
        paths = [f"doc/{i}" for i in range(3100)] + ["apps/ui/a\nb", "outside/a\nb"]
        with patch("subprocess.check_output", return_value=("\0".join(paths)+"\0").encode()) as git:
            self.assertEqual(changed_paths("a"*40, "b"*40), paths)
            self.assertIn("--no-renames", git.call_args.args[0])
        with patch("subprocess.check_output", return_value=b"incomplete"):
            with self.assertRaises(ValueError):
                changed_paths("a"*40, "b"*40)

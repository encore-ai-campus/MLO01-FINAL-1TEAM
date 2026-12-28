import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch

from ci_diff import changed_paths, comparison_base
from classify_changes import SCOPES, classify, classify_mcp


class MergeScopeTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.event = self.root / "event.json"
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request",
                                     GITHUB_EVENT_PATH=str(self.event), GITHUB_SHA="d"*40))
        self.payload("a"*40, "c"*40)

    def payload(self, base, head, *, retarget=False):
        pr = {"base": {"sha": base, "ref": "main" if retarget else "dev"}, "head": {"sha": head}}
        event = {"action": "synchronize", "pull_request": pr}
        if retarget:
            event.update(action="edited", changes={"base": {"ref": {"from": "dev"}}})
        self.event.write_text(json.dumps(event), encoding="utf-8")

    def assert_cli_outputs(self, event_base, merge, target, services, suite):
        root = Path(__file__).resolve().parents[2]
        output = self.root / "outputs"

        def run(script):
            output.write_text("", encoding="utf-8")
            subprocess.run([sys.executable, "-B", root / script, event_base, merge],
                           env=dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_SHA=merge),
                           check=True, stdout=subprocess.PIPE)
            return output.read_text(encoding="utf-8").splitlines()

        self.assertCountEqual(run(".github/scripts/classify_changes.py"),
                              [f"{scope}={str(scope in services).lower()}" for scope in (*SCOPES, "mcp_ci")])
        self.assertCountEqual(run("infra/database/tests/classify_database_changes.py"),
                              [f"database={str(suite != 'none').lower()}", f"suite={suite}", f"base={target}"])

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
        for name in ("apps/rag_shared/old.py", "apps/ui/view.js", "db/init.sql"):
            path = repo / name
            path.parent.mkdir(parents=True)
            path.write_text(name, encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "base")
        old = git("rev-parse", "HEAD")
        git("switch", "-qc", "topic")
        topic = commit("infra/plane-notify", 15)
        git("switch", "-q", "dev")
        # Include an integration test so the stale diff also selects Database CI.
        (repo / "tests/integration").mkdir(parents=True)
        (repo / "tests/integration/test_feature.py").touch()
        target = commit("apps/rag_api", 34)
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
            self.assert_cli_outputs(old, merge, target, set(), "none")
            self.payload(old, target)
            with self.assertRaises(ValueError):
                comparison_base(old, merge)

            # Retarget to a branch that advanced again after the edited event.
            git("switch", "-q", "topic")
            git("mv", "apps/rag_shared/old.py", "outside.py")
            git("rm", "-q", "db/init.sql")
            (repo / "apps/ui/view.js").write_text("changed", encoding="utf-8")
            git("commit", "-qam", "move, delete and modify")
            revision = git("rev-parse", "HEAD")
            git("switch", "-qc", "main", target)
            main = commit("infra/database/tests", 1)
            git("merge", "--no-ff", "-qm", "retarget", revision)
            updated = git("rev-parse", "HEAD")
            self.payload(target, revision, retarget=True)
            self.assertEqual(set(changed_paths(main, updated)) - set(paths),
                             {"apps/rag_shared/old.py", "outside.py", "db/init.sql", "apps/ui/view.js"})
            self.assert_cli_outputs(target, updated, main, {*SCOPES, "mcp_ci"}, "full")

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

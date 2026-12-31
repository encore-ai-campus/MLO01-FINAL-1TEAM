import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import check_app_ci
from check_app_ci import check, get, wait


# Independent expectation, never derived from the publication guard.
EXPECTED = ("scope", "upgrade", "legacy (v2.1)", "legacy (v2.2)", "validate")


SHA = "a" * 40
REPO = "example/project"


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.run_data = dict(id=25, run_attempt=2, head_sha=SHA, status="completed",
                             conclusion="success", event="push", head_branch="dev",
                             path=".github/workflows/app-ci.yml",
                             repository=dict(full_name=REPO), head_repository=dict(full_name=REPO))
        self.jobs = [dict(name=n, status="completed", conclusion="success", head_sha=SHA,
                          run_id=25, run_attempt=2) for n in EXPECTED]
        self.latest = self.run_data.copy()

    def fetch(self, path):
        if path == f"workflows/app-ci.yml/runs?branch=dev&event=push&head_sha={SHA}&per_page=2":
            return dict(total_count=1, workflow_runs=[self.run_data])
        if path == "runs/25/attempts/2/jobs?per_page=100":
            return dict(total_count=len(self.jobs), jobs=self.jobs)
        self.assertEqual(path, "runs/25")
        return self.latest

    def test_entry_point_uses_current_sha(self):
        with patch.dict("os.environ", GITHUB_SHA=SHA, GITHUB_REPOSITORY=REPO), \
                patch("subprocess.check_output", return_value=b"{}") as api:
            with self.assertRaises(KeyError):
                runpy.run_path(check_app_ci.__file__, run_name="__main__")
        self.assertIn(f"head_sha={SHA}&", api.call_args.args[0][-1])

    def test_api_timeout(self):
        with patch("subprocess.check_output", return_value=b"{}") as api:
            get("example")
        self.assertEqual(api.call_args.kwargs["timeout"], 20)

    def test_invalid_sha_stops_before_lookup(self):
        for sha in (SHA[:-1], SHA + "0", "z" * 40, "dev"):
            lookup = Mock()
            with self.assertRaises(SystemExit):
                wait(REPO, sha, lookup)
            lookup.assert_not_called()

    def test_truncated_page(self):
        def truncated(path):
            data = self.fetch(path)
            if "jobs" in data:
                data["total_count"] += 1
            return data
        with self.assertRaises(SystemExit):
            check(REPO, SHA, truncated)

    def test_success(self):
        self.assertEqual(check(REPO, SHA, self.fetch), (25, 2))

    def test_only_dev_push(self):
        for key, value in dict(path="other", head_branch="main", head_sha="b" * 40,
                               event="pull_request", conclusion="failure",
                               head_repository=dict(full_name="fork/project")).items():
            with self.subTest(key=key), self.assertRaises(SystemExit):
                check(REPO, SHA, lambda _: dict(total_count=1, workflow_runs=[
                    {**self.run_data, key: value}]))

    def test_require_all_five_jobs_on_same_attempt(self):
        for job in list(self.jobs):
            for key, value in [("conclusion", state) for state in
                               ("cancelled", "failure", "skipped", None)] + [
                                   ("head_sha", "other"), ("run_id", 12), ("run_attempt", 1)]:
                with self.subTest(job=job["name"], key=key, value=value):
                    saved = job[key]
                    job[key] = value
                    with self.assertRaises(SystemExit):
                        check(REPO, SHA, self.fetch)
                    job[key] = saved
            self.jobs.remove(job)
            with self.assertRaises(SystemExit):
                check(REPO, SHA, self.fetch)
            self.jobs.extend([job, job])
            with self.assertRaises(SystemExit):
                check(REPO, SHA, self.fetch)
            self.jobs.pop()

    def test_rerun_during_inspection(self):
        self.latest.update(run_attempt=3)
        with self.assertRaises(SystemExit):
            check(REPO, SHA, self.fetch)

    def test_ambiguous_and_unavailable(self):
        with self.assertRaises(SystemExit):
            check(REPO, SHA, lambda _: dict(total_count=2, workflow_runs=[self.run_data] * 2))
        with self.assertRaises(TimeoutError):
            check(REPO, SHA, Mock(side_effect=TimeoutError))

    def test_pending_is_bounded(self):
        self.run_data["status"] = "in_progress"
        self.assertIsNone(check(REPO, SHA, self.fetch))
        pause = Mock()
        wait(REPO, SHA, Mock(side_effect=[None, (25, 2)]), pause)
        pause.assert_called_once_with(10)
        with self.assertRaises(SystemExit):
            wait(REPO, SHA, Mock(return_value=None), pause)

    def test_gate_inside_publish_step(self):
        workflow = Path(__file__).resolve().parents[1] / "workflows/rag-ci.yml"
        job = workflow.read_text(encoding="utf8").split("\n  publish-app:\n")[1]
        for guard in ("needs: unit-test", "github.ref_protected", "github.event_name == 'push'",
                      "github.ref == 'refs/heads/dev'", "needs.unit-test.outputs.app_image == 'true'",
                      "actions: read", "cancel-in-progress: false"):
            self.assertIn(guard, job)
        self.assertNotIn("continue-on-error", job)
        step = job.split("name: Push verified image to GHCR")[1].split("- name:")[0]
        self.assertNotRegex(step, r"(?m)^\s*if:")
        self.assertIn("set -euo pipefail\n          GH_TOKEN=\"$GHCR_TOKEN\" python3 -I .github/scripts/check_app_ci.py\n", step)
        self.assertLess(job.index("check_app_ci.py"), job.index("docker login"))
        self.assertLess(job.index("check_app_ci.py"), job.index("docker push"))

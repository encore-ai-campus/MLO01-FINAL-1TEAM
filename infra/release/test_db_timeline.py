from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import subprocess
from unittest import TestCase
from unittest.mock import patch

from . import db_timeline as timeline


RUNS = ("101", "102", "103")


def sample():
    pages = [{"protected": True}]
    times = iter([(0, 4), (6, 8), (18, 23), (38, 39), (47, 51)])
    for run_id, (workflow, names) in enumerate((
        ("release.yml", ["publish"]),
        ("release-approval.yml", ["preflight", "authorize"]),
        ("release-receipts.yml", ["preflight", "issue"]),
    ), start=101):
        base = dict(head_sha="a" * 40, head_branch="dev", run_attempt=1, status="completed", conclusion="success")
        pages.append(dict(base, id=run_id, path=f".github/workflows/{workflow}", event="workflow_dispatch",
                          repository={"full_name": timeline.REPO}, head_repository={"full_name": timeline.REPO}))
        jobs = []
        for name in names:
            start, end = next(times)
            jobs.append(dict(base, name=name, run_id=run_id, started_at=f"2026-12-10T08:00:{start:02d}Z",
                             completed_at=f"2026-12-10T08:00:{end:02d}Z"))
        pages.append({"total_count": len(jobs), "jobs": jobs[::-1]})
    return pages


class TimelineTests(TestCase):
    def test_separates_job_durations_and_unattributed_intervals(self):
        with patch.object(timeline, "github", side_effect=sample()) as api:
            report = timeline.report(RUNS)
        self.assertIn("Elapsed 51s | Jobs 16s | Unattributed 35s", report)
        self.assertIn("Unattributed gap: 10s\nauthorization/authorize: 5s", report)
        self.assertIn("Unattributed gap: 15s\nreceipt/preflight: 1s", report)
        self.assertIn("No verification of approvals", report)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["branches/dev"] + [
            f"actions/runs/{run_id}{suffix}" for run_id in RUNS
            for suffix in ("", "/attempts/1/jobs?per_page=100")
        ])

    def test_rejects_ambiguous_run_and_job_metadata(self):
        for index, changes in (
            (0, {"protected": False}), (1, {"id": 102}), (1, {"event": "push"}),
            (1, {"repository": {"full_name": "untrusted/fork"}}), (3, {"head_branch": "main"}),
            (3, {"path": ".github/workflows/release.yml"}), (3, {"head_sha": "b" * 40}),
            (5, {"head_repository": {"full_name": "untrusted/fork"}}), (5, {"run_attempt": 2}),
            (5, {"status": "waiting"}), (5, {"conclusion": "cancelled"}), (6, {"total_count": 3}),
        ):
            pages = sample()
            pages[index].update(changes)
            with self.subTest(changes=changes), patch.object(timeline, "github", side_effect=pages):
                self.assertRaises(ValueError, timeline.report, RUNS)
        for changes in (
            {"run_id": 101}, {"run_attempt": 2}, {"head_sha": "b" * 40}, {"name": "preflight"},
            {"conclusion": "skipped"}, {"completed_at": "2026-12-10T08:00:00Z"},
            {"started_at": "2026-12-10T08:00:01Z"}, {"started_at": "invalid"},
        ):
            pages = sample()
            pages[4]["jobs"][0].update(changes)
            with self.subTest(changes=changes), patch.object(timeline, "github", side_effect=pages):
                self.assertRaises(ValueError, timeline.report, RUNS)

    def test_rejects_invalid_ids_before_request(self):
        with patch.object(timeline, "github") as api:
            for value in ("", "0", "-1", "0/attempts", "１２", "102", "1?foo=bar"):
                self.assertRaises(ValueError, timeline.report, (value, "102", "103"))
            api.assert_not_called()

    def test_cli_is_get_only_and_never_echoes_api_errors(self):
        err, out = StringIO(), StringIO()
        failure = subprocess.CalledProcessError(1, ["gh", "api", "secret"], stderr=b"secret")
        with patch("sys.argv", ["db_timeline", *RUNS]), patch.object(
            subprocess, "run", side_effect=failure
        ) as run, redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit):
            timeline.main()
        self.assertEqual(run.call_args.args[0], [
            "gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{timeline.REPO}/branches/dev",
        ])
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("secret", err.getvalue())

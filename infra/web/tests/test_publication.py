"""Run the dispatch guard without a registry, secrets or deployment access."""
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"


class Publication(unittest.TestCase):
    def test_dispatch_requires_protected_dev_and_exact_reviewed_sha(self):
        workflow = (WORKFLOWS / "web-ci.yml").read_text(encoding="utf8")
        body = workflow.split("id: scope", 1)[1].split("run: |", 1)[1].split("\n      - ", 1)[0]
        sha = "a" * 40
        for branch, protected, expected, ok in [
            ("dev", "true", sha, True), ("main", "true", sha, False),
            ("dev", "false", sha, False), ("dev", "true", "", False),
            ("dev", "true", "b" * 40, False), ("dev", "true", sha[:8], False),
        ]:
            with self.subTest(branch=branch, protected=protected, expected=expected), tempfile.TemporaryDirectory() as d:
                out = Path(d) / "outputs"
                result = subprocess.run([shutil.which("bash") or "bash", "-eu", "-c", textwrap.dedent(body)], capture_output=True,
                                        env=dict(os.environ, GITHUB_OUTPUT=out.as_posix(), EXPECTED_SHA=expected,
                                                 GITHUB_SHA=sha, GITHUB_REF="refs/heads/" + branch,
                                                 PROTECTED=protected, GITHUB_EVENT_NAME="workflow_dispatch"))
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                self.assertEqual(out.exists(), ok)
                if ok:
                    self.assertEqual(out.read_text().splitlines(), ["web_image=true", "web_ci=true"])

    def test_both_publish_gates_and_provenance(self):
        caller = (WORKFLOWS / "web-ci.yml").read_text(encoding="utf8")
        publisher = (WORKFLOWS / "container-publish.yml").read_text(encoding="utf8")
        self.assertIn("needs.validate.outputs.web_image == 'true'", caller)
        for workflow in (caller, publisher):
            gate = workflow.split("  publish:", 1)[1].split("permissions:", 1)[0]
            self.assertIn("github.event_name == 'push'", gate)
            self.assertIn("!github.event.forced", gate)
            self.assertIn("github.ref == 'refs/heads/dev' && github.ref_protected",
                          gate.split("github.event_name == 'workflow_dispatch'", 1)[1])
            self.assertIn("expected_sha == github.sha", gate)
        self.assertIn("--deny-self-hosted-runners", publisher)
        self.assertIn("gh attestation verify", publisher)

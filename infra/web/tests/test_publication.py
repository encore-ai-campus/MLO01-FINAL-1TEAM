"""Run the dispatch guard without a registry, secrets or deployment access."""
import os
import sys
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
            ("dev", "true", sha.upper(), False), ("dev", "true", sha[:-1], False),
            ("dev", "true", sha + "a", False), ("dev", "true", sha + " ", False),
            ("dev", "true", sha + "\n", False), ("topic", "true", sha, False),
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

    def test_summary_distinguishes_validation_from_publication(self):
        workflow = (WORKFLOWS / "web-ci.yml").read_text(encoding="utf8")
        step = workflow.split("Record WEB publication scope", 1)[1].split("\n  publish:", 1)[0]
        self.assertIn("shell: python", step)
        for field in ("forced", "created", "deleted"):
            self.assertIn("github.event." + field, step)
        code = textwrap.dedent(step.split("run: |", 1)[1])
        defaults = dict(GITHUB_REPOSITORY="encore-ai-campus/MLO01-FINAL-1TEAM",
                        GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/dev",
                        VALIDATED="success", PROTECTED="true", IN_SCOPE="true",
                        FORCED="false", CREATED="false", DELETED="false")
        for change, expected in [
            ({}, "eligible"), ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, "eligible"),
            ({"GITHUB_EVENT_NAME": "pull_request"}, "validation-only event"),
            ({"GITHUB_EVENT_NAME": "merge_group"}, "validation-only event"),
            ({"GITHUB_REF": "refs/heads/main"}, "not the dev branch"),
            ({"GITHUB_REPOSITORY": "example/fork"}, "outside the release repository"),
            ({"PROTECTED": "false"}, "unprotected ref"),
            ({"FORCED": "true"}, "forced push"), ({"CREATED": "true"}, "branch creation"),
            ({"DELETED": "true"}, "branch deletion"),
            ({"IN_SCOPE": "false"}, "no WEB image inputs changed"),
            ({"VALIDATED": "failure"}, "validation failed"),
        ]:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                summary = Path(d) / "summary"
                env = dict(os.environ, **(defaults | change), GITHUB_STEP_SUMMARY=str(summary))
                subprocess.run([sys.executable, "-I", "-c", code], env=env, check=True)
                actual = summary.read_text(encoding="utf8")
                self.assertIn(expected, actual)
                self.assertEqual("skipped" in actual, expected != "eligible")

    def test_ci_and_publish_use_same_web_smoke(self):
        caller = (WORKFLOWS / "web-ci.yml").read_text(encoding="utf8")
        publisher = (WORKFLOWS / "container-publish.yml").read_text(encoding="utf8")
        smoke = publisher.split("web)", 1)[1].split("smoke='", 1)[1].split("'", 1)[0]
        self.assertIn("python -c '" + smoke + "'", caller)
        for module in ("rag_api", "asyncpg", "rag_pipeline"):
            self.assertIn('"' + module + '"', smoke)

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

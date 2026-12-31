"""Regression checks for the hosted APP fan-out and its failure propagation."""
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]
APP = (ROOT / ".github/workflows/app-ci.yml").read_text(encoding="utf8")


RAG = (ROOT / ".github/workflows/rag-ci.yml").read_text(encoding="utf8")
BUILD = ROOT / ".github/scripts/build_rehearsal_images.sh"


class Rehearsals(TestCase):
    def test_archived_matrix_and_shared_image_contract(self):
        section = APP.split("\n  legacy:\n")[1].split("\n  validate:\n")[0]
        self.assertIn("fail-fast: false", section)
        matrix = re.search(r"contract: \[([^]]+)\]", section)[1].split(", ")
        self.assertCountEqual(matrix, ["v2.2", "v2.1"])
        for version in matrix:
            condition = f"matrix.contract == '{version}'"
            self.assertEqual(section.count(condition), 1)
            step = section.split(condition)[1].split("- name:")[0]
            self.assertIn("bash infra/app/tests/rehearse-deploy.sh " + version + "\n", step)
            self.assertIn("if: needs.scope.outputs.skip_legacy_app != 'true' && " + condition + "\n", section)
        self.assertIn("needs: [scope, upgrade, legacy]", APP)
        upgrade = APP.split("\n  upgrade:\n")[1].split("\n  legacy:")[0]
        for mode, op in (("with-legacy", "!="), ("current-only", "==")):
            command = f"run: bash .github/scripts/build_rehearsal_images.sh {mode}\n"
            self.assertEqual(upgrade.count(command), 1)
            self.assertIn(f"if: needs.scope.outputs.skip_legacy_app {op} 'true'\n        " + command, upgrade)
        for section in (APP, RAG):
            self.assertNotRegex(section, r"(?m)^\s*(?:- )?continue-on-error\s*:")
            self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", section)

    def test_validation_wiring(self):
        job = APP.split("\n  validate:\n")[1].split("\n  monitoring:")[0]
        self.assertIn("      always() && (github.event_name != 'pull_request' || !cancelled()) &&\n", job)
        self.assertIn("      (needs.scope.result != 'success' || needs.scope.outputs.app_ci != 'false')\n", job)
        for var, source in (("SCOPE", "scope.result"), ("SELECTED", "scope.outputs.app_ci"),
                            ("UPGRADE", "upgrade.result"), ("LEGACY", "legacy.result"),
                            ("SKIP_LEGACY", "scope.outputs.skip_legacy_app")):
            self.assertIn("          " + var + ": ${{ needs." + source + " }}\n", job)
        build = BUILD.read_text(encoding="utf8").splitlines()
        self.assertIn("    bash infra/app/verify-image.sh rag-api:ci || images=$?", build)
        self.assertIn("    python3 -m unittest discover -s infra/app/tests -v || images=$?", build)
        self.assertIn("    bash infra/app/tests/rehearse-deploy.sh v1.12 || legacy=$?", build)
        self.assertIn("        bash infra/database/tests/rehearse-versioned.sh --worker upgrade", build)

    def test_rag_required_job_and_parallel_invocation(self):
        unit = RAG.split("\n  unit-test:\n")[1].split("\n  mcp-contract:")[0]
        self.assertIn("    name: RAG 시험\n    needs: classify\n", unit)
        self.assertIn("    if: always() && (github.event_name != 'pull_request' || !cancelled())\n", unit)
        self.assertIn("          SCOPE: ${{ needs.classify.result }}\n", unit)
        self.assertIn('          pytest -p ci_profile -q -n "$workers" --dist=loadfile --max-worker-restart=0 "${args[@]}"\n', unit)
        for command, flag in (("pytest -p ci_profile", "rag_ci"), ("check_settings_result.py", "settings_ci")):
            steps = [step for step in unit.split("\n      - ") if command in step]
            self.assertEqual(len(steps), 1)
            self.assertEqual(re.findall(r"^        if: (.*)$", steps[0], re.M),
                             [f"needs.classify.outputs.{flag} == 'true'"])
        self.assertIn('          python .github/scripts/check_settings_result.py "$RUNNER_TEMP/settings.xml"\n', unit)
        self.assertIn("          [[ $SCOPE == success ]]\n", unit)
        guard = dedent(unit.split("run: |\n", 1)[1].split("\n      - uses:", 1)[0])
        flags = dict(SCOPE="success", RAG="true", MCP="true", SETTINGS="true", IMAGE="true")
        for case, ok in [({}, True), (dict(SCOPE="failure"), False), (dict(RAG=""), False),
                         (dict(RAG="false"), False), (dict(MCP=""), False),
                         (dict(RAG="false", IMAGE="false", SETTINGS="false"), True)]:
            check = subprocess.run(["bash", "-c", guard], env={**os.environ, **flags, **case})
            self.assertEqual(check.returncode == 0, ok, case)
        self.assertIn("    needs: classify\n    if: needs.classify.outputs.mcp_ci == 'true'", RAG)
        self.assertIn("needs.unit-test.outputs.app_image == 'true'", RAG)

    def test_join_rejects_missing_failed_or_cancelled_checks(self):
        job = APP.split("\n  validate:\n")[1].split("\n  monitoring:")[0]
        script = dedent(job.split("run: |\n")[1])
        success = dict(SCOPE="success", SELECTED="true", UPGRADE="success",
                       SKIP_LEGACY="false", LEGACY="success")
        for skip in ("false", "true"):
            values = {**success, "SKIP_LEGACY": skip, "LEGACY": "skipped" if skip == "true" else "success"}
            for key in values:
                for result in ("success", "failure", "cancelled", "skipped", "", "true", "false"):
                    with self.subTest(skip=skip, key=key, result=result):
                        ret = subprocess.run(["bash", "-c", script], capture_output=True,
                                             env={**os.environ, **values, key: result})
                        self.assertEqual(ret.returncode == 0, result == values[key])

    def test_upgrade_and_images_propagate_all_failures(self):
        # No daemon or service. Run the real coordinator with synthetic dependencies.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("infra/database/tests", "infra/app/tests", "apps/rag_shared"):
                (root / folder).mkdir(parents=True, exist_ok=True)
            (root / "infra/database/compose.yml").write_text("image: pg@sha256:" + "1" * 64 + "\n")
            (root / "apps/rag_shared/image_db.py").write_text('print("test")')
            docker = root / "docker"
            docker.write_text("""#!/usr/bin/env bash
case "$*" in
  pull*) target=postgres ;;
  *rag-api:ci*) target=APP ;;
  *upmutok-pipe:db-ci*) target=PIPE ;;
  *) exit 99 ;;
esac
[[ $FAIL != "$target" ]] || exit 17
""", encoding="utf8")
            docker.chmod(0o700)
            (root / "infra/app/tests/test_probe.py").write_text(
                'import os, unittest\nclass Probe(unittest.TestCase):\n'
                '    def test_probe(self): self.assertNotEqual(os.environ["FAIL"], "tests")\n')
            (root / "infra/app/tests/rehearse-deploy.sh").write_text('echo consumer; [[ $FAIL != legacy ]]')
            (root / "infra/app/verify-image.sh").write_text('[[ $FAIL != verify ]]')
            replay = (ROOT / "infra/database/tests/rehearse-versioned.sh").read_text(encoding="utf8")
            gate = replay[replay.index('    if [[ -n ${APP_CI_IMAGE_GATE:-}'):replay.index(
                '    bash infra/database/tests/verify-v24-app-container.sh')]
            (root / "infra/database/tests/rehearse-versioned.sh").write_text(
                'set -eu\nsleep() { command sleep 0.02; }\n: "${APP_CI_IMAGE_GATE:?}"\n'
                ': "${APP_REHEARSAL_V24_IMAGE:?}" "${PIPE_REHEARSAL_V24_IMAGE:?}"\n' + gate + 'echo role-probes; [[ $FAIL != upgrade ]]\n')
            for fail in ("", "postgres", "APP", "PIPE", "verify", "tests", "legacy", "upgrade"):
                for mode in ("with-legacy", "current-only"):
                    with self.subTest(fail=fail, mode=mode):
                        run = subprocess.run(["bash", str(BUILD), mode], cwd=root,
                                             capture_output=True, text=True, timeout=15,
                                             env={**os.environ, "FAIL": fail,
                                                  "PATH": tmp + os.pathsep + os.environ["PATH"]})
                        self.assertEqual(run.returncode == 0, not fail or
                                         (mode == "current-only" and fail == "legacy"), run.stderr)
                        self.assertCountEqual(re.findall(r"Rehearsal image (\w+):", run.stdout),
                                              ["postgres", "APP", "PIPE"])
                        self.assertEqual("role-probes" in run.stdout, fail in ("", "upgrade", "legacy"))
                        if not fail:
                            self.assertEqual("consumer" in run.stdout, mode == "with-legacy")

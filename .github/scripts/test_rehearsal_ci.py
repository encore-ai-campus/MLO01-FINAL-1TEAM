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
            self.assertIn("bash infra/app/tests/rehearse-deploy.sh " + version, step)
        self.assertIn("needs: [scope, upgrade, legacy]", APP)
        upgrade = APP.split("\n  upgrade:\n")[1].split("\n  legacy:")[0]
        self.assertIn("build_rehearsal_images.sh", upgrade)
        self.assertIn("rehearse-deploy.sh v1.12", upgrade)
        self.assertEqual(upgrade.count("rehearse-versioned.sh --worker upgrade"), 2)

    def test_either_consumer_failure_blocks_the_upgrade(self):
        step = APP.split("      - name: Rehearse the existing v1.12")[1].split("\n  legacy:")[0]
        script = dedent(step.split("run: |\n")[1])
        # Stub only the two fixture processes, preserving the actual waits.
        stub = """bash() {
            case "$1" in
                infra/app/tests/rehearse-deploy.sh) return "$OLD" ;;
                infra/database/tests/rehearse-versioned.sh) return "$NEW" ;;
                *) return 99 ;;
            esac
        }
        """
        for old, new in (("0", "0"), ("0", "1"), ("2", "0"), ("2", "1")):
            ret = subprocess.run(["bash", "-c", stub + script], capture_output=True,
                                 env={**os.environ, "OLD": old, "NEW": new})
            self.assertEqual(ret.returncode == 0, old == new == "0")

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

    def test_every_image_error_reaches_the_job(self):
        # Stub Docker even on hosts with a live daemon.
        with TemporaryDirectory() as tmp:
            docker = Path(tmp, "docker")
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
            for fail in ("", "postgres", "APP", "PIPE"):
                run = subprocess.run(["bash", ".github/scripts/build_rehearsal_images.sh"],
                                     cwd=ROOT, capture_output=True, text=True,
                                     env={**os.environ, "FAIL": fail, "PATH": tmp + os.pathsep + os.environ["PATH"]})
                self.assertEqual(run.returncode, 17 if fail else 0, run.stderr)
                self.assertCountEqual(re.findall("Rehearsal image (\\w+):", run.stdout),
                                      ["postgres", "APP", "PIPE"])

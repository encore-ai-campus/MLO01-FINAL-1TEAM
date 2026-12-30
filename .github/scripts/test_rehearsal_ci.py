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
    def test_each_consumer_has_one_runner_and_matching_command(self):
        section = APP.split("\n  legacy:\n")[1].split("\n  validate:\n")[0]
        self.assertIn("fail-fast: false", section)
        matrix = re.search(r"contract: \[([^]]+)\]", section)[1].split(", ")
        self.assertCountEqual(matrix, ["v1.12", "v2.2", "v2.1"])
        for version in matrix:
            condition = f"matrix.contract == '{version}'"
            self.assertEqual(section.count(condition), 1)
            step = section.split(condition)[1].split("- name:")[0]
            self.assertIn("bash infra/app/tests/rehearse-deploy.sh " + version, step)
        self.assertIn("needs: [scope, upgrade, legacy]", APP)
        self.assertIn("rehearse-versioned.sh --worker upgrade", APP)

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

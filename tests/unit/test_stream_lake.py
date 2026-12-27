"""스트리밍이 레이크의 자리를 잘못 잡은 채 뜨지 않는지(`lake.sh`). 실제로 쌓는 것은 `tests/streaming/e2e.py`."""
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "apps" / "rag_stream" / "lake.sh"


def _start(**env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", f". {SCRIPT}; umask"], env={"PATH": "/usr/bin:/bin", "FLINK_PROPERTIES": "s3.access-key: \ns3.secret-key: \n"} | env,
                          capture_output=True, text=True)


@pytest.mark.parametrize("env, message", [
    ({}, "s3://<버킷> 이나"),
    ({"LINEAGE_LAKE_URL": "s3://"}, "s3://<버킷> 이나"),
    ({"LINEAGE_LAKE_URL": "/mnt/lake"}, "s3://<버킷> 이나"),
    ({"LINEAGE_LAKE_URL": "s3://lake"}, "LINEAGE_S3_ACCESS_KEY"),
    ({"LINEAGE_LAKE_URL": "file:///nowhere/lake"}, ".rag-store"),
    ({"LINEAGE_LAKE_URL": "file:///nowhere/lake", "LINEAGE_LAKE_BUCKET": "lake"}, "하나만"),
])
def test_wrong_lake_does_not_start(env, message):
    done = _start(**env)
    assert done.returncode == 1 and message in done.stderr and done.stdout == ""


def test_folder_needs_its_marker_and_lets_the_group_delete(tmp_path):
    (tmp_path / ".rag-store").write_text("original\n")
    assert _start(LINEAGE_LAKE_URL=f"file://{tmp_path}").returncode == 1  # 다른 공간의 폴더
    (tmp_path / ".rag-store").write_text("lineage\n시험 설치\n")
    done = _start(LINEAGE_LAKE_URL=f"file://{tmp_path}")  # S3 열쇠 없이
    assert (done.returncode, done.stdout.strip()) == (0, "0002")


def test_bucket_starts_with_its_keys():
    done = _start(LINEAGE_LAKE_URL="s3://lake", LINEAGE_LAKE_BUCKET="lake", FLINK_PROPERTIES="s3.access-key: a\ns3.secret-key: b\n")
    assert done.returncode == 0, done.stderr

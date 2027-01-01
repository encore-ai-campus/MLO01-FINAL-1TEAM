"""스트리밍이 레이크의 자리를 잘못 잡은 채 뜨지 않는지(`lake.sh`). 실제로 쌓는 것은 `tests/streaming/e2e.py`."""
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "apps" / "rag_stream" / "lake.sh"
HISTORY = SCRIPT.with_name("history.sh")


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


@pytest.mark.parametrize("fails, code, lines, runs", [(0, 0, ["2026-12-20 00:00:00\treceived"], 1), (1, 0, ["2026-12-20 00:00:00\treceived"], 2), (2, 1, [], 2)])
def test_history_reads_once_more_and_never_looks_empty_when_it_failed(tmp_path, fails, code, lines, runs):
    """합치는 동안 읽던 파일이 없어지면 앞의 읽기는 실패함. 반만 읽은 줄은 내지 않음."""
    (tmp_path / ".rag-store").write_text("lineage\n")
    flink = tmp_path / "flink"
    flink.write_text(f"""#!/bin/bash
echo run >> {tmp_path}/runs
if (( $(wc -l < {tmp_path}/runs) <= {fails} )); then printf 'half\\tline\\n'; exit 1; fi
echo 'Job has been submitted'; printf '2026-12-20 00:00:00\\treceived\\n'
""")
    flink.chmod(0o755)
    text = HISTORY.read_text(encoding="utf-8").replace("/opt/rag/rag_stream/lake.sh", str(SCRIPT))
    done = subprocess.run(["bash", "-c", text, "history.sh", "IT-FIN-001"], capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "LINEAGE_LAKE_URL": f"file://{tmp_path}"})
    assert (done.returncode, done.stdout.splitlines()) == (code, lines), done.stderr
    assert len((tmp_path / "runs").read_text().splitlines()) == runs and ("읽지 못했습니다" in done.stderr) == bool(code)


def test_an_empty_lake_is_not_a_failure(tmp_path):
    (tmp_path / ".rag-store").write_text("lineage\n")
    (tmp_path / "flink").write_text("#!/bin/bash\necho Job\necho empty-lake\n")
    (tmp_path / "flink").chmod(0o755)
    text = HISTORY.read_text(encoding="utf-8").replace("/opt/rag/rag_stream/lake.sh", str(SCRIPT))
    done = subprocess.run(["bash", "-c", text, "history.sh", "IT-FIN-001"], capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "LINEAGE_LAKE_URL": f"file://{tmp_path}"})
    assert (done.returncode, done.stdout) == (0, "") and "아직 아무것도 쌓이지 않았습니다" in done.stderr

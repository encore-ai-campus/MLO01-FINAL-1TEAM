"""끝까지 도는 확인의 바탕: 시험 DB 에 스트리밍을 켜고 참고 설치본(compose.yml)을 띄움. CI 에서 돌지 않음.

필요한 환경 변수: RAG_TEST_DATABASE_URL(슈퍼유저, wal_level = logical 이고 max_slot_wal_keep_size 에 한도가 있는 PG 17) · RAG_INIT_SQL ·
RAG_RECOVERY_S3 · V23_HTTP_PORT · AWS_ACCESS_KEY_ID · AWS_SECRET_ACCESS_KEY(이 컴퓨터의 일회용 RustFS) · EMBED_TOKENIZER_PATH · RAG_STREAM_IMAGE.
"""
import json
import os
import re
import secrets
import subprocess
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).parents[2]
STREAM = ROOT / "apps" / "rag_stream"
SERVICES = ("kafka", "connect", "jobmanager", "taskmanager")
CONNECT = "http://127.0.0.1:18093"
READER_LIMIT = "300m"


def quiet(*command: str, **options) -> str:
    done = subprocess.run(command, capture_output=True, text=True, **options)
    if done.returncode:
        raise RuntimeError(f"{command[:4]} … {done.returncode}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
    return done.stdout


def wait(what: str, look, *, seconds: float = 90, every: float = 1.0):
    """`look()` 이 참을 돌려줄 때까지. (값, 걸린 초)"""
    began = time.monotonic()
    while True:
        if found := look():
            return found, time.monotonic() - began
        if time.monotonic() - began > seconds:
            raise TimeoutError(f"{what}: {seconds:g}초 안에 되지 않음")
        time.sleep(every)


class Stack:
    def __init__(self, db_name: str, db_port: int, bucket: str | None, passwords: dict[str, str]):
        """`bucket` 이 없으면 레이크를 참고 설치본의 볼륨 `lake` 에 둠(S3 열쇠 없이). NFS 로 돌리려면 `E2E_COMPOSE` 로 그 볼륨을 바꾸는 파일을 더함."""
        s3_port = os.environ["V23_HTTP_PORT"]
        self.passwords = passwords
        self.env = os.environ | {
            "RAG_CDC_HOST": "host.docker.internal", "RAG_CDC_PORT": str(db_port), "RAG_CDC_DB": db_name, "CONNECT_PORT": CONNECT.rpartition(":")[2],
            "RAG_CDC_PASSWORD": passwords["rag_cdc"], "RAG_OPS_PASSWORD": passwords["rag_ops_writer"],
            "LINEAGE_CHECKPOINT_INTERVAL": "10s"} | ({"LINEAGE_LAKE_URL": "file:///lake"} if bucket is None else {
                "LINEAGE_LAKE_BUCKET": bucket, "S3_PATH_STYLE": "true", "S3_ENDPOINT_URL": f"http://host.docker.internal:{s3_port}",
                "LINEAGE_S3_ACCESS_KEY": os.environ["AWS_ACCESS_KEY_ID"], "LINEAGE_S3_SECRET_KEY": os.environ["AWS_SECRET_ACCESS_KEY"]})
        self.files = [str(STREAM / "compose.yml"), *filter(None, [os.environ.get("E2E_COMPOSE")])]
        self.in_folder = bucket is None
        self.most: Counter = Counter()
        self._watching = True

    def compose(self, *arguments: str) -> str:
        return quiet("docker", "compose", "-p", "rag-stream-e2e", *(word for file in self.files for word in ("-f", file)), *arguments, env=self.env)

    def up(self) -> None:
        if self.in_folder:  # 설치하는 사람이 하는 일(README 1절). 그룹은 이미지의 것(9999)
            self.compose("run", "--rm", "--no-deps", "--user", "root", "--entrypoint", "bash", "jobmanager", "-c",
                         "echo lineage > /lake/.rag-store && mkdir -p /lake/.staging && chgrp -R 9999 /lake && chmod 2770 /lake /lake/.staging")
        self.compose("up", "-d", *SERVICES, "dead-letters")
        threading.Thread(target=self._watch_memory, daemon=True).start()
        self.connect_up()

    def down(self) -> None:
        self._watching = False
        self.compose("down", "-v")

    def connect_up(self) -> None:
        wait("Connect", lambda: self._answers(f"{CONNECT}/connectors"), seconds=120)

    @staticmethod
    def _answers(url: str) -> bool:
        try:
            return httpx.get(url, timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    def connector_on(self) -> None:
        body = json.loads((STREAM / "connector.json").read_text(encoding="utf-8"))
        httpx.put(f"{CONNECT}/connectors/rag-cdc/config", json=body, timeout=60).raise_for_status()

    def jobs_running(self) -> bool:
        try:
            jobs = json.loads(self.compose("exec", "-T", "jobmanager", "curl", "-sf", "localhost:8081/jobs/overview"))["jobs"]
        except (RuntimeError, ValueError):
            return False
        return sorted(job["name"] for job in jobs if job["state"] == "RUNNING") == ["rag-anomalies", "rag-lineage"]

    def _watch_memory(self) -> None:
        while self._watching:
            done = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"], capture_output=True, text=True)
            for name, size, unit in re.findall(r"rag-stream-e2e-(\w+)-1 ([\d.]+)(MiB|GiB)", done.stdout):
                self.most[name] = max(self.most[name], round(float(size) * (1024 if unit == "GiB" else 1)))
            time.sleep(3)

    def out_of_memory(self) -> dict[str, int]:
        """켜진 뒤 메모리가 모자라 죽은 프로세스의 수."""
        return {name: int(re.search(r"oom_kill (\d+)", self.compose("exec", "-T", name, "cat", "/sys/fs/cgroup/memory.events"))[1]) for name in SERVICES}

    def messages(self) -> list[str]:
        """모든 토픽의 모든 줄. 소비자는 하나만(여럿이면 메모리가 모자람)."""
        done = subprocess.run(["docker", "run", "--rm", "--memory", READER_LIMIT, "--network", "rag-stream-e2e_default", "-e", "KAFKA_HEAP_OPTS=-Xmx160m",
                               "--entrypoint", "/opt/kafka/bin/kafka-console-consumer.sh", "apache/kafka:4.3.1", "--bootstrap-server", "kafka:9092",
                               "--include", ".*", "--from-beginning", "--timeout-ms", "8000"], capture_output=True, text=True)
        assert "Processed a total of" in done.stderr, done.stderr[-800:]
        return done.stdout.splitlines()

    def lake(self) -> list[dict]:
        """레이크의 모든 줄(두 번 들어온 것 포함)."""
        out = self.compose("run", "--rm", "--no-deps", "-T", "-v", f"{Path(__file__).parent}:/e2e:ro", "-e", "S3_ENDPOINT_URL",
                           "-e", "LINEAGE_S3_ACCESS_KEY", "-e", "LINEAGE_S3_SECRET_KEY", "--entrypoint", "python", "jobmanager", "/e2e/lake_rows.py")
        return [json.loads(line) for line in out.splitlines()]

    def history(self, doc_id: str) -> list[list[str]]:
        out = self.compose("run", "--rm", "--no-deps", "-T", "jobmanager", "/opt/rag/rag_stream/history.sh", doc_id)
        return [line.split("\t") for line in out.splitlines()]


def new_passwords() -> dict[str, str]:
    """주소나 셸에 끼우면 깨지는 글자를 모두 넣음."""
    return {role: f"{secrets.token_hex(6)}/@#%?:&$ '\"\\{secrets.token_hex(6)}" for role in ("rag_cdc", "rag_ops_writer")}


@contextmanager
def timed(name: str, numbers: dict):
    began = time.monotonic()
    yield
    numbers[name] = round(time.monotonic() - began, 2)

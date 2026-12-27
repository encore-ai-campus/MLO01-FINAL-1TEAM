"""임베딩 모델 교체 시험의 공용 도우미: 모델을 바꿔 끼울 수 있는 가짜 임베딩 서버(HTTP), 두 모델의 파일, 판과 법령, 명령."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from integration_common import fake_vec

from rag_pipeline.embedding_swap.__main__ import main
from rag_shared.embed_check import load_reference
from rag_shared.embedding import embed_text
from rag_shared.version_header import render_header

OLD, NEW = "old-model", "new-model"
VECTORS_SQL = """
SELECT chunk_id, embedding::text AS vector FROM chunk UNION ALL SELECT chunk_id, embedding::text FROM chunk_history
UNION ALL SELECT law_chunk_id, embedding::text FROM law_chunk"""
OTHER_COLUMNS_SQL = """
SELECT to_jsonb(c) - 'embedding' AS r FROM chunk c UNION ALL SELECT to_jsonb(c) - 'embedding' FROM chunk_history c
UNION ALL SELECT to_jsonb(c) - 'embedding' FROM law_chunk c"""


def vector_of(model: str, text: str) -> list[float]:
    """두 모델이 같은 글에 다른 값을 냄."""
    return fake_vec(text if model == OLD else text[::-1] + " 새 모델")


class EmbedServer:
    """`model` 이 지금 켜진 모델. `on_request(몇 번째, 글들)` 은 답하기 앞에 불림. `down` 이면 500."""

    def __init__(self):
        self.model, self.down, self.count, self.passages, self.on_request = OLD, False, 0, [], None

    def answer(self, texts):
        self.count += 1
        if self.on_request:
            self.on_request(self.count, texts)
        if self.down:
            return None
        self.passages += [t.removeprefix("passage: ") for t in texts if t.startswith("passage: ")]
        return {"object": "list", "model": self.model, "usage": {"prompt_tokens": 1, "total_tokens": 1},
                "data": [{"object": "embedding", "index": i, "embedding": vector_of(self.model, t.partition(": ")[2])} for i, t in enumerate(texts)]}

    @contextmanager
    def running(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = fake.answer(asked["input"])
                raw = json.dumps(body or {"error": "down"}).encode()
                self.send_response(200 if body else 500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_): ...

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}/v1"
        try:
            yield self
        finally:
            server.shutdown()
            server.server_close()


def write_reference(folder: Path, model: str) -> str:
    path = folder / f"{model}.json"
    path.write_text(json.dumps({"items": [{"text": t, "vector": vector_of(model, t)} for t in load_reference().texts]}), encoding="utf-8")
    return str(path)


class Swap:
    """DB 하나에 대고 명령을 부름. `use(모델)` 은 사람이 명령의 설정을 바꾸는 것, `server.model` 은 서버의 모델을 바꾸는 것."""

    def __init__(self, db, server, folder: Path, store: str, capsys):
        self.db, self.server, self.folder, self.capsys = db, server, folder, capsys
        self.references = {model: write_reference(folder, model) for model in (OLD, NEW)}
        self.env = {"DATABASE_URL": db.dsn("rag_pipeline"), "ORIGINAL_STORE": "s3://unused-original", "MODEL_SWAP_STORE": store,
                    "EMBED_BASE_URL": server.url, "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
                    "PIPELINE_EMBED_TIMEOUT_S": "10"}
        if store.startswith("s3://"):
            self.env["S3_ENDPOINT_URL"] = os.environ["RAG_RECOVERY_S3"]
        self.use(OLD)

    def use(self, model: str) -> None:
        self.env |= {"EMBED_MODEL": model, "EMBED_REFERENCE_PATH": self.references[model]}

    def begin_args(self, *more: str) -> list[str]:
        return ["begin", "--model", NEW, "--tokenizer", tiny_tokenizer_path(), "--reference", self.references[NEW], "--vector-channel-off", *more]

    async def call(self, *args: str) -> tuple[int, str]:
        """(종료 코드, 화면의 글)."""
        self.capsys.readouterr()
        before = {name: os.environ.get(name) for name in (*self.env, "RAW_BUCKET")}
        os.environ.update(self.env)
        os.environ.pop("RAW_BUCKET", None)
        try:
            code = await asyncio.to_thread(main, list(args))
        finally:
            for name, value in before.items():
                os.environ.pop(name, None) if value is None else os.environ.update({name: value})
        return code, self.capsys.readouterr().out

    async def ok(self, *args: str) -> str:
        code, out = await self.call(*args)
        assert code == 0, out
        return out

    def start(self, *args: str) -> subprocess.Popen:
        """따로 도는 프로세스: 죽여 볼 때."""
        env = {k: v for k, v in os.environ.items() if k != "RAW_BUCKET"} | self.env
        return subprocess.Popen([sys.executable, "-m", "rag_pipeline.embedding_swap", *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    async def begin(self) -> str:
        return await self.ok(*self.begin_args())

    async def switch(self, model: str = NEW) -> None:
        self.server.model = model
        self.use(model)

    async def swapped(self) -> None:
        """처음부터 끝까지."""
        await self.begin()
        await self.switch()
        await self.ok("reembed")
        await self.ok("finish")

    async def record(self) -> dict:
        return json.loads(await self.db.owner.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'embedding-swap'") or "{}")

    async def vectors(self) -> dict[str, str]:
        return {r["chunk_id"]: r["vector"] for r in await self.db.owner.fetch(VECTORS_SQL)}

    async def other_columns(self) -> list[str]:
        return sorted(r["r"] for r in await self.db.owner.fetch(OTHER_COLUMNS_SQL))

    async def models(self) -> dict[str, set[str]]:
        """모델 → 그 모델의 벡터를 가진 조각. 어느 모델도 아니면 `"?"`."""
        found: dict[str, set[str]] = {}
        for chunk_id, text in (await texts(self.db.owner)).items():
            stored = json.loads((await self.vectors_of(chunk_id)))
            model = next((m for m in (OLD, NEW) if _near(stored, vector_of(m, text))), "?")
            found.setdefault(model, set()).add(chunk_id)
        return found

    async def vectors_of(self, chunk_id: str) -> str:
        return await self.db.owner.fetchval(f"SELECT vector FROM ({VECTORS_SQL}) v WHERE chunk_id = $1", chunk_id)


def _near(a, b) -> bool:
    return sum(x * y for x, y in zip(a, b, strict=True)) > 0.999


async def texts(owner) -> dict[str, str]:
    """조각 → 임베딩 입력. 구현을 쓰지 않고 시험이 넣은 머리말로 만듦."""
    found = {}
    for table in ("chunk", "chunk_history"):
        for r in await owner.fetch(f"SELECT c.chunk_id, c.section_path, c.content, v.raw_markdown FROM {table} c JOIN document_version v USING (version_id)"):
            head = yaml.safe_load(r["raw_markdown"].split("---\n")[1])
            found[r["chunk_id"]] = embed_text(head["title"], head["chapter_id"], head["chapter_name"], r["section_path"], r["content"])
    for r in await owner.fetch("SELECT c.law_chunk_id, l.title, c.section_path, c.content FROM law_chunk c JOIN law_reference l USING (law_version_id)"):
        found[r["law_chunk_id"]] = embed_text(r["title"], None, None, r["section_path"], r["content"])
    return found


async def add_version(owner, doc_id: str, tag: str, status: str, chunks: int = 3, *, model: str = OLD) -> uuid.UUID:
    """판 하나와 조각. 현행은 `chunk`, 나머지는 `chunk_history`. 제목은 판마다 달라 머리말에서 읽는지 드러남."""
    title = f"{doc_id} {tag} 안내"
    await owner.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, allowed_depts, security_level)"
                        " VALUES ($1, $2, 'official_policy', 'FIN', ARRAY['ALL_EMP'], 'C') ON CONFLICT DO NOTHING", doc_id, "문서의 제목")
    meta = {"doc_id": doc_id, "title": title, "chapter_id": "ch03", "chapter_name": "정산", "doc_type": "official_policy", "dept_owner": "FIN",
            "allowed_depts": ["ALL_EMP"], "security_level": "C", "source_tier": 1, "knowledge_pack": "common", "classification_method": "manual_frontmatter"}
    version_id = await owner.fetchval(
        "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, sync_quarter) VALUES ($1, $2, $3, $4, $5, '2026-Q4')"
        " RETURNING version_id", doc_id, tag, render_header(meta) + "본문", uuid.uuid4().hex * 2, status)
    table = "chunk" if status == "active" else "chunk_history"
    for i in range(1, chunks + 1):
        section, content = f"제{i}조", f"{doc_id} {tag} 의 {i}번째 조문. 출장비 정산"
        await owner.execute(f"INSERT INTO {table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                            " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $6), $7::halfvec)", f"{doc_id}::{tag}::c{i:03d}", doc_id, version_id, i,
                            section, content, str(vector_of(model, embed_text(title, "ch03", "정산", section, content))))
    if status == "active":
        await owner.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc_id, version_id)
    return version_id


async def add_law(owner, code: str, status: str = "active", chunks: int = 2) -> None:
    title = f"{code} 시험법"
    law_id = await owner.fetchval("INSERT INTO law_reference (doc_code, law_version, title, effective_from, content_markdown, status)"
                                  " VALUES ($1, '2026', $2, '2026-01-01', '-', $3) RETURNING law_version_id", code, title, status)
    for i in range(1, chunks + 1):
        await owner.execute("INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
                            " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $6), $7::halfvec)", f"{code}::2026::c{i:03d}", law_id, code, i,
                            f"제{i}조", f"법 조문 {i}", str(vector_of(OLD, embed_text(title, None, None, f"제{i}조", f"법 조문 {i}"))))


async def fill(owner, documents: int = 12) -> None:
    """문서마다 지난 판 · 현행, 셋에 하나는 검수 대기도. 법령은 켜진 것과 꺼진 것."""
    for n in range(documents):
        doc_id = f"IT-FIN-{n:03d}"
        await add_version(owner, doc_id, "v1.0", "archived")
        await add_version(owner, doc_id, "v1.1", "active", chunks=2 + n % 3)
        if n % 3 == 0:
            await add_version(owner, doc_id, "v1.2", "pending_review")
    for code, status in (("LAW-T-1", "active"), ("LAW-T-2", "repealed"), ("LAW-T-3", "active")):
        await add_law(owner, code, status)

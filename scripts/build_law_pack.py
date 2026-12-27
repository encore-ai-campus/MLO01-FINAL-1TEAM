"""동기화가 끝난 DB 의 법령을 임베딩까지 담은 팩으로 씀: `python scripts/build_law_pack.py <폴더> --version 20261226 --model-revision <판>`.

담는 것은 바뀌지 않는 번호의 켜진 판(시행 예정 포함)과 그 청크 · 벡터. 같은 DB 면 같은 바이트. 읽기만 하며 DB 주소는 `DATABASE_URL`.
설치는 `python -m rag_pipeline.install_pack`(infra/app/README-pack-install.md). 팩 데이터는 커밋하지 않음.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path

import asyncpg
import pack_writer
from pack_writer import json_line, new_folder, vector_info

from rag_pipeline.swap_gate import read_record, require_stored_model
from rag_shared.embed_check import load_reference
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256
from rag_shared.embedding import EMBED_DIM, embed_text
from rag_shared.laws import NUMBERED_SQL, source_url

LAWS, CHUNKS, VECTORS = "law_reference_v2_1.jsonl", "law_chunk_v2_1.jsonl", "law_chunk_vectors.f16"
LAWS_SQL = """
SELECT law_version_id, doc_code, law_version, title, category, source_org, promulgated_date, effective_from, effective_to,
       content_markdown, status, collected_at
FROM law_reference WHERE status = 'active' AND doc_code ~ $1 ORDER BY doc_code, effective_from, law_version
"""
CHUNKS_SQL = """
SELECT law_chunk_id, chunk_index, section_path, content, halfvec_send(embedding) AS vector
FROM law_chunk WHERE law_version_id = $1 ORDER BY chunk_index
"""


def _law_row(law) -> dict:
    row = {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in dict(law).items()}
    return row | {"law_version_id": str(law["law_version_id"]), "source_type": "pack", "raw_uri": source_url(law["doc_code"], law["law_version"]),
                  "content_hash": hashlib.sha256(law["content_markdown"].encode()).hexdigest()}


def _chunk_row(law, chunk) -> dict:
    return {"law_chunk_id": chunk["law_chunk_id"], "law_version_id": str(law["law_version_id"]), "doc_code": law["doc_code"],
            "law_version": law["law_version"], "chunk_index": chunk["chunk_index"], "section_path": chunk["section_path"], "content": chunk["content"],
            "embed_text": embed_text(law["title"], None, None, chunk["section_path"], chunk["content"])}


def _vector_row(sent: bytes) -> bytes:
    """pgvector 의 전송 꼴(차원 · 빈칸 뒤 빅 엔디언 16비트 실수) → 리틀 엔디언."""
    if len(sent) != 4 + EMBED_DIM * 2:
        raise SystemExit("벡터의 차원이 다릅니다")
    row = bytearray(EMBED_DIM * 2)
    row[0::2], row[1::2] = sent[5::2], sent[4::2]
    return bytes(row)


async def write_files(conn, root: Path) -> tuple[int, list[str]]:
    """파일 셋을 쓰고 (판의 수, 벡터마다의 입력 글)을 돌려줌. DB 는 청크와 벡터를 한 줄에 두고 글을 고치지 않으므로, 벡터를 읽은 그 줄의
    글이 벡터를 만든 글임."""
    new_folder(root)
    count, inputs = 0, []
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        with (root / LAWS).open("wb") as laws, (root / CHUNKS).open("wb") as chunks, (root / VECTORS).open("wb") as vectors:
            for law in await conn.fetch(LAWS_SQL, NUMBERED_SQL):
                laws.write(json_line(_law_row(law)))
                rows = await conn.fetch(CHUNKS_SQL, law["law_version_id"])
                for chunk in rows:
                    row = _chunk_row(law, chunk)
                    vectors.write(_vector_row(chunk["vector"]))
                    inputs.append(row["embed_text"])
                    chunks.write(json_line(row))
                count += 1
    return count, inputs


def write_manifest(root: Path, args: argparse.Namespace, inputs: list[str]) -> None:
    pack_writer.write_manifest(root, {"pack_id": args.pack_id, "version": args.version, "kind": "law"}, (LAWS, CHUNKS, VECTORS),
                               vector_info(VECTORS, inputs, args.model, args.model_revision) | {"tokenizer_sha256": args.tokenizer_sha256})


async def check_model(conn, model: str) -> str:
    """벡터는 DB 의 것을 그대로 담으므로, 임베딩 모델을 바꾼 DB 면 그 모델의 이름과 기준이어야 함. 그 모델의 토크나이저 지문을 돌려줌."""
    if (record := await read_record(conn)) is None:
        return KURE_V3_TOKENIZER_SHA256
    if record.in_progress:
        raise SystemExit("임베딩 모델을 바꾸는 중입니다. 끝난 뒤 다시 돌려야 합니다")
    await require_stored_model(conn, load_reference(os.environ.get("EMBED_REFERENCE_PATH", "")).digest)
    if model != record.stored_model.name:
        raise SystemExit(f"저장된 벡터의 모델은 {record.stored_model.name} 입니다. --model 을 맞춰야 합니다")
    return record.stored_model.tokenizer_sha256


async def build(args: argparse.Namespace) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], server_settings={"timezone": "Asia/Seoul"})
    try:
        args.tokenizer_sha256 = await check_model(conn, args.model)
        count, inputs = await write_files(conn, args.folder)
    finally:
        await conn.close()
    if not count:
        raise SystemExit("바뀌지 않는 번호의 법령이 없습니다. 법령 동기화를 먼저 돌려야 합니다")
    write_manifest(args.folder, args, inputs)
    print(json.dumps({"laws": count, "chunks": len(inputs)}))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="법령 팩 만들기")
    parser.add_argument("folder", type=Path, help="새로 만들 폴더(저장소 밖)")
    parser.add_argument("--pack-id", default="law")
    parser.add_argument("--version", required=True, help="팩의 판. 예: 20261226")
    parser.add_argument("--model", default="nlpai-lab/KURE-v3")
    parser.add_argument("--model-revision", required=True, help="벡터를 만든 모델의 판")
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(build(parse_args()))

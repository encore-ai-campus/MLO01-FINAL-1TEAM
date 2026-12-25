"""팩 폴더를 쓰는 함수. 법령 팩과 지식 팩을 만드는 스크립트가 같이 씀."""
import hashlib
import json
from collections.abc import Iterable, Sequence
from pathlib import Path

from rag_pipeline.pack_vectors import input_digest
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256
from rag_shared.embedding import EMBED_DIM


def json_line(row: dict) -> bytes:
    return (json.dumps(row, ensure_ascii=False) + "\n").encode()


def vector_info(file: str, inputs: Iterable[str], model: str, revision: str) -> dict:
    """`inputs` 는 벡터를 만들 때 쓴 글, 벡터 파일과 같은 차례."""
    return {"file": file, "model": model, "revision": revision, "tokenizer_sha256": KURE_V3_TOKENIZER_SHA256,
            "input_sha256": input_digest(inputs), "dimension": EMBED_DIM, "dtype": "float16"}


def write_manifest(folder: Path, head: dict, files: Sequence[str], vectors: dict) -> None:
    """`head` 는 pack_id · version · kind(와 requires)."""
    listed = {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in files}
    manifest = head | {"target_schema": "v2.3", "files": listed, "vectors": vectors}
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

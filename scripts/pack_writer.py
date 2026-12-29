"""팩 폴더를 쓰는 함수. 법령 팩과 지식 팩을 만드는 스크립트가 같이 씀."""
import hashlib
import json
from collections.abc import Iterable, Sequence
from pathlib import Path

from rag_pipeline.pack_vectors import input_digest
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256
from rag_shared.embedding import EMBED_DIM


def new_folder(folder: Path) -> None:
    """팩을 쓸 빈 폴더를 만듦. 있는 폴더에는 쓰지 않음. git 저장소의 안이면 커밋이나 이미지에 섞여 올라갈 수 있어 멈춤."""
    refuse_repository(folder)
    folder.mkdir(parents=True)


def refuse_repository(folder: Path) -> None:
    inside = next((parent for parent in folder.resolve().parents if (parent / ".git").exists()), None)
    if inside is not None:
        raise SystemExit(f"팩은 저장소 밖에 만듭니다. 팩 자료가 원격 저장소에 올라가면 안 됩니다: {folder} 는 {inside} 안에 있습니다")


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

"""Read and validate the external pack before creating any service client."""
import hashlib
import json
import os
import stat
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from rag_pipeline import pack_knowledge_input, pack_law_input
from rag_pipeline.pack_model import Manifest, Pack, PackRejected, Reader, unique
from rag_pipeline.pack_vectors import input_digest, read_vectors
from rag_shared.chunking import Chunk, Cut, chunk_markdown
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, KURE_V3_TOKENIZER_SHA256, count_embed_tokens
from rag_shared.policy_settings.index_profile import DEFAULT_INDEX_PROFILE, Chunking

READERS: dict[str, Reader] = {"knowledge": pack_knowledge_input.READER, "law": pack_law_input.READER}


def _read(root: int, name: str) -> bytes:
    """Open descendants under the mounted directory without following symlinks."""
    parts = name.split("/")
    if any(_is_bad_part(p) for p in parts):
        raise ValueError("invalid relative file path")
    with ExitStack() as stack:
        fd = root
        for parent in parts[:-1]:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        return _read_regular(fd, parts[-1])


def _is_bad_part(part: str) -> bool:
    if part in ("", ".", ".."):
        return True
    return "\\" in part or "\x00" in part


def _read_regular(dir_fd: int, name: str) -> bytes:
    """`dir_fd` 바로 아래 일반 파일만(심볼릭 링크 · FIFO 등 거절)."""
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("expected a regular file")
        return f.read()


def _read_listed(fd: int, names: dict[str, str], digests: dict[str, str]) -> dict[str, bytes]:
    data = {}
    for name, path in names.items():
        try:
            data[name] = _read(fd, path)
        except FileNotFoundError:
            raise PackRejected(f"missing file: {path}") from None
        if hashlib.sha256(data[name]).hexdigest() != digests[path]:
            raise PackRejected(f"checksum mismatch: {path}")
    return data


def _refuse_extra_files(root: Path, listed: Iterable[str]) -> None:
    """`manifest.json` 과 적힌 파일만: 폴더를 통째로 담는 이미지에 다른 것이 딸려 가지 않게(숨은 파일 · 빈 폴더 · 링크도)."""
    known = {Path("manifest.json"), *map(Path, listed)}
    known |= {folder for path in known for folder in path.parents}
    extra = sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.relative_to(root) not in known)
    if extra:
        raise PackRejected(f"files that the manifest does not list: {', '.join(extra[:5])}")


def _check_files(manifest: Manifest, names: dict[str, str], tokenizer_sha256: str) -> None:
    """종류가 받는 파일과, 벡터 정보가 있으면 그 파일까지만."""
    found = set(names)
    if vectors := manifest.vectors:
        if vectors.file not in manifest.files:
            raise ValueError("vectors must name a listed file")
        if vectors.tokenizer_sha256 != tokenizer_sha256:
            raise PackRejected("the vectors were made with another tokenizer")
        found.remove(Path(vectors.file).name)
    if found not in READERS[manifest.kind].file_sets or len(manifest.files) != len(names):
        raise ValueError("manifest does not list exactly the required files")


def _read_packed(manifest: Manifest, data: dict[str, bytes], texts: list[str]) -> dict[str, bytes] | None:
    if (info := manifest.vectors) is None:
        return None
    if not texts:
        raise ValueError("vectors belong to packs with chunks")
    if input_digest(texts) != info.input_sha256:
        raise PackRejected("the vectors were made from other chunk texts")
    return read_vectors(data[Path(info.file).name], texts)


def _check_token_limit(texts: list[str], tokenizer) -> None:
    if texts and tokenizer is None:
        raise ValueError("packs with chunks require the verified KURE tokenizer")
    if any(count_embed_tokens(tokenizer, text) > EMBED_MAX_TOKENS for text in texts):
        raise ValueError("chunk exceeds embedding token limit")


def pack_cut(tokenizer, sizes: Chunking = DEFAULT_INDEX_PROFILE.chunking) -> Cut:
    """팩은 늘 규격의 숫자로 쪼개 만듦: 받는 회사의 설정을 모름."""
    return Cut(tokenizer, EMBED_MAX_TOKENS, sizes)


def cut_for_company(pack: Pack, tokenizer, sizes: Chunking) -> Pack:
    """회사의 숫자가 팩을 쪼갠 숫자와 다르면 팩의 원문을 다시 쪼갬. 담아 온 벡터는 다른 글의 것이라 버리고 이 서버에서 계산."""
    if not pack.docs or sizes == pack.sizes:
        return pack
    cut = pack_cut(tokenizer, sizes)
    docs = tuple(replace(doc, chunks=tuple(chunk_markdown(doc.meta, doc.body, cut))) for doc in pack.docs)
    return replace(pack, docs=docs, vectors=None, sizes=sizes)


def load_pack(root: Path, *, tokenizer=None, tokenizer_sha256=KURE_V3_TOKENIZER_SHA256) -> Pack:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        manifest = Manifest.model_validate(json.loads(_read(fd, "manifest.json"), object_pairs_hook=unique))
        names = {Path(path).name: path for path in manifest.files}
        _check_files(manifest, names, tokenizer_sha256)
        _refuse_extra_files(root, manifest.files)
        data = _read_listed(fd, names, manifest.files)
    finally:
        os.close(fd)
    # 벡터가 없는 팩의 지문은 이 칸이 생기기 전과 같아야 함: 이미 설치한 팩을 다른 팩으로 보지 않게
    digest = hashlib.sha256(json.dumps(manifest.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def split(meta: dict, body: str) -> list[Chunk]:
        if tokenizer is None:
            raise ValueError("packs with chunks require the verified KURE tokenizer")
        return chunk_markdown(meta, body, pack_cut(tokenizer))

    contents, texts = READERS[manifest.kind].read(data, split)
    _check_token_limit(texts, tokenizer)
    return Pack(manifest, digest, vectors=_read_packed(manifest, data, texts), **contents)

"""정제본과 용어 사전으로 지식 팩 셋(공통 · IT 서비스 · 이커머스)을 임베딩까지 담아 씀.

    PYTHONPATH=apps python scripts/build_knowledge_packs.py <새 폴더> --source <정제본> --terms <사전 YAML> --demo <시연 자료 폴더> \\
        --fixes <고친 글 폴더> --vectors <저장한 벡터 JSONL> --version 20261226 --model-revision <판> [--exclude <뺄 문서 번호 파일>]

- 시연용 가상 회사의 사규 · OJT 는 담지 않음. 종류 · 출처 단계 · 번호로 막고(`rag_pipeline.pack_guard`), 고친 글과 용어 전체에서 회사의 이름 · 번호와
  우리 제품 안에서만 쓰는 이름을 찾아 하나라도 있으면 아무것도 쓰지 않고 자리를 알림(`pack_source`).
- 벡터는 입력 글이 똑같은 것이 저장돼 있으면 그것을, 없으면 임베딩 서버(`EMBED_BASE_URL` · `EMBED_MODEL`)에서 계산함.
- `--exclude` 의 문서(한 줄에 번호 하나, 출처의 이용 조건 때문에 뺄 때)로 가는 연결도 함께 빼고 수를 알림.
- 쓴 팩은 설치와 같은 확인(`load_pack`)을 지나야 끝남. 팩 데이터는 커밋하지 않음.
"""
import argparse
import hashlib
import json
import os
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import yaml
from pack_source import Demo, Links, Refused, SourceDocument, drop_document_links, drop_term_links, read_documents, read_jsonl, read_terms
from pack_writer import json_line, new_folder, refuse_repository, vector_info, write_manifest

from rag_pipeline.embedding_slots import batches
from rag_pipeline.pack_documents_input import CHUNKS, DOCUMENTS
from rag_pipeline.pack_input import load_pack, pack_cut
from rag_pipeline.pack_knowledge_input import TERMS
from rag_pipeline.pack_vectors import vector_row
from rag_shared.chunking import Chunk, chunk_markdown
from rag_shared.embed_check import BATCH, require_model
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer
from rag_shared.embedding import OpenAIEmbeddingClient

VECTORS = "chunk_vectors.f16"
PACKS = {"common": ("base", "benchmark"), "it_service": ("it_service",), "ecommerce": ("ecommerce",)}  # 팩 → 담을 문서 · 용어의 `knowledge_pack`
FIRST = "common"  # 나머지 팩의 용어가 이 팩의 용어를 상위로 둠
_tokenizer = None


def _start(path: str) -> None:
    global _tokenizer
    _tokenizer = load_verified_tokenizer(path, KURE_V3_TOKENIZER_SHA256)


def _chunks(doc: SourceDocument) -> list[Chunk]:
    return chunk_markdown(doc.meta, doc.body, pack_cut(_tokenizer))


def _key(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Vectors:
    """입력 글의 SHA-256 → 벡터. 저장한 파일은 첫 줄이 모델, 그 뒤 `[해시, 벡터]`."""

    def __init__(self, path: Path, model: str, needed: set[str]):
        self.found: dict[str, bytes] = {}
        with path.open(encoding="utf-8") as lines:
            if (stored := json.loads(next(lines))["model"]) != model:
                raise Refused(f"저장한 벡터의 모델이 다릅니다: {stored}")
            for line in lines:
                if line[2:66] in needed:
                    key, vector = json.loads(line)
                    self.found[key] = vector_row(vector)

    def compute(self, texts: Iterable[str], client: OpenAIEmbeddingClient) -> int:
        todo = list({_key(t): t for t in texts if _key(t) not in self.found}.items())
        for part in batches(client, todo):
            for (key, _), vector in zip(part, client.embed_passages([text for _, text in part]), strict=True):
                self.found[key] = vector_row(vector)
        return len(todo)


def _refuse_traces(demo: Demo, docs: Iterable[SourceDocument], terms: Iterable[dict]) -> None:
    found = [place for doc in docs for place in demo.traces(doc.meta["doc_id"], doc.values)]
    found += [place for term in terms for place in demo.traces(term["concept_id"], json.dumps(list(term.values()), ensure_ascii=False))]
    if found:
        raise Refused(f"시연 회사나 우리 제품의 이름이 {len(found)}곳에 있어 팩을 만들지 않습니다:\n" + "\n".join(found[:50]))


def _write_pack(folder: Path, head: dict, parts: tuple, vectors: Vectors, args: argparse.Namespace) -> None:
    docs, terms = parts
    new_folder(folder)
    inputs = []
    with (folder / DOCUMENTS).open("wb") as rows, (folder / CHUNKS).open("wb") as lines, (folder / VECTORS).open("wb") as packed:
        for doc, chunks in docs:
            doc_id, vid = doc.meta["doc_id"], doc.new_version_id
            rows.write(json_line({"doc_id": doc_id, "doc_version": doc.meta["doc_version"], "version_id": vid, "content_hash": doc.digest,
                                  "markdown": doc.text}))
            for index, chunk in enumerate(chunks, 1):
                lines.write(json_line({"chunk_id": chunk.chunk_id, "version_id": vid, "doc_id": doc_id, "chunk_index": index,
                                       "section_path": chunk.section_path, "content": chunk.content, "embed_text": chunk.embed_text}))
                packed.write(vectors.found[_key(chunk.embed_text)])
                inputs.append(chunk.embed_text)
    (folder / TERMS).write_text(yaml.safe_dump(terms, allow_unicode=True, sort_keys=False, width=10**6), encoding="utf-8")
    write_manifest(folder, head, (DOCUMENTS, CHUNKS, TERMS, VECTORS), vector_info(VECTORS, inputs, args.model, args.model_revision))


def build(args: argparse.Namespace, client: OpenAIEmbeddingClient) -> dict:
    refuse_repository(args.folder)  # 오래 걸리는 계산을 하기 전에
    demo = Demo.read(args.demo)
    excluded = frozenset(args.exclude.read_text(encoding="utf-8").split()) if args.exclude else frozenset()
    fixes = [fix for fix in read_jsonl(args.fixes / "doc_lines.jsonl") if fix["doc_id"] not in excluded]
    docs = read_documents(args.source, demo, excluded, fixes)
    links = Links(demo, excluded, docs.keys())
    docs = {doc_id: drop_document_links(doc, links) for doc_id, doc in docs.items()}
    steps = dict(links.dropped)
    terms = [drop_term_links(term, links) for term in read_terms(args.terms, read_jsonl(args.fixes / "definitions.jsonl"))]
    _refuse_traces(demo, docs.values(), terms)
    with ProcessPoolExecutor(initializer=_start, initargs=(args.tokenizer,)) as pool:
        chunked = dict(zip(docs, pool.map(_chunks, docs.values(), chunksize=16)))
    texts = [chunk.embed_text for chunks in chunked.values() for chunk in chunks]
    vectors = Vectors(args.vectors, args.embed_model, set(map(_key, texts)))
    report = {"computed_vectors": vectors.compute(texts, client),
              "dropped_links": {" · ".join(key): n for key, n in links.dropped.items()}, "dropped_document_links": sum(steps.values()), "packs": {}}
    if args.folder.exists():
        raise Refused(f"있는 폴더에는 쓰지 않습니다: {args.folder}")
    making = args.folder.with_name(args.folder.name + ".part")  # 확인까지 지난 뒤에 제 이름으로
    new_folder(making)
    for name, knowledge in PACKS.items():
        mine = [(doc, chunked[doc_id]) for doc_id, doc in docs.items() if doc.meta["knowledge_pack"] in knowledge]
        head = {"pack_id": name, "version": args.version, "kind": "knowledge"} | ({} if name == FIRST else {"requires": [FIRST]})
        _write_pack(making / name, head, (mine, [term for term in terms if term["knowledge_pack"] in knowledge]), vectors, args)
        pack = load_pack(making / name, tokenizer=load_verified_tokenizer(args.tokenizer, KURE_V3_TOKENIZER_SHA256))
        report["packs"][name] = {"documents": len(pack.docs), "chunks": sum(len(d.chunks) for d in pack.docs), "terms": len(pack.concepts),
                                 "links": sum(len(d.links) for d in pack.docs), "types": dict(Counter(d.meta["doc_type"] for d in pack.docs)),
                                 "sha256": pack.sha256}
    making.rename(args.folder)
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="지식 팩 만들기", epilog="토크나이저 파일은 EMBED_TOKENIZER_PATH, 임베딩 서버는 EMBED_BASE_URL · EMBED_MODEL")
    parser.add_argument("folder", type=Path, help="새로 만들 폴더(저장소 밖). 팩마다 하위 폴더 하나")
    for name, text in (("source", "정제본 폴더"), ("terms", "용어 사전 YAML"), ("demo", "시연 자료 폴더(names.json 이 있음)"),
                       ("fixes", "고친 글 폴더(doc_lines.jsonl · definitions.jsonl)"), ("vectors", "저장한 벡터 JSONL")):
        parser.add_argument(f"--{name}", type=Path, required=True, help=text)
    parser.add_argument("--exclude", type=Path, help="뺄 문서 번호의 목록 파일")
    parser.add_argument("--version", required=True, help="팩의 판. 예: 20261226")
    parser.add_argument("--model", default="nlpai-lab/KURE-v3")
    parser.add_argument("--model-revision", required=True, help="벡터를 만든 모델의 판")
    args = parser.parse_args(argv)
    args.tokenizer, args.embed_model = os.environ["EMBED_TOKENIZER_PATH"], os.environ["EMBED_MODEL"]
    return args


def main() -> None:
    args = parse_args()
    tokenizer = load_verified_tokenizer(args.tokenizer, KURE_V3_TOKENIZER_SHA256)
    client = require_model(OpenAIEmbeddingClient(os.environ["EMBED_BASE_URL"], args.embed_model, 60.0, tokenizer=tokenizer),
                           os.environ.get("EMBED_REFERENCE_PATH", ""), int(os.environ.get("EMBED_BATCH_SIZE") or BATCH))
    print(json.dumps(build(args, client), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

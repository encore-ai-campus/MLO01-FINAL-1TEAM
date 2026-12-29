"""지식 팩을 만드는 스크립트(scripts/build_knowledge_packs.py · pack_source.py): 합성 정제본으로 만들기와, 섞이거나 어긋난 자료를 막는 자리."""
import argparse
import json
import unicodedata

import pytest
import yaml
from build_knowledge_packs import _key, build
from fakes import real_tokenizer_path
from fakes_pack import concept, document
from pack_source import Refused

from rag_pipeline.pack_input import load_pack
from rag_pipeline.pack_model import PackRejected
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.embedding import embed_text

BODY = "## 제1조\n합성 서식 본문입니다."
FORM, OTHER, BENCH = "STD-FIN-901", "STD-FIN-902", "BM-FIN-901"
COMPANY = {"doc_type": "official_policy", "source_tier": 1, "effective_from": "2026-01-01"}


class Client:
    def __init__(self):
        self.texts = []

    def embed_passages(self, texts):
        self.texts += texts
        return [[0.6, 0.8, *[0.0] * 1022] for _ in texts]


class Source:
    """합성 정제본 · 시연 자료 · 고친 글. 시험마다 고쳐서 만듦."""

    def __init__(self, root):
        self.root = root
        self.docs = {FORM: ({"step_prev": ["IT-FIN-001"], "step_next": [OTHER]}, f"{BODY}\n옛 줄(`IT-FIN-001`)입니다."), OTHER: ({}, BODY),
                     BENCH: ({"doc_type": "benchmark_reference", "knowledge_pack": "benchmark"}, BODY),
                     "STD-OPS-901": ({"knowledge_pack": "it_service"}, BODY), "STD-SLS-901": ({"knowledge_pack": "ecommerce"}, BODY),
                     "IT-FIN-001": (COMPANY, "## 제1조\n가상상사의 규정")}
        self.demo = {"IT-FIN-001"}
        self.names = {"anywhere": ["가상 상사"], "words": ["본 프로젝트"], "product": ["security_level", "Golden QA"]}  # 머리말과 용어의 칸 이름은 걸리지 않음
        self.lines = [{"doc_id": FORM, "line": 19, "before": "옛 줄(`IT-FIN-001`)입니다.", "after": "고친 줄입니다."}]
        self.terms = [concept("CON-1", "합성공통표식", source_doc_id="IT-FIN-001", related_doc_ids=["IT-FIN-001", OTHER], description="옛 설명"),
                      concept("CON-IT-1", "합성업종표식", knowledge_pack="it_service", parent_concept_id="CON-1", related_doc_ids=[BENCH]),
                      concept("CON-EC-1", "합성상점표식", knowledge_pack="ecommerce")]
        self.definitions = [{"concept_id": "CON-1", "before": "옛 설명", "after": "고친 설명"}]
        self.exclude = None

    def build(self, name="packs", client=None):
        root = self.root / name
        for folder in ("source/rag_ready_v2", "source/refined", "demo", "fixes"):
            (root / folder).mkdir(parents=True)
        listed = []
        for doc_id, (meta, body) in self.docs.items():
            row = document(doc_id, body, **meta)[0]
            (root / "source/refined" / f"{doc_id}.md").write_text(row["markdown"])
            listed.append({"doc_id": doc_id, "relative_path": f"refined/{doc_id}.md", "current_version_id": row["version_id"]})
            if doc_id in self.demo:
                (root / "demo" / f"{doc_id}.md").write_text(row["markdown"])
        (root / "source/rag_ready_v2/documents_v2.yaml").write_text(yaml.safe_dump(listed))
        (root / "terms.yaml").write_text(yaml.safe_dump(self.terms, allow_unicode=True))
        (root / "demo/names.json").write_text(json.dumps(self.names))
        for file, rows in (("doc_lines", self.lines), ("definitions", self.definitions)):
            (root / "fixes" / f"{file}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        stored = embed_text(f"합성 서식 {OTHER}", "ch08", "합성 장", "제1조", "합성 서식 본문입니다.")
        (root / "vectors.jsonl").write_text(json.dumps({"model": "m"}) + "\n" + json.dumps([_key(stored), [0.0, 1.0, *[0.0] * 1022]]) + "\n")
        if self.exclude:
            (root / "exclude.txt").write_text("\n".join(self.exclude))
        args = argparse.Namespace(folder=root / "out", source=root / "source", terms=root / "terms.yaml", demo=root / "demo", fixes=root / "fixes",
                                  vectors=root / "vectors.jsonl", exclude=root / "exclude.txt" if self.exclude else None, version="1", model="m",
                                  model_revision="r", tokenizer=real_tokenizer_path(), embed_model="m")
        self.out = args.folder
        return build(args, client or Client())


@pytest.fixture
def source(tmp_path):
    return Source(tmp_path)


def read(folder):
    return load_pack(folder, tokenizer=load_tokenizer(real_tokenizer_path()))


def test_three_packs_without_the_demo_company(source):
    client = Client()
    report = source.build(client=client)
    assert report["dropped_links"] == {"시연 회사의 문서 · step_prev": 1, "시연 회사의 문서 · source_doc_id": 1, "시연 회사의 문서 · related_doc_ids": 1}
    assert report["dropped_document_links"] == 1
    common, it, shop = (read(source.out / name) for name in ("common", "it_service", "ecommerce"))
    assert [d.doc_id for d in common.docs] == [BENCH, FORM, OTHER] and [d.doc_id for d in it.docs] == ["STD-OPS-901"]
    assert (common.manifest.requires, it.manifest.requires, shop.manifest.requires) == (None, ["common"], ["common"])
    form = common.docs[1]
    assert form.links == [OTHER] and form.body.endswith("고친 줄입니다.") and "IT-FIN" not in (source.out / "common/documents.jsonl").read_text()
    term = common.concepts[0]
    assert (term["description"], term["source_doc_id"], term["related_doc_ids"]) == ("고친 설명", None, [OTHER])
    assert it.concepts[0]["related_doc_ids"] == [BENCH]
    texts = [c.embed_text for pack in (common, it, shop) for d in pack.docs for c in d.chunks]
    assert report["computed_vectors"] == len(client.texts) == len(texts) - 1 and set(client.texts) < set(texts)  # 저장한 벡터와 글이 같은 청크는 계산하지 않음
    source.build("again")
    assert {p.name: p.read_bytes() for p in (source.root / "packs/out/common").iterdir()} == {p.name: p.read_bytes() for p in (source.out / "common").iterdir()}


def test_a_folder_inside_a_repository_stops_before_any_vector(source):
    (source.root / ".git").mkdir()
    client = Client()
    with pytest.raises(SystemExit, match="저장소 밖"):
        source.build(client=client)
    assert client.texts == []


def test_excluded_documents_leave_with_their_links(source):
    source.exclude = [OTHER, "STD-SLS-901"]
    source.docs["STD-SLS-902"] = source.docs["STD-SLS-901"]
    report = source.build()
    assert report["dropped_links"]["뺀 문서 · step_next"] == report["dropped_links"]["뺀 문서 · related_doc_ids"] == 1
    assert [d.doc_id for d in read(source.out / "common").docs] == [BENCH, FORM]


def _body(source, text):
    source.docs[OTHER] = ({}, f"{BODY}\n{text}")


def _doc(source, doc_id, meta):
    source.docs[doc_id] = (meta, BODY)


BAD = {
    "이름 목록이 빔": (lambda s: s.names.update(anywhere=[]), "이름 목록이 없습니다"),
    "이름이 빈칸": (lambda s: s.names.update(words=[" "]), "이름 목록이 없습니다"),
    "시연 문서가 없음": (lambda s: s.demo.clear(), "이름 목록이 없습니다"),
    "본문에 회사 이름": (lambda s: _body(s, "당사(가상상사)는"), f"{OTHER} 19줄"),
    "NFD 로 적은 이름": (lambda s: _body(s, unicodedata.normalize("NFD", "가상 상사")), f"{OTHER} 19줄"),
    "목록에 없는 번호": (lambda s: _body(s, "근거는 IT-HR-099 입니다."), f"{OTHER} 19줄"),
    "소문자 번호": (lambda s: _body(s, "근거는 ec-hr-099 입니다."), f"{OTHER} 19줄"),
    "우리끼리 쓰는 말": (lambda s: _body(s, "이것은 본 프로젝트 입니다."), f"{OTHER} 19줄"),
    "본문에 제품의 칸 이름": (lambda s: _body(s, "`security_level` 을 적습니다."), f"{OTHER} 19줄"),
    "본문 첫 칸에 제품의 칸 이름": (lambda s: _body(s, "security_level: B"), f"{OTHER} 19줄"),
    "용어 설명에 제품 이름": (lambda s: s.terms[2].update(description="GoldenQA 문항"), "CON-EC-1"),
    "제목에 회사 이름": (lambda s: _doc(s, OTHER, {"title": "가상상사 서식"}), f"{OTHER} 3줄"),
    "용어 설명에 회사 이름": (lambda s: s.terms[2].update(description="가상 상사 기준"), "CON-EC-1"),
    "고칠 줄이 다름": (lambda s: s.lines[0].update(before="다른 줄"), f"{FORM} 19줄: 고칠 글이 원본과 다릅니다"),
    "고칠 줄이 없음": (lambda s: s.lines[0].update(line=99), "고칠 글이 원본과 다릅니다"),
    "고칠 문서가 없음": (lambda s: s.lines[0].update(doc_id="STD-X-1"), "정제본에 없는 문서: STD-X-1"),
    "고칠 설명이 다름": (lambda s: s.definitions[0].update(before="다른 설명"), "CON-1: 고칠 설명"),
    "고칠 용어가 없음": (lambda s: s.definitions[0].update(concept_id="CON-9"), "사전에 없는 용어: CON-9"),
    "어디에도 없는 문서로 가는 연결": (lambda s: _doc(s, OTHER, {"step_next": ["STD-HR-999"]}), "어디에도 없는 문서"),
    "어디에도 없는 문서로 가는 용어": (lambda s: s.terms[2].update(source_doc_id="STD-HR-999"), "어디에도 없는 문서"),
    "base 의 외부 참고": (lambda s: _doc(s, BENCH, {"doc_type": "benchmark_reference"}), "base 에는"),
}


@pytest.mark.parametrize("case", BAD)
def test_nothing_is_written_when_the_source_does_not_fit(source, case):
    change, message = BAD[case]
    change(source)
    with pytest.raises(Refused, match=message):
        source.build()
    assert not source.out.exists()


@pytest.mark.parametrize("doc_id,meta", [("IT-HR-001", COMPANY), ("STD-HR-001", COMPANY), ("STD-HR-001", COMPANY | {"doc_type": "standard_template"}),
                                         ("EC-HR-001", {}), ("STD-HR-001", COMPANY | {"doc_type": "ojt_guide", "source_tier": 2})])
def test_a_company_document_outside_the_demo_folder_stops_the_build(source, doc_id, meta):
    _doc(source, doc_id, meta)
    with pytest.raises(PackRejected, match=f"{doc_id}: a pack may hold only"):
        source.build()
    assert not source.out.exists()


def test_words_that_only_contain_a_listed_word_are_kept(source):
    _body(source, "오픈소스의 원본 프로젝트와 ENT-IT-053, DOM-IT-0020 을 봅니다.")
    assert source.build()["packs"]["common"]["documents"] == 3

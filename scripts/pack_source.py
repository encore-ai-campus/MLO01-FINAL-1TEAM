"""지식 팩의 원천: 정제본의 문서와 용어를 읽어 고친 글을 적용하고, 팩에 없는 문서로 가는 연결을 빼고, 시연 회사의 흔적을 찾음.

회사 문서가 섞이면 사고라, 하나라도 어긋나면 `Refused` 로 멈춤. 자리는 문서 번호와 줄 번호로 알림.
"""
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from rag_pipeline.pack_guard import COMPANY_PREFIXES, refuse_company_document
from rag_shared.source_header import LINK_KEYS
from rag_shared.version_header import content_hash, parse_source, version_id

# 부서 자리는 대문자, 끝은 세 자리: `IT-HR-006`. `ENT-IT-053` 처럼 다른 번호의 일부는 아님
COMPANY_NUMBER = re.compile(rf"(?<![A-Z0-9-])(?:{'|'.join(COMPANY_PREFIXES)})[A-Z_]{{2,}}-\d{{3}}", re.I)


class Refused(SystemExit):
    pass


@dataclass(frozen=True)
class Demo:
    """시연 자료 폴더: 두 가상 회사의 문서와, 팩에 남으면 안 되는 말(`names.json`: 그 회사를 부르는 말과 우리 제품 안에서만 쓰는 이름)."""
    ids: frozenset[str]
    names: re.Pattern

    @classmethod
    def read(cls, folder: Path) -> "Demo":
        """`names.json` 의 `anywhere`(회사) · `product`(제품)는 글 어디에 있어도, `words` 는 앞에 글자가 붙지 않았을 때만(`원본 프로젝트` 의
        `본 프로젝트` 는 아님)."""
        ids = frozenset(parse_source(path.read_text(encoding="utf-8"))[0]["doc_id"] for path in folder.rglob("*.md"))
        listed = json.loads((folder / "names.json").read_text(encoding="utf-8"))
        anywhere, words = (*listed["anywhere"], *listed["product"]), listed["words"]
        if not ids or not listed["anywhere"] or not all(name.strip() for name in (*anywhere, *words)):
            raise Refused(f"시연 자료 폴더에 문서나 이름 목록이 없습니다: {folder}")
        parts = [_spaced(name) for name in anywhere] + [rf"(?<![0-9A-Za-z가-힣]){_spaced(name)}" for name in words]
        return cls(ids, re.compile("|".join(parts), re.I))

    def traces(self, label: str, text: str) -> list[str]:
        """흔적이 있는 자리. 찾을 때만 NFC 로 맞춤."""
        return [f"{label} {n}줄" for n, line in enumerate(unicodedata.normalize("NFC", text).splitlines(), 1)
                if self.names.search(line) or COMPANY_NUMBER.search(line) or any(doc_id in line for doc_id in self.ids)]


def _spaced(name: str) -> str:
    return r"\s*".join(map(re.escape, unicodedata.normalize("NFC", name).split()))


@dataclass(frozen=True)
class SourceDocument:
    text: str
    meta: dict[str, Any]
    body: str
    version_id: str  # 정제본이 매긴 판 ID

    @classmethod
    def of(cls, text: str, given: str) -> "SourceDocument":
        meta, body = parse_source(text)
        return cls(text, meta, body, given)

    @property
    def values(self) -> str:
        """머리말의 칸 이름(`security_level` 등)을 뺀 글. 줄은 원문 그대로."""
        head, end, body = self.text.partition("\n---\n")
        return re.sub(r"^\w+:", "", head, flags=re.M) + end + body

    @property
    def digest(self) -> str:
        return content_hash(self.meta, self.body)

    @property
    def new_version_id(self) -> str:
        return version_id(self.meta["doc_id"], self.meta["doc_version"], self.digest)


@dataclass
class Links:
    """뺀 연결의 셈: (가리킨 곳, 칸) → 수."""
    demo: Demo
    excluded: frozenset[str]
    known: Collection[str]
    dropped: Counter = field(default_factory=Counter)

    def keep(self, owner: str, key: str, refs: Iterable[str]) -> list[str]:
        """팩에 있는 문서만 남김. 시연 회사의 문서도 뺀 문서도 아니면 자료의 실수이므로 멈춤."""
        kept = []
        for ref in refs:
            if ref in self.known:
                kept.append(ref)
            elif ref in self.demo.ids or ref in self.excluded:
                self.dropped["시연 회사의 문서" if ref in self.demo.ids else "뺀 문서", key] += 1
            else:
                raise Refused(f"{owner}: 어디에도 없는 문서를 가리킵니다: {ref}")
        return kept


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _load_yaml(path: Path) -> list[dict]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def _fix_lines(text: str, fixes: Iterable[Mapping[str, Any]]) -> str:
    """앞 글이 한 글자라도 다르면 멈춤."""
    lines = text.split("\n")
    for fix in fixes:
        if fix["line"] > len(lines) or lines[fix["line"] - 1] != fix["before"]:
            raise Refused(f"{fix['doc_id']} {fix['line']}줄: 고칠 글이 원본과 다릅니다")
        lines[fix["line"] - 1] = fix["after"]
    return "\n".join(lines)


def read_documents(source: Path, demo: Demo, excluded: Collection[str], fixes: list[dict]) -> dict[str, SourceDocument]:
    """정제본의 현행 문서에서 시연 회사의 문서와 뺄 문서를 뺀 것. 남은 것에 회사 문서가 있으면 멈춤."""
    rows = {row["doc_id"]: row for row in _load_yaml(source / "rag_ready_v2/documents_v2.yaml") if row["current_version_id"]}
    if unknown := (set(excluded) | {fix["doc_id"] for fix in fixes}) - rows.keys():
        raise Refused(f"정제본에 없는 문서: {', '.join(sorted(unknown))}")
    docs = {}
    for doc_id in sorted(rows.keys() - demo.ids - set(excluded)):
        text = (source / rows[doc_id]["relative_path"]).read_text(encoding="utf-8")
        doc = SourceDocument.of(text, rows[doc_id]["current_version_id"])
        refuse_company_document(doc.meta)
        if (doc.meta["knowledge_pack"], doc.meta["doc_type"]) == ("base", "benchmark_reference"):
            raise Refused(f"{doc_id}: base 에는 외부 참고 자료를 담지 않습니다")
        if doc.new_version_id != doc.version_id:
            raise Refused(f"{doc_id}: 정제본의 판 ID 가 글과 맞지 않습니다")
        if mine := [fix for fix in fixes if fix["doc_id"] == doc_id]:
            doc = SourceDocument.of(_fix_lines(text, mine), doc.version_id)
        docs[doc_id] = doc
    return docs


def drop_document_links(doc: SourceDocument, links: Links) -> SourceDocument:
    """머리말의 연결 줄만 고쳐 다시 읽음."""
    text = doc.text
    for key in LINK_KEYS:
        value = doc.meta.get(key) or []
        refs = value if isinstance(value, list) else [value]
        if (kept := links.keep(doc.meta["doc_id"], key, refs)) == refs:
            continue
        line = f"{key}: [{', '.join(kept)}]" if isinstance(value, list) else f'{key}: ""'
        text = re.sub(rf"^{key}:.*$", line, text, count=1, flags=re.M)
    return doc if text == doc.text else SourceDocument.of(text, doc.version_id)


def read_terms(path: Path, fixes: list[dict]) -> list[dict]:
    terms, by_id = _load_yaml(path), {fix["concept_id"]: fix for fix in fixes}
    if unknown := by_id.keys() - {term["concept_id"] for term in terms}:
        raise Refused(f"사전에 없는 용어: {', '.join(sorted(unknown))}")
    for term in terms:
        if fix := by_id.get(term["concept_id"]):
            if term["description"] != fix["before"]:
                raise Refused(f"{term['concept_id']}: 고칠 설명이 원본과 다릅니다")
            term["description"] = fix["after"]
    return terms


def drop_term_links(term: dict, links: Links) -> dict:
    owner, source = term["concept_id"], term["source_doc_id"]
    kept = links.keep(owner, "source_doc_id", [source] if source else [])
    return term | {"related_doc_ids": links.keep(owner, "related_doc_ids", term["related_doc_ids"]), "source_doc_id": kept[0] if kept else None}


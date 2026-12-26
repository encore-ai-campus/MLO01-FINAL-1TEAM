"""지식 팩의 파일: 용어(`ontology_concepts_v2.yaml`)와 문서. 어느 한쪽만 있어도 됨."""
from operator import itemgetter
from typing import Annotated, Literal

import yaml
from pydantic import Field, field_validator

from rag_pipeline.pack_documents_input import CHUNKS, DOCUMENTS, read_documents
from rag_pipeline.pack_guard import refuse_company_links
from rag_pipeline.pack_model import Id, Input, Nonempty, Reader, Split, Version, unique
from rag_shared.pack_validation import unique_index
from rag_shared.source_check import WHOLE, _grade_fits_depts

TERMS = "ontology_concepts_v2.yaml"
Grade = Literal["B", "C", "D"]


class Concept(Input):
    concept_id: Id
    dict_version: Version
    schema_version: Version
    canonical_term: Annotated[Nonempty, Field(max_length=128)]
    synonyms: list[Nonempty]
    term_type: Literal["policy", "form", "process", "jargon"]
    dept_owner: Version
    parent_concept_id: Id | Literal[""] | None
    related_doc_ids: list[Id]
    description: Nonempty
    knowledge_pack: Literal["base", "it_service", "ecommerce", "benchmark"]
    source_type: Literal["pack"]
    source_doc_id: Id | Literal[""] | None
    security_level: Grade
    allowed_depts: list[Version]
    status: Literal["candidate", "approved", "revoked"]
    is_active: bool

    @field_validator("dept_owner")
    @classmethod
    def validate_dept_owner(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("dept_owner must not be blank")
        return value


class PackYaml(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        return unique((self.construct_object(k, deep=deep), self.construct_object(v, deep=True))
                      for k, v in node.value)


def _check_concept_acl(level: str, acl: list[str]) -> None:
    if not acl or len(set(acl)) != len(acl):
        raise ValueError("invalid concept ACL")
    if not _grade_fits_depts(level, acl):  # 등급은 모델이 B · C · D 로 거름
        raise ValueError(f"invalid {level} concept ACL")


def _parents_first(by_id: dict[str, dict]) -> tuple[dict, ...]:
    waiting, order = dict(by_id), []
    while waiting:
        ready = [r for r in waiting.values() if r["parent_concept_id"] not in waiting]
        if not ready:
            raise ValueError("cycle in concept parent references")
        order.extend(ready)
        for r in ready:
            del waiting[r["concept_id"]]
    return tuple(order)


def _concepts(raw: bytes) -> tuple[dict, ...]:
    source = yaml.load(raw.decode("utf-8"), Loader=PackYaml)
    if not isinstance(source, list) or not source:
        raise ValueError("expected a nonempty ontology list")
    rows = [Concept.model_validate(r).model_dump() for r in source]
    by_id = unique_index(rows, itemgetter("concept_id"), "concept_id")
    if len({r["dict_version"] for r in rows}) != 1:
        raise ValueError("expected one dictionary version")
    for row in rows:
        for key in ("source_doc_id", "parent_concept_id"):
            row[key] = row[key] or None
        _check_concept_acl(row["security_level"], row["allowed_depts"])
        refuse_company_links(row)
    return _parents_first(by_id)


def _read(data: dict[str, bytes], split: Split) -> tuple[dict, list[str]]:
    docs, texts = read_documents(data, split) if DOCUMENTS in data else ((), [])
    concepts = _concepts(data[TERMS]) if TERMS in data else ()
    codes = {code for row in (*(doc.meta for doc in docs), *concepts) for code in (row["dept_owner"], *row["allowed_depts"])} - WHOLE.keys()
    return {"concepts": concepts, "docs": docs, "dept_map": {code: code for code in sorted(codes)}}, texts


READER = Reader((frozenset({TERMS}), frozenset({DOCUMENTS, CHUNKS}), frozenset({DOCUMENTS, CHUNKS, TERMS})), _read)

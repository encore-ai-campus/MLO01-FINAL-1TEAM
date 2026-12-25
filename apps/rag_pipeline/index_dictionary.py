"""The installed dictionary and its writer/readers' shared lock."""
import hashlib
import json
from dataclasses import dataclass
from functools import cached_property

from rag_shared.dictionary_lock import DICTIONARY_LOCK, lock_dictionary  # noqa: F401 (re-exported for pipeline callers)
from rag_shared.source_check import KNOWLEDGE_PACKS, SECURITY_LEVELS, _grade_fits_depts, is_nonempty_title
from rag_shared.tokenize import ConceptTerm, load_dictionary, tokenize_ko, tokenizer_version

INDEX_COLUMNS = ("concept_id", "dict_version", "canonical_term", "synonyms", "knowledge_pack",
                 "allowed_depts", "status", "is_active")
INDEX_CONCEPTS = """
SELECT concept_id, dict_version, canonical_term, synonyms, knowledge_pack, allowed_depts
FROM ontology_concept WHERE status = 'approved' AND is_active
"""
# Use the same PostgreSQL ordering before and after insertion. Concept arrays are compared in order.
PROSPECTIVE_CONCEPTS = INDEX_CONCEPTS + """
UNION ALL
SELECT * FROM jsonb_to_recordset($1::jsonb) AS pending(
    concept_id varchar, dict_version varchar, canonical_term varchar, synonyms text[],
    knowledge_pack varchar, allowed_depts text[]
)
"""


APPLIED_DICT_VERSION_MAX = 32


def combined_version(rows) -> str:
    """활성 사전의 distinct dict_version 집합을 applied_dict_version VARCHAR(32) 안에 맞게 표기.

    전체 쉼표 연결 문자열이 32자 이하면 그대로 반환하고, 32자를 넘으면
    '+<생략수>,<뒤쪽판들>#<전체정렬문자열 SHA-256 앞8자리>' 꼴로 줄여 32자 안에서
    글자 순 뒤쪽 판과 전체 판 조합의 변경 여부를 모두 추적할 수 있게 유지한다.
    """
    versions = sorted({r["dict_version"] for r in rows})
    if not versions:
        return ""
    if any(len(v) > APPLIED_DICT_VERSION_MAX for v in versions):
        raise ValueError("dictionary version exceeds applied_dict_version")
    full = ",".join(versions)
    if len(full) <= APPLIED_DICT_VERSION_MAX:
        return full
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:8]
    tail: list[str] = []
    for idx in range(len(versions) - 1, -1, -1):
        candidate = [versions[idx], *tail]
        omitted = idx
        prefix = f"+{omitted}," if omitted else ""
        rendered = f"{prefix}{','.join(candidate)}#{digest}"
        if len(rendered) <= APPLIED_DICT_VERSION_MAX:
            tail = candidate
        else:
            break
    if tail:
        omitted = len(versions) - len(tail)
        return f"+{omitted},{','.join(tail)}#{digest}"
    omitted = len(versions) - 1
    prefix = f"+{omitted},"
    budget = APPLIED_DICT_VERSION_MAX - len(prefix) - 1 - len(digest)
    return f"{prefix}{versions[-1][:budget]}#{digest}"


async def index_concepts(conn):
    return await conn.fetch(INDEX_CONCEPTS + " ORDER BY concept_id")


def dictionary_fingerprint(rows) -> str:
    """색인 결과를 정하는 것 전부의 지문: 켜진 개념의 색인 열 + 토큰화 규칙의 판. 관리 화면의 용어 수정은 dict_version 을 바꾸지 않음."""
    concepts = [[row[c] for c in INDEX_COLUMNS if c not in ("status", "is_active")] for row in rows]
    return hashlib.sha256(json.dumps([tokenizer_version(), concepts]).encode()).hexdigest()


def _load_terms(rows, version: str) -> None:
    load_dictionary([ConceptTerm(r["canonical_term"], tuple(r["synonyms"])) for r in rows], version)


@dataclass(frozen=True)
class IndexDictionary:
    version: str
    patterns: tuple

    @classmethod
    async def load(cls, conn, *, pending=()):
        if pending:
            rows = await conn.fetch(PROSPECTIVE_CONCEPTS + " ORDER BY concept_id", json.dumps(pending))
        else:
            rows = await index_concepts(conn)
        return cls.of(rows)

    @classmethod
    def of(cls, rows):
        version = combined_version(rows)
        _load_terms(rows, version)
        patterns = tuple((r, tuple(tokens for term in (r["canonical_term"], *r["synonyms"])
                                   if (tokens := tokenize_ko(term)))) for r in rows)
        return cls(version, patterns)

    @cached_property
    def fingerprint(self) -> str:
        return dictionary_fingerprint([row for row, _ in self.patterns])

    def install(self) -> None:
        """토큰화에 이 사전을 다시 올림. 올린 사전은 프로세스 전체의 것이라, 토큰화 앞에 다른 작업이 끼어들 수 있었으면 부름."""
        _load_terms([row for row, _ in self.patterns], self.version)

    def concepts(self, source: str, pack: str, readers, grade: str) -> list[str]:
        if grade == "A" or not readers:
            return []
        words = source.split()
        present = set(words)
        return [
            row["concept_id"] for row, patterns in self.patterns
            if row["knowledge_pack"] in ("base", pack) and acl_subset(readers, row["allowed_depts"])
            and any(pattern == words[i:i + len(pattern)] for pattern in patterns if pattern[0] in present for i in range(len(words)))
        ]


def acl_subset(readers, allowed) -> bool:
    readers, allowed = set(readers), set(allowed)
    if "PUBLIC" in allowed:
        return True
    if "PUBLIC" in readers:
        return False
    return "ALL_EMP" in allowed or readers <= allowed


def index_acl(meta):
    """Use explicit index metadata, without inferring a broader ACL for old or incomplete rows."""
    pack, readers, grade = (meta.get(key) for key in ("knowledge_pack", "allowed_depts", "security_level"))
    if (not isinstance(pack, str) or pack not in KNOWLEDGE_PACKS or grade not in SECURITY_LEVELS
            or not isinstance(readers, list) or not readers
            or any(not isinstance(reader, str) or not reader.strip() for reader in readers)):
        return "", (), "A"
    if not _grade_fits_depts(grade, readers):
        return "", (), "A"
    return pack, readers, grade


def version_index_inputs(head, document, *, pending=False):
    title = head.get("title")
    if not is_nonempty_title(title):
        title = document["title"]
    return title, index_acl(head if pending else document)

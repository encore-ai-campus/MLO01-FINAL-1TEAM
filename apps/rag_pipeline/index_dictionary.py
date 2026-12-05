"""The installed dictionary and its writer/readers' shared lock."""
import json
from dataclasses import dataclass

from rag_shared.source_check import KNOWLEDGE_PACKS, SECURITY_LEVELS, WHOLE
from rag_shared.tokenize import ConceptTerm, load_dictionary, tokenize_ko

# Scope is this database. Take this before any document/chunk row locks.
DICTIONARY_LOCK = "pack-index-dictionary"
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


async def lock_dictionary(conn, *, shared=True):
    if shared:
        await conn.execute("SELECT pg_advisory_xact_lock_shared(1, hashtext($1))", DICTIONARY_LOCK)
    else:
        await conn.execute("SELECT pg_advisory_xact_lock(1, hashtext($1))", DICTIONARY_LOCK)


def combined_version(rows) -> str:
    version = ",".join(sorted({r["dict_version"] for r in rows}))
    if len(version) > 32:
        raise ValueError("combined dictionary version exceeds applied_dict_version")
    return version


@dataclass(frozen=True)
class IndexDictionary:
    version: str
    patterns: tuple

    @classmethod
    async def load(cls, conn, *, pending=()):
        if pending:
            rows = await conn.fetch(PROSPECTIVE_CONCEPTS + " ORDER BY concept_id", json.dumps(pending))
        else:
            rows = await conn.fetch(INDEX_CONCEPTS + " ORDER BY concept_id")
        version = combined_version(rows)
        load_dictionary([ConceptTerm(r["canonical_term"], tuple(r["synonyms"])) for r in rows], version)
        patterns = tuple((r, tuple(tokens for term in (r["canonical_term"], *r["synonyms"])
                                   if (tokens := tokenize_ko(term)))) for r in rows)
        return cls(version, patterns)

    def concepts(self, source: str, pack: str, readers, grade: str) -> list[str]:
        if grade == "A" or not readers:
            return []
        words = source.split()
        return [
            row["concept_id"] for row, patterns in self.patterns
            if row["knowledge_pack"] in ("base", pack) and acl_subset(readers, row["allowed_depts"])
            and any(pattern == words[i:i + len(pattern)] for pattern in patterns for i in range(len(words)))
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
    whole = {reader for reader in readers if reader in WHOLE}
    if whole and (len(readers) != 1 or WHOLE[readers[0]] != grade) or not whole and grade in ("C", "D"):
        return "", (), "A"
    return pack, readers, grade


def version_index_inputs(head, document, *, pending=False):
    title = head.get("title")
    if not isinstance(title, str) or not title:
        title = document["title"]
    return title, index_acl(head if pending else document)

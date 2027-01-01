"""메모리 온톨로지 사전 (settings.md §2, 경계 계약 2.6).

`reload_if_changed` 를 앱 시작 때 한 번, 뒤로는 `ONTOLOGY_REFRESH_S`(기본 5초)마다 부릅니다(`main._refresh_ontology`, 워커 프로세스마다).
Kiwi 사용자 사전에는 팩과 관계없이 모든 개념을 넣습니다(계약 2.4 "전부"). 팩으로 거르는 것은 쓰는 쪽입니다.
"""
from dataclasses import dataclass

from rag_shared.source_check import COMMON_DEPT
from rag_shared.tokenize import ConceptTerm, load_dictionary
from rag_shared.version_name import with_fingerprint

# 지문(계약 2.6): 서버가 읽는 열 전체의 md5. 행 수·판만 보면 열람 값(`allowed_depts`)이나 동의어만 고친 수정을 놓침.
# 계약 SQL 과 다른 점: 서버가 읽는 나머지 열(dict_version·related_doc_ids·description·knowledge_pack·dept_owner)도 넣음,
# 출처 문서의 종류(보기 규칙이 종류를 가림)도 넣음, 행마다 JSON 배열로 묶어 `,`·`|` 가 든 값에도 어긋나지 않게 함, 승인 · 켜짐으로 거르지 않음(상태·활성 값이 지문에 들어 회수·승인도 잡힘).
FINGERPRINT_SQL = """
SELECT md5(string_agg(jsonb_build_array(c.concept_id, c.dict_version, c.canonical_term, c.synonyms, c.related_doc_ids, c.description,
                                        c.knowledge_pack, c.dept_owner, c.security_level, c.allowed_depts, c.status, c.is_active, s.doc_type)::text,
                      ';' ORDER BY c.concept_id))
FROM ontology_concept c LEFT JOIN document s ON s.doc_id = c.source_doc_id
"""
DICT_VERSION_SQL = "SELECT string_agg(DISTINCT dict_version, ',') FROM ontology_concept WHERE status = 'approved' AND is_active"  # 사전 판의 이름
# 승인되고 켜진 개념만(v2.1 `status`·`is_active`: 후보·회수한 개념은 사전·형태소에 넣지 않음)
CONCEPTS_SQL = """
SELECT c.concept_id, c.canonical_term, c.synonyms, c.related_doc_ids, c.description, c.knowledge_pack, c.dept_owner, c.allowed_depts,
       c.security_level, c.status, c.is_active, s.doc_type AS source_doc_type
FROM ontology_concept c LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE c.status = 'approved' AND c.is_active ORDER BY c.concept_id
"""


@dataclass(frozen=True)
class Concept:
    concept_id: str
    canonical_term: str
    synonyms: tuple[str, ...]
    related_doc_ids: tuple[str, ...]
    description: str
    knowledge_pack: str
    dept_owner: str  # 해설의 부서(용어 카드 순서, search.md §4). 전사 공통은 COMMON
    allowed_depts: tuple[str, ...] = ("ALL_EMP",)  # 개념의 열람 대상(v2.1). B급은 부서 목록이라 그 부서만 봄(04 v2.1 "B급 비노출")
    # 쓰는 조건(경계 계약 2.7)은 rag_shared.concept_access. 올리는 행은 승인되고 켜진 것뿐이라 status·is_active 는 늘 승인·켜짐
    security_level: str = "C"
    status: str = "approved"
    is_active: bool = True
    source_doc_type: str | None = None  # 출처 문서의 종류. 출처가 없으면 None


@dataclass(frozen=True)
class OntologyDictionary:
    fingerprint: str | None  # 계약 2.6 지문(md5). 표가 비었으면 None
    concepts: tuple[Concept, ...]


_current: OntologyDictionary | None = None


def current() -> OntologyDictionary:
    if _current is None:
        raise RuntimeError("온톨로지 사전을 아직 올리지 않았습니다")
    return _current


async def reload_if_changed(conn) -> bool:
    """지문을 읽어 올린 사전과 다르면 다시 올리고 True. `conn` 은 asyncpg 연결."""
    global _current
    if _current is not None and await conn.fetchval(FINGERPRINT_SQL) == _current.fingerprint:
        return False
    # 지문과 행을 같은 스냅샷에서 읽음(파이프라인은 사전·재태깅을 한 트랜잭션으로 커밋, 계약 2.6)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        fingerprint = await conn.fetchval(FINGERPRINT_SQL)
        dict_version = await conn.fetchval(DICT_VERSION_SQL) or ""
        rows = await conn.fetch(CONCEPTS_SQL)
    concepts = tuple(
        Concept(r["concept_id"], r["canonical_term"], tuple(r["synonyms"]), tuple(r["related_doc_ids"]),
                r["description"], r["knowledge_pack"],
                COMMON_DEPT if r["dept_owner"] is None else r["dept_owner"], tuple(r["allowed_depts"]),
                r["security_level"], r["status"], r["is_active"], r["source_doc_type"])
        for r in rows
    )
    # ponytail: 용어(대표어·동의어)가 바뀐 교체는 워커마다 이벤트 루프가 약 1.2초 멈춤(kiwipiepy 가 Kiwi 생성 중 GIL 을 잡음).
    # 열람 값·설명·팩만 바뀐 수정은 `load_dictionary` 가 판만 바꿈. 용어 교체가 잦아지면 토큰화를 별도 프로세스로.
    # 화면에서 고쳐도 행의 `dict_version` 은 그대로라 지문을 붙임. 워커가 문서 이력에 적는 지문(색인에 쓰는 열만)과는 다른 값이라 서로 견주지 않음.
    version = with_fingerprint(dict_version, fingerprint) if fingerprint else dict_version
    load_dictionary([ConceptTerm(c.canonical_term, c.synonyms) for c in concepts], version)
    _current = OntologyDictionary(fingerprint, concepts)
    return True

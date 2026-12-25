"""용어 사전의 표기 겹침(ontology_concepts.md 3.2): 열람 범위가 같은 켜진 용어끼리는 표기를 나눠 쓰지 않음.
관리 화면은 겹치면 거절하고, 팩 설치는 회사의 용어를 두고 팩의 것을 건너뜀."""
from collections.abc import Mapping
from typing import Any, NamedTuple

# 승인 · 활성인 다른 개념 중 등급 · 열람 값(집합)이 같은 것
SAME_ACL_SQL = """
SELECT concept_id, canonical_term, synonyms FROM ontology_concept
WHERE status = 'approved' AND is_active AND concept_id <> $1 AND security_level = $2
  AND allowed_depts @> $3::text[] AND allowed_depts <@ $3::text[]
ORDER BY concept_id
"""


class Overlap(NamedTuple):
    term: str  # 이 용어의 표기 가운데 겹치는 것
    concept_id: str  # 그 표기를 이미 쓰는 용어


def term_key(term: str) -> str:
    """표기 겹침 비교 열쇠: 공백 · 대소문자 무시(명세 3.2 충돌)."""
    return "".join(term.split()).casefold()


async def find_overlap(conn, concept: Mapping[str, Any]) -> Overlap | None:
    mine = {term_key(t): t for t in (concept["canonical_term"], *concept["synonyms"])}
    for other in await conn.fetch(SAME_ACL_SQL, concept["concept_id"], concept["security_level"], concept["allowed_depts"]):
        if shared := [key for key in map(term_key, (other["canonical_term"], *other["synonyms"])) if key in mine]:
            return Overlap(mine[shared[0]], other["concept_id"])
    return None

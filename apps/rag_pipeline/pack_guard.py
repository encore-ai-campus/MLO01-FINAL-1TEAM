"""팩에 담을 수 있는 문서: 표준 양식과 공개 참고 사례뿐. 회사의 사규 · OJT 는 어느 팩에도 들어가지 않음.

팩을 만드는 스크립트와 설치가 같은 함수로 봄. 종류 하나만 보면 종류를 바꿔 적은 사규가 지나가므로 종류 · 출처 단계 · 번호를 함께 봄.
"""
from collections.abc import Mapping
from typing import Any

from rag_pipeline.pack_model import PackRejected
from rag_shared.source_check import ID_PREFIX

DOC_TYPES = ("standard_template", "benchmark_reference")
SOURCE_TIER = 2  # 외부에서 가져온 글. 1 은 회사가 정한 문서
# 업로드가 사규 · OJT 에 매기는 앞자리와, 이커머스 회사의 사규에 쓰는 앞자리
COMPANY_PREFIXES = tuple(sorted({f"{prefix}-" for doc_type, prefix in ID_PREFIX.items() if doc_type not in DOC_TYPES} | {"EC-"}))


def is_company_id(doc_id: str) -> bool:
    return doc_id.startswith(COMPANY_PREFIXES)


def refuse_company_document(meta: Mapping[str, Any]) -> None:
    if all((meta["doc_type"] in DOC_TYPES, meta["source_tier"] == SOURCE_TIER, not is_company_id(meta["doc_id"]))):
        return
    raise PackRejected(f"{meta['doc_id']}: a pack may hold only standard templates and public references")


def refuse_company_links(concept: Mapping[str, Any]) -> None:
    """팩의 용어는 회사 문서를 출처나 관련 문서로 두지 않음: 번호가 같은 고객사의 다른 문서에 이어짐."""
    if linked := [ref for ref in (*concept["related_doc_ids"], concept["source_doc_id"]) if ref and is_company_id(ref)]:
        raise PackRejected(f"{concept['concept_id']}: linked to company documents {', '.join(linked[:5])}")

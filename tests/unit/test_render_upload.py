"""판의 원문 → 다시 올릴 수 있는 글: 접수의 읽기 · 검사를 그대로 지나고 값이 바뀌지 않음."""
from datetime import date

import pytest

from rag_shared.source_check import KNOWN_KEYS, validate_source
from rag_shared.source_header import render_upload
from rag_shared.version_header import parse_source, render_header

DOCUMENT = {"doc_id": "IT-FIN-010", "title": "문서의 제목", "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "base",
            "dept_owner": "FIN", "allowed_depts": ["FIN", "HR"], "security_level": "B"}
META = {"doc_id": "IT-FIN-010", "title": "여비 규정", "doc_type": "ojt_guide", "source_tier": 2, "knowledge_pack": "it_service", "chapter_id": "ch00",
        "chapter_name": "공통·미분류", "dept_owner": "HR", "allowed_depts": ["HR"], "security_level": "A", "effective_from": "2026-12-01",
        "classification_method": "manual_frontmatter", "confidence_score": 1.0, "review_reason": "manual_review", "step_prev": [], "step_next": []}


def back(end=None, **changes):
    text = render_upload(DOCUMENT, render_header(META | changes) + "# 여비\n\n본문 --- 줄\n---\n끝\n", effective_from=date(2026, 12, 1), effective_to=end)
    meta, body = parse_source(text)
    assert validate_source(meta, departments={"FIN": True, "HR": True}) == ([], []) and set(meta) <= KNOWN_KEYS
    assert body == "# 여비\n\n본문 --- 줄\n---\n끝"
    return meta


def test_scope_comes_from_the_document_and_the_rest_from_the_version():
    meta = back(date(2027, 11, 30))
    assert (meta["dept_owner"], meta["allowed_depts"], meta["security_level"]) == ("FIN", ["FIN", "HR"], "B")
    assert (meta["title"], meta["doc_type"], meta["source_tier"], meta["knowledge_pack"]) == ("여비 규정", "ojt_guide", 2, "it_service")
    assert (meta["effective_from"], meta["effective_to"], meta["source_url"]) == ("2026-12-01", "2027-11-30", "")
    assert not {"classification_method", "confidence_score", "review_reason", "source_format"} & set(meta)


@pytest.mark.parametrize("title", ['"출장" 규정', "'출장' 규정", "출장: 규정 #2", "2027", "[초안] 규정", "규정 \\ 별표", "- 규정", "한 '두' \"세\"", "null", "yes"])
def test_a_title_with_marks_reads_back_the_same(title):
    assert back(title=title)["title"] == title


def test_links_and_sources_are_kept():
    meta = back(step_prev=["IT-FIN-001"], step_next=["IT-FIN-002", "IT-FIN-003"], required_form_id="STD-FIN-001", source_org="기관", source_url="https://a.test/#x")
    assert (meta["step_prev"], meta["step_next"], meta["required_form_id"]) == (["IT-FIN-001"], ["IT-FIN-002", "IT-FIN-003"], "STD-FIN-001")
    assert (meta["source_org"], meta["source_url"]) == ("기관", "https://a.test/#x")

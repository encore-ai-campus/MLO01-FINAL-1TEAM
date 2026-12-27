"""문서 처리 단계: 문서 유입 분기(W1-R4-03A 4.5), 버전 번호(경계 계약 4.5), 임베딩 재사용(3.5), 처리 단계 잇기."""
import pytest

from rag_shared.chunking import Chunk
from rag_shared.processing import (Branch, Previous, Source, decide_branch, next_doc_version, plan_embeddings,
                                       process_document, read_source)
from rag_shared.version_header import version_id

DEPTS = {"FIN": True, "HR": True}
TEXT = """---
doc_id: T-FIN-001
title: "시험 규정"
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: FIN
allowed_depts: ["ALL_EMP"]
effective_from: "2026-12-01"
---
## 제1장 총칙
### 제1조 (목적)
이 규정은 시험을 위한 것이다. 문의 연락처 010-1234-5678.
### 제2조 (적용)
모든 부서에 적용한다.
"""
HEADER = read_source(TEXT)
NO_HEADER = read_source("# 제목\n본문")


def prev(**kw):
    return Previous(**{"latest_content_hash": "old", "classification_method": "manual_frontmatter", "used_versions": ("v1.0",),
                       **kw})


@pytest.mark.parametrize("source, p, kw, want", [
    (HEADER, prev(), {"is_deleted": True}, Branch("retire")),                       # 1 삭제, 다른 경로 없음
    (HEADER, prev(other_live_paths=1), {"is_deleted": True}, Branch("skip")),       # 1 다른 경로가 같은 문서를 가짐
    (HEADER, None, {"is_deleted": True}, Branch("skip")),                           # 1 모르는 문서의 삭제
    (HEADER, None, {"errors": ["DATA:MISSING_FIELD:title"]}, Branch("failed", ("DATA:MISSING_FIELD:title",))),  # 2
    (HEADER, prev(latest_content_hash="h"), {"digest": "h"}, Branch("skip")),       # 3 같은 내용(반려된 내용 포함)
    (HEADER, None, {"digest": "h"}, Branch("new_doc")),                             # 4
    (NO_HEADER, None, {}, Branch("classify")),                                      # 5
    (HEADER, prev(), {"digest": "h"}, Branch("version_up")),                        # 6
    (NO_HEADER, prev(classification_method="auto_dict_rule"), {}, Branch("classify")),  # 7
])
def test_branch_table_rows(source, p, kw, want):
    assert decide_branch(source, p, **kw) == want


@pytest.mark.parametrize("source, p, kw, code", [
    (HEADER, prev(), {"path_doc_id_before": "T-FIN-999", "digest": "h"}, "DATA:DOC_ID_CHANGED"),
    (HEADER, prev(other_live_paths=1), {"digest": "h"}, "DATA:DUPLICATE_DOC_ID"),
    (NO_HEADER, prev(), {}, "DATA:FRONTMATTER_REMOVED"),  # 머리말로 들어왔던 문서가 머리말 없이 옴
    (read_source("---\ndoc_id: X\n본문"), None, {}, "DATA:FRONTMATTER_PARSE"),
])
def test_checks_that_need_previous_state(source, p, kw, code):
    branch = decide_branch(source, p, **kw)
    assert branch.kind == "failed" and code in branch.errors


def test_read_source():
    assert HEADER.has_header and HEADER.meta["doc_id"] == "T-FIN-001" and HEADER.parse_error is None
    assert NO_HEADER == Source({}, "# 제목\n본문", False)


@pytest.mark.parametrize("used, want", [
    ((), "v1.0"), (("v1.0",), "v1.1"), (("v1.9", "v1.10"), "v1.11"),  # 숫자로 비교
    (("v1.3", "v1.1"), "v1.4"), (("v2.0", "v1.7"), "v2.1"),           # 앞자리는 올리지 않음, 가장 큰 앞자리의 뒷자리 + 1
])
def test_next_doc_version(used, want):
    assert next_doc_version(used) == want


def test_next_doc_version_rejects_bad_labels():
    with pytest.raises(ValueError):
        next_doc_version(["1.0"])


def test_plan_embeddings_copies_same_input_text():
    a, b = Chunk("D::v1.1::c001", "s", "가", "입력 가"), Chunk("D::v1.1::c002", "s", "나", "입력 나")
    reuse, compute = plan_embeddings([a, b], {"입력 가": [0.5]})
    assert reuse == {"D::v1.1::c001": [0.5]} and compute == [b]


def test_process_new_document(kure):
    r = process_document(HEADER, None, departments=DEPTS, tok=kure)
    assert r.branch == Branch("new_doc") and r.doc_version == "v1.0"
    assert r.version_id == version_id("T-FIN-001", "v1.0", r.content_hash)
    assert "[연락처]" in r.body and "010-1234-5678" not in r.body and r.pii_counts["phone_number"] == 1
    assert [c.chunk_id for c in r.chunks] == ["T-FIN-001::v1.0::c001"] and "010-1234" not in r.chunks[0].content
    assert r.compute == r.chunks and r.reuse == {}


def test_process_skips_same_content_and_reuses_embeddings_on_edit(kure):
    first = process_document(HEADER, None, departments=DEPTS, tok=kure)
    p = prev(latest_content_hash=first.content_hash, embeddings={c.embed_text: [0.1] for c in first.chunks})
    assert process_document(HEADER, p, departments=DEPTS, tok=kure).branch == Branch("skip")
    edited = read_source(TEXT.replace("모든 부서에 적용한다.", "모든 부서에 적용한다. 단서를 둔다."))
    r = process_document(edited, p, departments=DEPTS, tok=kure)
    assert r.branch == Branch("version_up") and r.doc_version == "v1.1"
    assert r.chunks[0].chunk_id == "T-FIN-001::v1.1::c001"


PAY = TEXT + "\n| 성명 | 연봉 |\n|---|---|\n| 홍길동 | 52,000,000 |\n"


def _stored(kure, body, **kw):
    """앞 판의 저장된 본문이 `body` 인 문서에 같은 파일(`PAY`)을 다시 올림."""
    source = read_source(PAY)
    first = process_document(source, None, departments=DEPTS, tok=kure)
    return first, process_document(source, prev(latest_content_hash=first.content_hash, current_body=body(first.body)), departments=DEPTS, tok=kure, **kw)


def test_the_same_file_becomes_a_new_version_only_when_the_rules_hide_more(kure):
    """연봉이 남은 현행 판에 같은 파일을 다시 올리면 건너뛰지 않음. 달라진 까닭이 가림이 아니면 그대로 건너뜀."""
    first, again = _stored(kure, lambda body: body.replace("[급여]", "52,000,000"))
    assert again.branch == Branch("version_up") and again.doc_version == "v1.1" and "52,000,000" not in again.body
    assert "[급여]" in first.body and again.content_hash == first.content_hash and again.version_id != first.version_id
    for body in (lambda b: b,                                      # 규칙이 그대로
                 lambda b: b.replace("52,000,000", "") + "\n옛 정제가 남긴 줄",  # 가림 말고 다른 것이 다름
                 lambda b: b.replace("[급여]", "52,000,000") + "\n옛 정제가 남긴 줄",
                 lambda b: b.replace("홍길동", "[이름]"),          # 앞 판이 더 가렸음
                 lambda b: None):
        assert _stored(kure, body)[1].branch == Branch("skip")
    assert _stored(kure, lambda body: body.replace("[급여]", "52,000,000"), mask=False)[1].branch == Branch("skip")


def test_process_without_masking_for_data_packs(kure):
    r = process_document(HEADER, None, departments=DEPTS, tok=kure, mask=False)
    assert "010-1234-5678" in r.body and r.pii_counts == {}


def test_process_data_errors(kure):
    bad = read_source(TEXT.replace("dept_owner: FIN", "dept_owner: XXX"))
    r = process_document(bad, None, departments=DEPTS, tok=kure)
    assert r.branch == Branch("failed", ("DATA:UNKNOWN_DEPT",)) and r.chunks == ()
    empty = read_source(TEXT.split("## 제1장")[0] + "<!-- 메모만 -->\n")
    assert process_document(empty, None, departments=DEPTS, tok=kure).branch == Branch("failed", ("DATA:EMPTY_BODY",))
    many = read_source(TEXT.split("## 제1장")[0] + "".join(f"## 제{i}장\n본문 {i}\n" for i in range(1, 1001)))  # 장끼리는 합치지 않음
    assert process_document(many, None, departments=DEPTS, tok=kure).branch == Branch("failed", ("DATA:TOO_MANY_CHUNKS",))


def test_processing_reports_token_limit_as_a_distinct_data_error(kure):
    source = Source({**HEADER.meta, "unrecognized": "synthetic"}, "## " + "나" * 1100 + "\n본문.", True)
    result = process_document(source, None, departments=DEPTS, tok=kure)
    assert result.branch == Branch("failed", ("DATA:EMBED_TOKEN_LIMIT",))
    assert result.warnings == ("WARN:UNKNOWN_KEY:unrecognized",)
    assert result.chunks == result.compute == () and result.version_id is None


def test_process_ignores_header_doc_version_in_operation(kure):
    seeded = read_source(TEXT.replace("dept_owner: FIN", "dept_owner: FIN\ndoc_version: v3.2"))
    assert process_document(seeded, None, departments=DEPTS, tok=kure).doc_version == "v1.0"  # 운영 적재는 번호를 매김(4.5)

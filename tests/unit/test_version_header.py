"""원천 머리말 읽기·내용 해시·버전 ID·버전 머리말(경계 계약 5.4·5.2·4.10·5.1)."""
import json

import pytest

from rag_shared.version_header import HASH_META_KEYS, HEAD_CHARS, TERMS_ROOM, content_hash, header_or_empty, own_header, parse_source, render_header, split_header, version_id

SRC = """---
doc_id: IT-FIN-008
title: "지출결의서 작성, 대금 정산"   # 주석
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: FIN
allowed_depts: [FIN, "HR", 'PLN']
effective_from: "2026-12-01"
step_next: []
glossary_terms: [증빙]
empty:
version_tag: v1.2
---

# 지출결의서

본문 첫 줄
"""


def test_parse_source_reads_like_the_refining_script():
    meta, body = parse_source(SRC)
    assert meta["title"] == "지출결의서 작성, 대금 정산"  # 따옴표 안 쉼표는 그대로, 닫는 따옴표 뒤 주석은 버림
    assert meta["source_tier"] == 1 and meta["allowed_depts"] == ["FIN", "HR", "PLN"] and meta["effective_from"] == "2026-12-01"
    assert meta["empty"] == "" and meta["step_next"] == [] and meta["glossary_terms"] == ["증빙"]
    assert (meta["chapter_id"], meta["chapter_name"], meta["step_prev"], meta["effective_to"], meta["source_org"]) == \
        ("ch00", "공통·미분류", [], "", "")  # 선택 키 기본값(5.2)
    assert body == "# 지출결의서\n\n본문 첫 줄"  # 앞뒤 공백 자름
    assert parse_source(SRC.replace("\n", "\r\n"))[0] == meta  # CRLF 머리말도 읽음
    with pytest.raises(ValueError):
        parse_source("# 머리말 없음")


def test_parse_source_edge_values_follow_the_script_not_yaml():
    meta, _ = parse_source('---\na: "\nb: 2026-01-01\nc: "x" # 주석\nd: [a, , b]\ne: 012\nf: x # 주석\ng: x#y\n---\n본문')
    assert meta["a"] == "" and meta["b"] == "2026-01-01" and meta["c"] == "x" and meta["d"] == ["a", "b"]
    assert meta["e"] == 12 and meta["f"] == "x" and meta["g"] == "x#y"


def test_ascii_digits_are_integers_whatever_the_length_and_other_digits_stay_text():
    """`isdigit` 은 "²"·아랍 숫자도 참이라 `int` 가 ValueError 였음. ASCII 숫자만 정수로 읽되 9자리와 10자리를 가르지 않음(정제 스크립트와 같은 읽기).
    정수 변환 상한(4,300자리)을 넘는 숫자만 ValueError(읽기 오류)."""
    meta, _ = parse_source("---\na: 2\nb: ²\nc: ١\nd: 123456789\ne: 1234567890\nf: " + "9" * 4300 + "\n---\n본문")
    assert meta["a"] == 2 and meta["d"] == 123456789 and meta["e"] == 1234567890 and meta["f"] == int("9" * 4300)
    assert meta["b"] == "²" and meta["c"] == "١"
    with pytest.raises(ValueError):
        parse_source("---\na: " + "9" * 5000 + "\n---\n본문")


def test_content_hash_formula_and_what_it_ignores():
    meta, body = parse_source(SRC)
    h = content_hash(meta, body)
    payload = {k: sorted(str(x) for x in v) if isinstance(v, list) else v for k in HASH_META_KEYS for v in [meta.get(k, "")]}
    import hashlib
    assert h == hashlib.sha256((json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                                + "\n---\n" + body).encode()).hexdigest()
    assert content_hash({**meta, "allowed_depts": ["PLN", "FIN", "HR"]}, body) == h  # 목록 순서
    assert content_hash({**meta, "doc_version": "v9.9", "version_tag": "v9.9", "confidence_score": 0.1, "empty": "x"}, body) == h  # 해시 키가 아님
    assert content_hash({**meta, "required_form_id": "STD-FIN-001"}, body) != h  # 17번째 키
    assert content_hash(meta, body + " ") != h
    assert len(HASH_META_KEYS) == 17


DUMMY_VERSIONS = [  # 메인기획 더미 7건(가상 값, 11차 회신 꾸러미 documents_dummy.yaml): doc_id, version_tag, content_hash, version_id
    ("DUMMY-PUB-001", "v1.0", "85f84df320b945542a656e0918bd2cc4634a2e54001b72517e2dd51d81a62a6d",
     "d2a9a85a-b1c4-5e59-9c30-8ff735d030b9"),
    ("DUMMY-COMMON-001", "v1.0", "b0c4a514fc4375f5f6b5bae5b6364e8a9794b707971f53206f94fc21b167a6b9",
     "e09fa5e8-5612-5f86-9724-82116f1c4b5a"),
    ("DUMMY-HR-001", "v1.0", "4a35b8a3c10391fea7f38445b78b1525ed3815eb6ef8d29255973eeb592a893b",
     "3db25414-62cf-584f-99c2-592f9f890fba"),
    ("DUMMY-OPS-001", "v1.1", "f18ea19ddf66be0931d93b6544601b768a103aa2bf5cb32568eb13d32cfe5420",
     "c7827fb5-2e2a-531e-becb-878a510ec614"),
    ("DUMMY-OPS-001", "v1.2", "f650592ed082e4a19f58ad9d51881fb84944d498a9944e9c6e96ab4e9b3002a0",
     "331d0c71-276c-5f54-829c-a7e8977fb3a8"),
    ("LAW-API-DUMMY-001", "v1.0", "9e432d49ed13ed6a9345d453c54e888b3ad04c91d826b904b0d24a0909ce0c4b",
     "ae58b406-a026-58f4-a021-87c30d66a4ba"),
    ("DUMMY-STD-001", "v1.0", "afbf8fe3a8bd1892aef51e2a56b2634edca5246e0cc67c81d476e7392d3b6621",
     "c383c09d-df80-53b7-8550-0174be1bced0"),
]


@pytest.mark.parametrize("doc_id, tag, h, vid", DUMMY_VERSIONS)
def test_version_id_matches_the_planner_dummy_samples(doc_id, tag, h, vid):
    assert version_id(doc_id, tag, h) == vid


def test_render_header_round_trips_through_split_header():
    meta = {"doc_id": "D-1", "title": 'He said "x": #1 [a]', "source_tier": 1, "allowed_depts": ["HR", "FIN"],
            "effective_from": "2026-12-01", "source_org": None, "confidence_score": 0.82, "review_reason": "LOW_CONFIDENCE",
            "not_a_header_key": "버림"}
    raw = render_header(meta) + "# 제목\n본문"
    head, body = split_header(raw)
    assert list(head) == ["doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name",
                          "dept_owner", "allowed_depts", "security_level", "effective_from", "source_org", "source_url",
                          "classification_method", "confidence_score", "review_reason", "step_prev", "step_next",
                          "required_form_id", "glossary_terms"]  # 5.1 의 20키·순서 고정
    assert {k: head[k] for k in meta if k in head} == {k: v for k, v in meta.items() if k != "not_a_header_key"}
    assert head["doc_type"] is None and body == "# 제목\n본문"


def test_the_terms_are_kept_only_when_the_header_stays_short():
    """용어 목록이 길어 머리말이 읽는 길이(4,096자)를 넘으면 문서가 닫힘: 그 전에 목록만 비움."""
    meta, body = parse_source(SRC)
    kept = split_header(render_header(meta) + body)[0]
    assert kept["glossary_terms"] == ["증빙"]
    room = TERMS_ROOM - len(render_header({**meta, "glossary_terms": [""]})) + 2  # 빈 글은 따옴표 둘
    for extra, terms in ((0, ["가" * room]), (1, None)):
        raw = render_header({**meta, "glossary_terms": ["가" * (room + extra)]}) + body
        assert len(raw) - len(body) <= TERMS_ROOM < HEAD_CHARS and header_or_empty(raw[:HEAD_CHARS]) == kept | {"glossary_terms": terms}
    assert split_header(render_header({"doc_id": "D-1"}))[0]["glossary_terms"] is None
    # 판의 번호와 내용 해시는 머리말을 다시 쓰는 것과 상관없음
    digest = content_hash(meta, body)
    assert digest == "d2d2588244a7b3b8af9b2a26ee9077b75277e05ac75b704467f7b1cd7bd0c533" and version_id(meta["doc_id"], "v1.0", digest) == "da1ef2eb-dd06-505c-ab99-0ec21cc1b568"


def test_header_carries_level_and_rule_edge_keys_without_changing_the_content_hash():
    """5.1: 등급·규칙 엣지 키가 머리말에 적혀 되읽힘. 내용 해시의 키(5.2)는 그대로라 해시는 변하지 않음."""
    meta = {"doc_id": "D-1", "security_level": "A", "step_prev": ["D-0"], "step_next": ["D-2", "D-3"], "required_form_id": "FORM-1"}
    head, body = split_header(render_header(meta) + "본문")
    assert {k: head[k] for k in ("security_level", "step_prev", "step_next", "required_form_id")} == {
        k: meta[k] for k in ("security_level", "step_prev", "step_next", "required_form_id")} and body == "본문"
    assert "security_level" not in HASH_META_KEYS and len(HASH_META_KEYS) == 17
    assert content_hash({"doc_id": "D-1", "security_level": "A"}, "b") == content_hash({"doc_id": "D-1", "security_level": "C"}, "b")
    empty, _ = split_header(render_header({"doc_id": "D-1"}))
    assert (empty["security_level"], empty["step_prev"], empty["required_form_id"]) == (None, None, None)  # 없으면 null


def test_own_header_is_empty_when_unreadable_or_of_another_document():
    raw = render_header({"doc_id": "D-1", "title": "제목"}) + "본문"
    assert own_header(raw, "D-1")["title"] == "제목"
    for bad in (None, "", "본문", "---\ndoc_id: D-1", "---\na: [b\n---\n본문", "---\ndoc_id: D-1\neffective_from: 2026-13-45\n---\n본문",
                raw.replace("D-1", "D-2")):
        assert own_header(bad, "D-1") == {}, bad


def test_parse_source_turns_old_version_key_into_doc_version_once():
    """COMPAT(version_tag): 입구에서 옛 키를 doc_version 으로 바꿈(메인기획 대기 항목 확정 회신 ②). 호환을 지울 때 이 시험도 지움."""
    old, _ = parse_source(SRC)  # 옛 키만
    new, _ = parse_source(SRC.replace("version_tag: v1.2", "doc_version: v1.2"))
    assert old == new and old["doc_version"] == "v1.2" and "version_tag" not in old
    both, _ = parse_source(SRC.replace("version_tag: v1.2", "doc_version: v2.0\nversion_tag: v1.2"))
    assert both["doc_version"] == "v2.0"  # 둘 다 있으면 새 키


@pytest.mark.parametrize("extra", ["", "   ", "# doc_id: X", "  # title: 주석", "콜론 없는 줄"],
                         ids=["blank", "spaces", "comment", "indented-comment", "no-colon"])
def test_parse_source_skips_blank_comment_and_colonless_header_lines(extra):
    """머리말 안의 빈 줄 · 주석 줄 · 콜론 없는 줄은 키를 만들지 않음."""
    plain, plain_body = parse_source(SRC)
    meta, body = parse_source(SRC.replace("version_tag: v1.2", f"version_tag: v1.2\n{extra}"))
    assert (meta, body) == (plain, plain_body)


@pytest.mark.parametrize("key", ["step_prev", "step_next", "glossary_terms"])
@pytest.mark.parametrize("written, read", [
    ("IT-FIN-001", ["IT-FIN-001"]), ('"IT-FIN-001"', ["IT-FIN-001"]), ("IT-FIN-001  # 앞 단계", ["IT-FIN-001"]), ("[IT-FIN-001]", ["IT-FIN-001"]),
    ("", []), ('""', []), ("[]", []), ("null", []), ("~", []), ("7", 7),
])
def test_a_list_key_takes_one_value_without_brackets(key, written, read):
    assert parse_source(f"---\ndoc_id: D\n{key}: {written}\n---\n본문")[0][key] == read


def test_one_value_hashes_like_a_list_of_one_and_empty_values_as_before():
    def digest(line):
        return content_hash(*parse_source(f"---\ndoc_id: D\n{line}---\n본문"))
    assert digest("step_prev: D-1\n") == digest("step_prev: [D-1]\n") != digest("")
    assert {digest(line) for line in ("step_prev:\n", "step_prev: null\n", "step_prev: ~\n", "step_prev: []\n")} == {digest("")}


LIST_CELLS = ["step_prev", "step_next", "glossary_terms", "allowed_depts"]


@pytest.mark.parametrize("key", LIST_CELLS)
@pytest.mark.parametrize("written, read", [
    ("\n  - A-1\n  - A-2", ["A-1", "A-2"]), ("\n- A-1\n- A-2", ["A-1", "A-2"]), ("\n\n  # 첫째\n  - A-1  # 접수\n\n  - A-2", ["A-1", "A-2"]),
    (" # 앞 단계\n  - A-1", ["A-1"]), ("\n  -   \"A-1\"  # 접수\n  - 'A-2'\n  - 7", ["A-1", "A-2", "7"]),
    ("\n  - A, B\n  - \"C: D\"\n  - 10:30", ["A, B", "C: D", "10:30"]), ("\n  -\n  - A-1\n  - \"\"\n  - # 없음", ["A-1"]), ("\n  -", []),
    ("\n  - A-1\n- A-2", ["A-1", "A-2"]),
])
def test_a_list_key_takes_one_item_per_line(key, written, read):
    meta, body = parse_source(f"---\ndoc_id: D\n{key}:{written}\ntitle: 제목\n---\n- 본문")
    assert (meta[key], meta["title"], body) == (read, "제목", "- 본문")


@pytest.mark.parametrize("key", LIST_CELLS)
@pytest.mark.parametrize("written", [
    "- A-1: B", "- A-1:", "- [A-1]", "- {A-1: B}", "- - A-1", "- |\n    A-1", '- "A-1": B', "- A-1\n    이어짐", "- A-1\n    - A-2"])
def test_items_that_are_not_one_text_each_are_not_read_as_texts(key, written):
    """일부만 읽거나 글로 잘못 읽지 않고, 검사가 틀린 값으로 알리게 함."""
    assert not isinstance(parse_source(f"---\n{key}:\n  {written}\n---\n본문")[0][key], (list, str))


@pytest.mark.parametrize("key", LIST_CELLS)
def test_a_value_indented_on_the_next_line_is_told_and_the_next_cell_is_not_taken_for_it(key):
    for written in (f"{key}:\n  A-1\n", f"{key}:  # 앞 단계\n\n  # 첫째\n  [A-1]\n", f" {key}:\n   A-1: B\n"):
        meta = parse_source(f"---\n{written}title: 제목\n---\n본문")[0]
        assert meta[key] == {} and meta["title"] == "제목"
    for written in (f"{key}:\n", f"  {key}:\n  chapter_id: ch01\n", f"  {key}:\n\n # 없음\n"):  # 정말 빈 칸
        assert not parse_source(f"---\n{written}title: 제목\n---\n본문")[0][key]


def test_dashes_under_other_keys_and_said_values_change_nothing():
    for line in ("title:", "effective_to:", "step_prev: A-1", 'step_prev: ""', "allowed_depts: [FIN]"):
        meta, plain = (parse_source(f"---\n{line}\n{more}---\n본문")[0] for more in ("  - A-2\n", ""))
        assert meta == plain


def test_one_item_per_line_hashes_like_brackets():
    def digest(lines):
        return content_hash(*parse_source(f"---\ndoc_id: D\n{lines}\n---\n본문"))
    assert digest("step_prev:\n  - A-1\n  - A-2") == digest("step_prev: [A-1, A-2]")

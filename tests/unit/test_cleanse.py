"""본문 정제(W1-R4-03A 4.4)와 개인정보 마스킹(4.3). 마스킹 골든: tests/fixtures/pii_golden.json(합성 값)."""
import json
from pathlib import Path

import pytest
from masking import mask_kinds

from rag_shared.cleanse import DEFAULT_PII_TYPES, LABELS, PII_BLOCK, Bars, cleanse, find_pii, hide, mask_pii, protect_pii

GOLDEN = {k: v for k, v in json.loads((Path(__file__).parents[1] / "fixtures" / "pii_golden.json").read_text(encoding="utf-8")).items()
          if not k.startswith("_")}


def test_cleanse_rules():
    raw = "제１조（목적）\n번호 ０１０－１２３４\n<!-- 작성 메모\n여러 줄 -->본문  \t\n\n\n\n\n끝"
    assert cleanse(raw) == "제1조(목적)\n번호 010-1234\n본문\n\n\n끝"
    assert cleanse("가가") == "가가"  # NFC(첫가끝 → 완성형)
    assert cleanse("a\n\n\nb") == "a\n\n\nb"  # 빈 줄 2개는 그대로
    assert cleanse("ａｂ　ｃ") == "ａｂ　ｃ"  # 전각 영문·공백은 바꾸지 않음(숫자·하이픈·괄호만)


def test_golden_covers_every_type_with_at_least_ten_each():
    assert set(GOLDEN) == set(DEFAULT_PII_TYPES)
    assert all(len(v["masked"]) >= 10 and len(v["unchanged"]) >= 10 for v in GOLDEN.values())


@pytest.mark.parametrize("kind, text, want", [(k, t, w) for k, v in GOLDEN.items() for t, w in v["masked"]])
def test_golden_masked(kind, text, want):
    got, counts = mask_kinds(text, [kind])
    assert got == want and counts[kind] == want.count(LABELS[kind])


@pytest.mark.parametrize("kind, text", [(k, t) for k, v in GOLDEN.items() for t in v["unchanged"]])
def test_golden_unchanged(kind, text):
    assert mask_kinds(text, [kind]) == (text, {kind: 0})


def test_order_long_numbers_first_and_masked_spots_are_not_seen_again():
    # 운전면허번호(2-2-6-2)를 먼저 가려, 계좌번호 규칙(문맥 "계좌")이 그 일부를 잡지 않음
    text = "계좌 확인용 면허 11-22-333333-44, 연락처 010-1234-5678"
    assert mask_pii(text) == ("계좌 확인용 면허 ●●-●●-●●●●●●-●●, 연락처 ●●●-●●●●-●●●●",
                              {**dict.fromkeys(DEFAULT_PII_TYPES, 0), "driver_license_number": 1, "phone_number": 1})
    # 계좌 문맥 안에 있어도 휴대전화 번호는 연락처
    assert mask_kinds("입금 010-1234-5678", ["phone_number", "account_number"])[0] == "입금 [연락처]"


def test_types_and_original_value_not_kept():
    text = "주민번호 900101-1234567"
    masked, counts = mask_pii(text)
    assert "900101" not in masked and counts["resident_registration_number"] == 1
    assert mask_kinds(text, ["phone_number"]) == (text, {"phone_number": 0})  # 켜지 않은 종류는 보지 않음
    with pytest.raises(ValueError):
        mask_kinds(text, ["email"])


@pytest.mark.parametrize("text, kind", [
    ("주민번호 900101\u20131234567", "resident_registration_number"),   # en dash
    ("주민번호 900101 \u2212 1234567", "resident_registration_number"),  # 빼기 기호
    ("면허 11\u201022\u2010333333\u201044", "driver_license_number"),   # 하이픈(U+2010)
    ("연락처 010\u20141234\u20145678", "phone_number"),                  # em dash
    ("입금 계좌 110\ufe63123\ufe63456789", "account_number"),           # 작은 하이픈
])
def test_dash_lookalikes_are_separators_too(text, kind):
    """보안 검토(2026-11-30): 하이픈 모양 글자로 이어도 빠져나가지 않음. 본문의 다른 곳은 바꾸지 않음."""
    masked, counts = mask_kinds(text, [kind])
    assert counts[kind] == 1 and LABELS[kind] in masked and not any(c.isdigit() for c in masked)


@pytest.mark.parametrize("text, kind", [
    ("주민번호 900101-123\u200b4567", "resident_registration_number"),  # 폭 없는 공백
    ("연락처 010-12\u00ad34-5678", "phone_number"),                    # 소프트 하이픈
    ("면허 11-22-333\u200d333-44", "driver_license_number"),           # 폭 없는 결합자
    ("입금 계좌 110-123-4567\ufeff89", "account_number"),              # BOM 문자
])
def test_invisible_format_chars_do_not_split_numbers(text, kind):
    """보안 검토(2026-11-30): 보이지 않는 형식 문자를 끼워도 빠져나가지 않음."""
    masked, counts = mask_kinds(text, [kind])
    assert counts[kind] == 1 and not any(c.isdigit() for c in masked) and "\u200b" not in masked


@pytest.mark.parametrize("word", ["급여", "연봉", "월급", "기본급", "상여", "상한", "하한", "기준", "평균", "최저", "최고", "초임", "직책별", "직급별", "직위별"])
def test_words_of_a_pay_table_before_a_title_are_not_a_name(word):
    """직급별 연봉 기준표와 일반 직급 표현은 가리지 않음(15차 회신 1절 1번)."""
    for text in (f"연봉 {word} 부장 9,000만원", f"| 연봉 | {word} 부장 | 9,000만원 |"):
        assert mask_kinds(text, ["salary"]) == (text, {"salary": 0})


@pytest.mark.parametrize("text, want", [
    ("기준 연봉 부장 9,000만원", "기준 연봉 부장 9,000만원"),
    ("홍길동 과장 9,000만원, 연봉", "홍길동 과장 [급여], 연봉"),
    ("강 대리 연봉 4,000만원", "강 대리 연봉 [급여]"),
    ("기준 연봉 부장 9,000만원, 홍길동 과장 8,000만원", "기준 연봉 부장 [급여], 홍길동 과장 [급여]"),
    ("상한 연봉은 기준 부장, 강 대리 4,000만원", "상한 연봉은 기준 부장, 강 대리 [급여]"),
    ("직책별 연봉 부장 차장 과장 9,000만원", "직책별 연봉 부장 차장 과장 9,000만원"),  # 이어진 직함은 이름이 아님
    ("| 연봉 | 본부장 이사 | 9,000만원 |", "| 연봉 | 본부장 이사 | 9,000만원 |"),
    ("연봉 부장 홍길동 과장 9,000만원", "연봉 부장 홍길동 과장 [급여]"),
    ("연봉 부장 차장 강 대리 4,000만원", "연봉 부장 차장 강 대리 [급여]"),
])
def test_a_name_before_a_title_is_still_a_person(text, want):
    assert mask_kinds(text, ["salary"])[0] == want


@pytest.mark.parametrize("who", ["대표 홍길동", "팀장 홍길동", "부장 차장 홍길동", "재무팀장 김철수", "대표이사 허준", "과장 이상민", "부장  최우경"])
@pytest.mark.parametrize("after", ["", "의", "은", "에게"])
def test_a_name_after_a_title_is_a_person(who, after):
    """특정 사람의 연봉은 어느 문서에도 남으면 안 됨(2026-12-27 사용자). 15차 회신의 이름 + 직함에 더함."""
    assert mask_kinds(f"기준 연봉 {who}{after} 9,000만원", ["salary"])[0] == f"기준 연봉 {who}{after} [급여]"


@pytest.mark.parametrize("name", ["나길동", "라길동", "탁길동", "국길동", "어길동", "은길동", "편길동", "용길동", "남궁길동", "황보길동", "제갈길동", "선우길동",
                                  "독고길동", "사공길동", "서문길동", "남궁길"])
def test_less_common_and_two_letter_surnames_are_names_too(name):
    for after in ("", "의", "은"):
        assert mask_kinds(f"연봉 대표 {name}{after} 9,000만원", ["salary"])[0] == f"연봉 대표 {name}{after} [급여]"


@pytest.mark.parametrize("text", [
    "기준 연봉 부장 9,000만원", "부장 차장 과장 연봉 9,000만원", "대표 이사의 연봉 9,000만원", "과장 이상 연봉 5,000만원", "과장 이상은 연봉 5,000만원",
    "과장 이하의 연봉 5,000만원", "부장 연봉은 9,000만원", "부장 기본급 400만원, 성과급 별도", "부장 성과급 상여 300만원", "사원 전원의 급여 300만원",
    "임원 제외, 팀장 기준 연봉 7,000만원", "부장 임금은 월급 500만원", "팀장 한도 상여 300만원", "사원 주임 연봉 4,000만원",
    "부장 기준으로 연봉 9,000만원", "과장 이상으로 연봉 5,000만원", "팀장 임금으로 월급 500만원"])
def test_words_after_a_title_that_only_begin_like_a_surname_are_not_a_name(text):
    assert mask_kinds(text, ["salary"]) == (text, {"salary": 0})


def test_two_pass_overlap_merges_without_leaking_or_corrupting():
    text = "110-123<!-- 010-1234-5678 -->-456789"
    found = find_pii(text, Bars(least=0.05))
    assert len(found) == 1 and found[0].kind == "account_number"
    assert all(a.end <= b.start for a, b in zip(found, found[1:]))
    masked = hide(text, found)
    assert len(masked) == len(text) and not any(ch.isdigit() for ch in masked)


def test_wider_mask_span_cannot_shadow_blocked_kind():
    text = "010<!-- 900101-1234567 -->-1234-5678"
    _, blocked, _ = protect_pii(text, PII_BLOCK, Bars())
    assert "resident_registration_number" in blocked

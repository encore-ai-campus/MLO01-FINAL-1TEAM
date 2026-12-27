"""표의 개인 급여: 사람 이름표와 급여 이름표가 한 표에 있을 때만 금액을 가림(15차 회신 1절 1번, 2026-12-27 사용자)."""
import pytest

from convert_files import docx, tbl, tc
from rag_pipeline.convert.errors import Limits
from rag_pipeline.convert.read import run
from rag_shared.cleanse import cleanse, mask_pii, protect_pii


def masked(text: str) -> str:
    once, counts = mask_pii(cleanse(text), ["salary"])
    assert mask_pii(once, ["salary"]) == (once, {"salary": 0}) and once.count("[급여]") == counts["salary"]
    return once


def table(*rows: str) -> str:
    head, *body = rows
    return "\n".join((f"| {head} |", "|---" * (head.count("|") + 1) + "|", *(f"| {row} |" for row in body)))


@pytest.mark.parametrize("rows, want", [
    (("성명 | 직급 | 연봉", "홍길동 | 과장 | 5,200만 원", "김철수 | 대리 | 4,100", "이영희 | 사원 | 3,900만원", "박민수 | 사원 | ", "합계 | | 17,000"),
     ("성명 | 직급 | 연봉", "홍길동 | 과장 | [급여]", "김철수 | 대리 | [급여]", "이영희 | 사원 | [급여]", "박민수 | 사원 |", "합계 | | [급여]")),
    (("**성 명** | 연 봉", "홍길동 | 5,200"), ("**성 명** | 연 봉", "홍길동 | [급여]")),
    (("성명(한글) | 2026년 연봉 | 비고", "홍길동 | 52,000,000 | 교통비 30만원 별도"), ("성명(한글) | 2026년 연봉 | 비고", "홍길동 | [급여] | 교통비 [급여] 별도")),
    (("성명/직급 | 상여", "홍길동/과장 | 월 300만"), ("성명/직급 | 상여", "홍길동/과장 | 월 [급여]")),
    (("사번 | 실지급액 | 지급일", "2026001 | KRW3,200,000 | 2026-03-25"), ("사번 | 실지급액 | 지급일", "2026001 | KRW[급여] | 2026-03-25")),
    (("담당자 | 보수", "홍길동 과장 | 5,200"), ("담당자 | 보수", "홍길동 과장 | [급여]")),
    (("이름 | 퇴직금 | 근속", "남궁민수 | 12,000,000.50 | 12년"), ("이름 | 퇴직금 | 근속", "남궁민수 | [급여] | 12년")),
    (("성명 | 급여", r"홍길동\|개발 | 350만/월"), ("성명 | 급여", r"홍길동\|개발 | [급여]/월")),
    # 머리가 첫 줄이 아님
    (("2026년 급여 대장 | | ", "성명 | 직급 | 연봉", "홍길동 | 과장 | 52,000,000"), ("2026년 급여 대장 | |", "성명 | 직급 | 연봉", "홍길동 | 과장 | [급여]")),
    (("인적사항 | | 급여 | ", "성명 | 직급 | 1월 | 2월", "홍길동 | 과장 | 3,500,000 | 3,600,000"), ("인적사항 | | 급여 |", "성명 | 직급 | 1월 | 2월", "홍길동 | 과장 | [급여] | [급여]")),
    # 이름표의 오른쪽에 값
    (("성명 | 홍길동", "연봉 | 5,200만 원"), ("성명 | 홍길동", "연봉 | [급여]")),
    (("성명 | 홍길동 | 김철수 | 이영희", "연봉 | 5,200 | 협의 | 4,100"), ("성명 | 홍길동 | 김철수 | 이영희", "연봉 | [급여] | 협의 | [급여]")),
    (("구분 | 홍길동 | 김철수", "연봉 | 5,200 | 4,100", "연차 | 15 | 12"), ("구분 | 홍길동 | 김철수", "연봉 | [급여] | [급여]", "연차 | 15 | 12")),
    (("성명 | 홍길동 | 직급 | 과장", "연봉 | 5,200 | 사번 | 10234"), ("성명 | 홍길동 | 직급 | 과장", "연봉 | [급여] | 사번 | 10234")),
    (("성명: 홍길동 | 연봉: 5,200", "입사 | 2026-03-02"), ("성명: 홍길동 | 연봉: [급여]", "입사 | 2026-03-02")),
])
def test_pay_next_to_a_person_is_hidden(rows, want):
    got = masked(table(*rows)).split("\n")
    assert [" ".join(line.strip("| ").split()) for line in (got[0], *got[2:])] == [" ".join(line.strip("| ").split()) for line in want]


@pytest.mark.parametrize("rows", [
    ("직급 | 연봉", "L1 | 3,600만 원", "과장 | 5,200만 원"), ("직급명 | 기본급 | 상여", "대리 | 300만 원 | 100만 원"),
    ("구분 | 연봉", "정규직 | 3,600만 원"), ("구분 | 신입 | 경력", "연봉 | 3,600만 원 | 5,000만 원"), ("구분 | 지급률 | 한도액", "성과급 | 100 | 300만 원"),
    ("이름 | 기본급", "L1 | 3,600만 원"), ("이름 | 직급 연봉", "주니어 | 3,600만 원"), ("담당자 | 수당", "인사팀장 | 300,000원"),
    ("성명 | 연차일수 | 입사일", "홍길동 | 15 | 2026-03-02"), ("시스템명 | 유지보수 비용", "그룹웨어 | 3,000,000원"), ("제품명 | 금액", "노트북 | 1,500,000원"),
    ("성명 | 보수교육 이수 시간", "홍길동 | 1200"), ("성명 | 급여일 | 급여 호봉", "홍길동 | 25일 | 12호봉"), ("성명 | 성과급 지급률", "홍길동 | 120%"),
    ("성명 | 급여 등급 | 적용", "홍길동 | L2 | 2026년 3월"), ("성명 | 연봉", " | "),
])
def test_tables_without_a_persons_pay_stay_as_they_are(rows):
    text = table(*rows)
    assert masked(text) == cleanse(text)


def test_only_the_table_that_names_people_is_touched():
    text = table("성명 | 연봉", "홍길동 | 5,200") + "\n\n" + table("직급 | 연봉", "과장 | 5,200")
    assert masked(text) == text.replace("홍길동 | 5,200", "홍길동 | [급여]")


def test_a_row_both_rules_find_is_hidden_once():
    text = table("성명 | 연봉", "홍길동 과장 | 연봉 5,200만 원")
    assert mask_pii(text, ["salary"]) == (text.replace("5,200만 원", "[급여]"), {"salary": 1})
    assert protect_pii(text, frozenset())[0] == text.replace("5,200만 원", "[급여]")  # 신고 글도 같은 규칙


SPAN = lambda text, n: tc(text, f'<w:gridSpan w:val="{n}"/>')  # noqa: E731
DOWN = lambda text=None: tc("<w:p/>", "<w:vMerge/>") if text is None else tc(text, '<w:vMerge w:val="restart"/>')  # noqa: E731


@pytest.mark.parametrize("rows", [
    ((SPAN("인적사항", 2), SPAN("급여", 2)), ("성명", "직급", "기본급", "상여"), ("홍길동", "과장", "3,500,000", "1,000,000")),
    ((DOWN("성명"), DOWN("직급"), SPAN("급여", 2)), (DOWN(), DOWN(), "기본급", "상여"), ("홍길동", "과장", "3,500,000", "1,000,000")),
    ((SPAN("2026년 급여 대장", 3),), ("성명", "직급", "연봉"), ("홍길동", "과장", "52,000,000")),
    (("성명", "홍길동", "직급", "과장"), ("입사일", "2026-03-02", "연봉", "52,000,000원")),
], ids=["두 줄 머리", "세로로 합친 성명", "표를 덮는 제목", "근로계약서"])
def test_pay_ledgers_made_in_word(rows):
    text = run(docx("앞.", tbl(*rows), "끝."), "docx", Limits(max_pages=300, timeout_seconds=60)).markdown
    got = masked(text)
    assert "홍길동" in got and "[급여]" in got and ",000" not in got and ("2026-03-02" in text) == ("2026-03-02" in got)


@pytest.mark.parametrize("text, found", [
    (table("성명 | 연봉", *["홍길동 | 5,200"] * 5000), 5000), (table(" | ".join(["이름"] * 250 + ["연봉"] * 250), *[" | ".join(["홍길동"] * 250 + ["5,200"] * 250)] * 100), 25000),
    (table("성명 | 연봉", "(" * 200_000), 0), (table("성명 | 연봉", "홍길동 | " + "1" * 200_000), 1), (table("성명 | 연봉", "홍길동 | 1" + " " * 200_000 + "x"), 1)])
def test_large_tables_take_time_in_step_with_their_length(text, found):
    assert mask_pii(text, ["salary"])[1]["salary"] == found

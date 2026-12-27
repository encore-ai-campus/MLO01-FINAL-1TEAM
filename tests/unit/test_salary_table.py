"""표의 개인 급여: 사람 이름표와 급여 이름표가 한 표에 있을 때만 금액을 가림(15차 회신 1절 1번, 2026-12-27 사용자)."""
import pytest

from convert_files import docx, grid, lines, pdf, tbl, tc
from rag_pipeline.convert.errors import Limits
from rag_pipeline.convert.read import run
from rag_shared.cleanse import cleanse, mask_pii, protect_pii
from rag_shared.salary import salary_notices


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


@pytest.mark.parametrize("between, following", [
    ("\n\n## 제2조\n", table("출장 | 300,000원", "당직 | 50,000원")),  # 새 조의 표
    ("\n\n", table("항목 | 한도", "숙박 | 300,000원")),  # 값이 아니라 머리로 시작하는 표
    ("\n\n첫 줄\n둘째 줄\n", table("출장 | 300,000원", "당직 | 50,000원")), ("\n\n", table("출장 | 300,000원 | 1박", "당직 | 50,000원 | 1일"))])
def test_the_table_after_a_ledger_is_another_table(between, following):
    text = cleanse(table("성명 | 연봉", "홍길동 | 52,000,000") + between + following)
    assert masked(text) == text.replace("52,000,000", "[급여]")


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


@pytest.mark.parametrize("text, left", [
    # 급여 낱말이 없는 열의 금액
    (table("성명 | 직급 | 기본급 | 식대 | 합계 | 공제계 | 차인지급액", "홍길동 | 과장 | 3,500,000 | 200,000 | 3,700,000 | 410,000 | 3,290,000"), ["홍길동", "과장"]),
    (table("성명 | 연봉 |  | 근속", " | 조정 전 | 조정 후 | ", "홍길동 | 50,000,000 | 52,000,000 | 12년"), ["12년"]),
    # 이름표의 다른 말
    *((table(f"{head} | {pay}", f"{name} | 12,500"), []) for head, pay, name in (
        ("근로자명", "연봉", "홍길동"), ("직원 이름", "연봉", "홍길동"), ("이름/직급", "연봉", "홍길동/과장"), ("직급/이름", "연봉", "과장/홍길동"), ("성명", "시급", "홍길동"), ("성명", "봉급", "홍길동"),
        ("성명", "지급총액", "홍길동"), ("성명", "2026년 상반기 성과급 지급액", "홍길동"), ("부서장", "연봉", "홍길동"), ("대상자", "퇴직금", "이영자"))),
    # 이름표 없이 이름만
    *((table(*rows), []) for rows in (("구분 | 연봉", "홍길동 | 52,000,000원", "김철수 | 41,000,000원"), (" | 연봉", "홍길동 과장 | 52,000,000원"), ("항목 | 홍길동 | 김철수", "연봉 | 52,000,000원 | 41,000,000원"),
                                      ("2026년 연봉 현황 | ", "홍길동 | 52,000,000원", "김철수 | 41,000,000원"))),
    # 사람마다 한 표
    *((f"{above}\n\n" + table("기본급 | 식대", "3,500,000원 | 200,000원"), []) for above in ("성명: 홍길동", "**성명** : 홍길동 / 직급: 과장", "### 홍길동 과장", "홍길동")),
    # 쪽을 넘으며 갈라진 표
    *((table("성명 | 직급 | 연봉", "홍길동 | 과장 | 52,000,000") + f"\n{between}\n" + table("남궁민수 | 부장 | 77,000,000", "김철수 | 대리 | 41,000,000"), []) for between in ("", "(주)가나다 급여 대장 2쪽\n")),
    # 한 칸 · 한 줄
    ("성명: 홍길동, 연봉: 52,000,000원", []), (table("성명: 홍길동 / 연봉: 52,000,000원 | 입사 2026-03-02", " | "), ["2026-03-02"]),
    ("홍길동 과장의 퇴직금은 1,200만 원이다.", []), ("홍길동의 성과급 5,000,000원", []), ("홍길동 연봉 52,000,000원", []),
])
def test_no_figure_stays_beside_a_person(text, left):
    got = masked(text)
    assert "[급여]" in got and ",0" not in got and ",5" not in got and "만 원" not in got and all(word in got for word in left)


KEPT = [
    ("구분 | 대상자 | 지급액", "결혼 | 본인 | 500,000원", "출산 | 배우자 | 300,000원", "사망 | 조부모 | 200,000원"), ("대상자 | 수당", "전문가 | 시간당 100,000원", "강사 | 시간당 70,000원"),
    ("구분 | 사원 | 연구원 | 선임연구원", "기본급 | 3,000,000원 | 3,400,000원 | 4,100,000원"), ("직급 | 사원 | 조장 | 반장", "직책수당 | 0원 | 100,000원 | 200,000원"),
    ("구분 | 인상 전 | 인상 후", "사원 기본급 | 2,800,000원 | 2,900,000원"), ("구분 | 전년도 | 금년도", "급여 | 120,000,000원 | 130,000,000원"), ("구분 | 지원금", "육아휴직 수당 | 500,000원"),
    ("담당자 | 업무 | 수당", "연구팀 | 당직 | 50,000원", "공무팀 | 당직 | 50,000원"), ("대상자 | 월 지급액", "연구원 | 3,000,000원", "보조원 | 2,000,000원"), ("대상자 | 지급액", "임신부 | 300,000원", "유공자 | 200,000원"), ("대상자 | 지급액", "장학생 | 1,000,000원"),
    ("구분 | 월 임금", "미화원 | 2,300,000원", "경비원 | 2,400,000원", "조리원 | 2,500,000원"), ("구분 | 수당", "모범상 | 200,000원", "우수상 | 100,000원"), ("항목 | 수당", "주차 | 50,000원", "유류비 | 200,000원"),
    ("구분 | 고정형 | 변동형", "기본급 | 3,000,000원 | 2,500,000원"), ("부서장 | 수당 전결 한도", "팀장 | 1,000,000원"),
]


@pytest.mark.parametrize("rows", KEPT)
def test_figures_of_a_rule_stay_and_are_named_for_a_person_to_look_at(rows):
    text = cleanse(table(*rows))
    assert masked(text) == text and salary_notices(text, 0) in ((), ("WARN:SALARY_TABLE_LEFT:1",))


@pytest.mark.parametrize("text", [
    "담당: 홍길동 과장\n\n" + table("직급 | 수당", "과장 | 300,000원"), "홍길동 과장\n\n" + table("직급 | 수당", "과장 | 300,000원", "부장 | 500,000원"),
    table("성명 | 부서", "홍길동 | 인사팀") + "\n\n## 제2조\n" + table("출장 | 300,000원", "당직 | 50,000원"),
    "본인 및 회사의 사원인 연대보증인의 퇴직금 범위에서 130만원을 한도로 한다.", "계정을 부여해 팀장이 지시하고 임금 350만 원을 준다.", "채용시 임금 2,500,000원", "인정한 급여 300만 원"])
def test_a_person_nearby_does_not_hide_the_figures_of_a_rule(text):
    assert masked(text) == text


def test_what_a_person_has_to_look_at():
    ledger, grades = table("성명 | 연봉", "홍길동 | 5,200", "김철수 | 4,100"), table("직급 | 연봉", "과장 | 5,200만 원")
    foreign, numbers = table("이름 | 연봉", "Maria Santos | 41,000,000원"), table("순번 | 연봉", "1 | 52,000,000원")
    text, counts = mask_pii("\n\n".join((ledger, grades, foreign, numbers)), ["salary"])
    assert salary_notices(text, counts["salary"]) == ("WARN:SALARY_HIDDEN:2", "WARN:SALARY_TABLE_LEFT:3")
    assert salary_notices(mask_pii(ledger)[0], 2) == ("WARN:SALARY_HIDDEN:2",)
    # 급여 칸에 금액이 없으면 알리지 않음: 비율 · 기간, 급여와 상관없는 열의 금액
    assert salary_notices(table("구분 | 가산수당 | 비고", "야간 | 통상임금의 50% | 한도 1,000만 원"), 0) == () == salary_notices(table("제도 | 급여 기준", "출산휴가 | 최초 60일 유급, 축하금 100만 원"), 0) == salary_notices("글만 있음", 0)


def test_a_ledger_that_runs_over_a_pdf_page():
    rows = [("성명", "직급", "연봉"), *((name, "과장", "52,000,000") for name in ("홍길동", "김철수", "이영희"))]
    pages = pdf(lines("급여 대장") + grid(60, 740, [120, 100, 160], rows), lines("급여 대장 2쪽", top=800) + grid(60, 780, [130, 100, 150], [("남궁민수", "부장", "77,000,000")], height=30))
    got = masked(run(pages, "pdf", Limits(max_pages=300, timeout_seconds=60)).markdown)
    assert "남궁민수" in got and ",000" not in got


def test_a_name_above_the_table_in_word():
    got = masked(run(docx("홍길동 과장", tbl(("연봉", "52,000,000원"), ("적용일", "2026-01-01"))), "docx", Limits(max_pages=300, timeout_seconds=60)).markdown)
    assert ",000" not in got and "2026-01-01" in got


@pytest.mark.parametrize("text, found", [
    (table("구분 | 연봉", *["홍길동 | 5,200"] * 5000), 5000), ("\n".join(["| 1 | 2 |\n"] * 20_000), 0),
    (table("성명 | 연봉", *["홍길동 | 5,200"] * 5000), 5000), (table(" | ".join(["이름"] * 250 + ["연봉"] * 250), *[" | ".join(["홍길동"] * 250 + ["5,200"] * 250)] * 100), 25000),
    (table("성명 | 연봉", "(" * 200_000), 0), (table("성명 | 연봉", "홍길동 | " + "1" * 200_000), 1), (table("성명 | 연봉", "홍길동 | 1" + " " * 200_000 + "x"), 1)])
def test_large_tables_take_time_in_step_with_their_length(text, found):
    assert mask_pii(text, ["salary"])[1]["salary"] == found

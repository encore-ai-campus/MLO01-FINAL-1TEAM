"""옮겨 오는 문서의 분류(04 ERD v2.1 62 · 64 · 65 · 701줄): 애매하면 보류하고, 부서 하나보다 넓게는 정하지 않음."""
import random

import pytest

from rag_pipeline.auto_classify import Company, Paper, Term, classify, looks_top_secret
from rag_shared.policy_settings import DEFAULTS

NAMES = {"HR": "인사팀", "FIN": "재무팀", "ENG": "개발팀", "SLS": "영업팀", "COMMON": "전사 공통", "OLD": "폐지팀"}
TERMS = [Term("ENG", ("배포", "릴리스")), Term("ENG", ("AR", "코드 리뷰")), Term("ENG", ("장애 대응",)), Term("ENG", ("모니터링",)), Term("SLS", ("견적",)),
         Term("HR", ("연차",)), Term("FIN", ("정산",)), Term("COMMON", ("회의",)), Term("OLD", ("팩스",))]
COMPANY = Company(TERMS, NAMES, frozenset(NAMES) - {"OLD"})


def judge(title="", body="", *folders, **policy):
    return classify(Paper(title, body, folders), COMPANY, DEFAULTS["auto_classify"].model_copy(update=policy))


@pytest.mark.parametrize("title, body, folders, dept, confidence", [
    ("배포", "", (), "ENG", 3 / 6),                                                # 제목 하나로는 못 넘음
    ("배포", "모니터링 한다", (), "ENG", 4 / 7),
    ("배포와 코드 리뷰", "", (), "ENG", 6 / 9),
    ("배포", "배포 배포 릴리스", (), "ENG", 3 / 6),                                # 용어 하나는 한 번만, 가장 무거운 자리로
    ("", "## 제1조 (목적)\n배포를 정한다.\n## 제2조\n모니터링", (), "ENG", 4 / 7),  # 제1조는 제목만큼
    ("", "제1조의2 배포", (), "ENG", 1 / 4),
    ("안내", "배포", ("자료", "개발팀"), "ENG", 4 / 7),                             # 폴더 이름
    ("장애대응", "", (), "ENG", 3 / 6),                                            # 한글은 띄어쓰기와 상관없이
    ("market", "", (), None, 0.0), ("ar 안내", "", (), "ENG", 3 / 6),               # 영문은 낱말째로
    ("회의", "", ("전사 공통",), None, 0.0),                                       # 전사 공통은 부서가 아님
    ("", "", (), None, 0.0),
])
def test_the_score_of_the_best_department(title, body, folders, dept, confidence):
    got = judge(title, body, *folders)
    assert (got.dept, got.confidence) == (dept, round(confidence, 4))


@pytest.mark.parametrize("got, hold", [
    (judge("배포와 코드 리뷰"), None),
    (judge("배포와 코드 리뷰", min_confidence=6 / 9 + 0.001), "low_confidence"), (judge("배포와 코드 리뷰", min_confidence=0.6667), None),
    (judge("배포와 견적"), "low_confidence"), (judge(), "low_confidence"),
    (judge("연차", "", "인사팀"), "sensitive_dept"), (judge("연차", "", "인사팀", sensitive_depts=()), None),
    (judge("배포 코드 리뷰", "연차"), None), (judge("배포 코드 리뷰", "연차 정산"), "sensitive_dept"),       # 1/7 = 0.14, 2/8 = 0.25
    (judge("배포 코드 리뷰", "연차", sensitive_share=1 / 7), "sensitive_dept"),
    (judge("팩스", "", "폐지팀"), "low_confidence"),                                                          # 폐지된 부서
    *((judge("배포와 코드 리뷰", f"이 글은 {word} 이다"), "manual_review") for word in ("정리 해고", "기밀", "대외비", "비공개")),
    (judge("배포와 코드 리뷰", "이 글은 기밀 이다", hold_words=()), None),
    (judge("배포와 코드 리뷰", "문의 010-1234-5678"), "manual_review"), (judge("배포와 코드 리뷰", "| 성명 | 연봉 |\n|---|---|\n| 홍길동 | 52,000,000 |"), "manual_review"),
    (judge("배포와 코드 리뷰", "| 직급 | 연봉 |\n|---|---|\n| 과장 | 52,000,000원 |"), "manual_review"), (judge("배포와 코드 리뷰", "서버 한도는 52,000,000원이다."), None),  # 가리지 않고 남는 급여
])
def test_anything_doubtful_is_held(got, hold):
    assert got.hold == hold


def test_a_top_secret_paper_is_told_apart():
    assert looks_top_secret(Paper("", "이 글은 극 비 이다")) and looks_top_secret(Paper("극비 안내", "")) and not looks_top_secret(Paper("대외비", "기밀"))
    for text in ("적극 비교한다", "소극\n비용", "태극 비치"):
        assert not looks_top_secret(Paper("", text))


@pytest.mark.parametrize("place", [{"folders": ("개발팀", "{}")}, {"name": "배포({})"}, {"name": "{}_배포"}, {"left_out": "본사 {} 1부"}, {"title": "{} 배포와 코드 리뷰"}, {"body": "{}"}])
def test_marks_of_secrecy_count_wherever_they_are(place):
    def paper(word):
        return Paper(**{"title": "배포와 코드 리뷰", "body": ""} | {key: tuple(v.format(word) for v in value) if isinstance(value, tuple) else value.format(word) for key, value in place.items()})
    policy = DEFAULTS["auto_classify"]
    assert looks_top_secret(paper("극비")) and not looks_top_secret(paper("대외비"))
    assert classify(paper("대외비"), COMPANY, policy).hold == "manual_review" and classify(paper("공개"), COMPANY, policy).hold is None


def test_a_header_that_cannot_be_read_waits_for_a_person():
    assert classify(Paper("배포와 코드 리뷰", "", is_unread=True), COMPANY, DEFAULTS["auto_classify"]).hold == "manual_review"


@pytest.mark.parametrize("title, body, hold", [("배포와 코드 리뷰", "", None), ("배포와 코드 리뷰", "| 담당 | 900101 | 1234567 |", "manual_review"),
                                               ("배포와 코드 리뷰 900101 1234567", "", "manual_review")])
def test_a_number_left_after_masking_waits_for_a_person_in_any_format(title, body, hold):
    assert judge(title, body).hold == hold


def test_only_a_plain_department_is_published():
    pick = random.Random(7)
    words = [word for term in TERMS for word in term.words] + ["대외비", "전 직원", "공개", "제1조", "\n", "ALL_EMP", "PUBLIC"]
    for _ in range(300):
        got = judge(" ".join(pick.choices(words, k=4)), " ".join(pick.choices(words, k=20)), pick.choice(list(NAMES.values())))
        assert got.hold is not None or got.dept in COMPANY.active - {"HR", "FIN", "COMMON"}


@pytest.mark.parametrize("title, body, kind", [
    ("출장 규정", "", "official_policy"), ("안내", "제1조 (목적)", "official_policy"), ("규정 안내", "", "ojt_guide"),
    ("휴가 신청서", "제1조", "standard_template"), ("표준 양식 모음", "", "standard_template"), ("신입 안내", "", "ojt_guide"),
])
def test_the_kind_of_the_document(title, body, kind):
    assert judge(title, body).doc_type == kind


def test_the_company_chooses_the_words_of_the_title():
    words = {"rule_title_words": ("기준서",), "form_title_words": ("신고서",)}
    assert [judge(title, **words).doc_type for title in ("출장 기준서", "기준서 안내", "분실 신고서 모음", "출장 규정", "휴가 신청서")] == [
        "official_policy", "ojt_guide", "standard_template", "ojt_guide", "ojt_guide"]

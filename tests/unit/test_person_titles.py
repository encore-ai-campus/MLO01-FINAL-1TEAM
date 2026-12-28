"""회사가 더한 직함(설정 `input_pii_policy.person_titles`)을 급여 가리기의 모든 자리가 같이 보는지. 이름은 지어낸 것이고, 이름만으로는 사람인지 알 수 없는 것을 씀."""
import pytest
from test_salary_table import table

from rag_api.contracts.qa import ConversationTurn
from rag_api.feedback.service import protect_texts
from rag_api.qa.rewrite import sanitize_history
from rag_api.shared.question_pii import without_pii
from rag_api.shared.reasons import check_reason
from rag_pipeline.auto_classify import Company, Paper, classify
from rag_pipeline.candidate_answer import Dropped, surface
from rag_pipeline.convert_step import must_be_read, version_warnings
from rag_shared.cleanse import mask_pii
from rag_shared.person_names import people
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.processing import Branch, Previous, Processed, Source, decide_branch
from rag_shared.source_header import header_pii

DEFAULT = DEFAULTS["input_pii_policy"]
NONE = parse_setting("input_pii_policy", {"questions": "mask"})  # 질문도 가리는 회사
TITLES = ("매니저", "프로", "PM", "총괄 매니저")
POLICY = parse_setting("input_pii_policy", {"person_titles": list(TITLES), "questions": "mask"})
PAY = "탁봄 매니저의 연봉은 5,200만 원이다."


def masked(text, titles=TITLES):
    return mask_pii(text, ["salary"], titles)[0]


@pytest.mark.parametrize("text", [
    PAY, "탁봄 매니저 급여 5,200만 원", "매니저 탁봄의 급여는 5,200만 원", "탁봄 PM 의 연봉 5,200만 원", "탁봄 총괄  매니저의 연봉은 5,200만 원", "탁봄 프로에게 급여 5,200만 원",
    table("이름 | 연봉", "탁봄 매니저 | 5,200만 원"), table("이름 | 연봉", "매니저/탁산호 | 5,200만 원")])
def test_an_added_title_shows_whose_pay_it_is(text):
    assert masked(text, ()) == text and masked(text) == text.replace("5,200만 원", "[급여]")


@pytest.mark.parametrize("text", [
    table("직급 | 연봉", "매니저 | 5,200만 원", "프로 | 4,100만 원"), "매니저의 연봉 상한은 5,200만 원이다.", "사내 교육 프로그램 성과급은 300만 원이다.", "해당 매니저의 연봉은 5,200만 원이다.",
    "매니저급 연봉 5,200만 원", "회의 PMO 급여 300만 원"])
def test_a_table_of_titles_and_longer_words_stay(text):
    assert masked(text) == masked(text, ()) == text


def test_a_table_with_two_titles_is_a_pay_scale_even_under_a_name():
    """앞 글이 한 사람이어도 직함이 둘 넘게 이름표로 오면 직급별 기준표(코드의 직함과 같음)."""
    text = "김민준\n\n" + table("구분 | 매니저 | 프로", "연봉 | 3,000,000원 | 3,400,000원")
    assert masked(text) == text and masked(text, ()).count("[급여]") == 2


def test_every_way_in_gives_the_same_answer():
    """한 곳만 빠지면 가린 판과 검수 판정이 갈림."""
    for policy, hides in ((NONE, False), (POLICY, True)):
        want = PAY.replace("5,200만 원", "[급여]") if hides else PAY
        assert check_reason(PAY, policy) == (want, ["WARN:PII_IN_REASON"] if hides else [])
        assert protect_texts({"comment": PAY}, policy) == ({"comment": want}, ["WARN:PII_IN_REASON"] if hides else [])
        assert without_pii(PAY, policy, "t") == want and masked(PAY, policy.person_titles) == want
        [turn] = sanitize_history([ConversationTurn(role="user", content=PAY)], DEFAULTS["qa_history"], pii_policy=policy)
        assert turn.content == want
        assert header_pii({"title": PAY}, policy) == (["DATA:PII_IN_HEADER:title:salary"] if hides else [], [])


def test_what_is_left_and_what_is_moved_see_the_titles_too():
    """급여 낱말이 없는 긴 글: 틀림없는 이름이라도 직함을 알아야 사람으로 봄."""
    text = "김민준 매니저 앞으로 낸 것이 52,000,000원이며 " + "그 밖의 글이 길게 이어져 짧은 문장이 아니게 되는 것을 보려고 적은 말이고 " * 3
    for policy, left in ((NONE, ()), (POLICY, ("WARN:SALARY_LEFT:1",))):
        warnings = version_warnings((), Processed(Branch("new_doc"), {"title": ""}, body=text), policy.person_titles)
        assert warnings == left and must_be_read(warnings, policy) == bool(left)
        moved = classify(Paper("안내", text), Company([], {}, frozenset(), policy.person_titles), DEFAULTS["auto_classify"])
        assert (moved.hold == "manual_review") == bool(left)


def test_the_same_file_becomes_a_new_version_once_the_titles_hide_more():
    source = Source({}, PAY, True)
    stored = Previous("same", ("v1.0",), current_body=PAY)
    assert [decide_branch(source, stored, digest="same", hide=lambda text, titles=titles: masked(text, titles)).kind for titles in ((), TITLES)] == ["skip", "version_up"]


def test_a_person_with_the_title_is_not_a_term():
    assert surface("탁봄 매니저", "담당은 탁봄 매니저 이다") == "탁봄 매니저"
    with pytest.raises(Dropped, match="personal"):
        surface("탁봄 매니저", "담당은 탁봄 매니저 이다", TITLES)


def test_the_patterns_are_built_once_and_empty_titles_are_not_written():
    assert people(TITLES) is people(tuple(POLICY.person_titles))
    assert "person_titles" not in DEFAULT.model_dump(mode="json") and POLICY.model_dump(mode="json")["person_titles"] == list(TITLES)
    assert parse_setting("input_pii_policy", {"person_titles": []}) == DEFAULT


def test_letters_of_a_title_are_not_a_pattern():
    assert masked("탁봄 매니저의 연봉은 5,200만 원", ("매.저", "(매니저")) == "탁봄 매니저의 연봉은 5,200만 원"

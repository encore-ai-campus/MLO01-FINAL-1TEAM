"""사람 이름 판정(급여 가리기와 용어 후보가 같이 씀). 이름은 지어낸 것."""
import pytest

from rag_shared.person_names import is_clear_name, is_name, names_a_person


@pytest.mark.parametrize("text, plain, clear", [
    ("홍길동", True, True), ("남궁민수", True, True), ("김○○", True, True), ("홍길동 과장", True, True), ("과장 홍길동", True, True), ("홍길동님", True, True), ("이영자", True, True), ("박지후", True, True),
    ("김재원", True, True), ("박성일", True, True), ("이은비", True, False), ("김구", True, False),  # 이름표가 있을 때만
    *((word, False, False) for word in ("배우자", "연구원", "연구팀", "지원금", "인상전", "조정후", "전년도", "구분", "설명", "이사회", "정규직", "지급일", "모범상", "직원", "과장", "Maria Santos", "")),
])
def test_a_cell_that_holds_a_name(text, plain, clear):
    label = text.replace(" ", "")
    assert (is_name(label, text), is_clear_name(label, text)) == (plain, clear)


@pytest.mark.parametrize("text, want", [
    ("성명: 홍길동", True), ("**이름** : 김재원 / 과장", True), ("성명:", False), ("이름: 구분", False), ("성명: 설명", False),
    ("홍길동 과장", True), ("강 대리", True), ("회사의 사원", False), ("부여해 팀장이", False), ("해당 팀장", False)])
def test_a_sentence_that_names_a_person(text, want):
    assert names_a_person(text) is want

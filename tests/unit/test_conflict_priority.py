"""등록된 규정 충돌 쌍의 우선순위(`knowledge_engine/conflict_priority.py`): 전사와 세칙을 가르는 판정 하나, 회사 기본값과 쌍마다의 값, 보이는 글."""
import hashlib
import json
import os
import subprocess
import sys
from datetime import date
from types import SimpleNamespace as NS

import pytest

from rag_api.contracts.qa import ConversationTurn
from rag_api.knowledge_engine.conflict_priority import Pair, Policy, Side, card, department_rule, for_llm, guidance, rule_on, to_show
from rag_api.qa import prompt
from rag_shared.policy_settings import DEFAULTS, parse_setting

NAMES = {"HR": "인사", "FIN": "재무", "SLS": "영업", "CX": "고객지원", "COMMON": "전사 공통"}
POLICY = Policy("department", DEFAULTS["answer_texts"], NAMES)


def side(doc_id, owner, *depts) -> Side:
    """열람 부서를 적으면 부서 한정, 안 적으면 전 직원 공개."""
    return Side(doc_id, f"{doc_id} 규정", owner, "B" if depts else "C", depts or ("ALL_EMP",))


COMPANY, SALES, HR, FIN = side("CO", "COMMON"), side("SLS-1", "SLS"), side("HR-1", "HR"), side("FIN-1", "FIN")
ONLY_SALES, ONLY_CX = side("SLS-B", "SLS", "SLS"), side("CX-B", "CX", "CX")
D_GRADE = Side("PUB", "공개 규정", "HR", "D", ("PUBLIC",))


@pytest.mark.parametrize("a, b, rule", [
    (COMPANY, SALES, SALES),                                   # 한쪽만 전사 공통 소관
    (COMPANY, ONLY_SALES, ONLY_SALES),
    (HR, ONLY_SALES, ONLY_SALES), (D_GRADE, ONLY_SALES, ONLY_SALES),  # 전 직원 공개(C · D)와 부서 한정
    (HR, FIN, None),                                           # 소관이 달라도 둘 다 전 직원에게 적용됨
    (ONLY_SALES, ONLY_CX, None), (COMPANY, side("CO-2", "COMMON"), None),
    (COMPANY, side("CO-B", "COMMON", "HR"), side("CO-B", "COMMON", "HR"))])
def test_one_place_says_which_document_is_the_department_rule(a, b, rule):
    assert department_rule(a, b) == department_rule(b, a) == rule


@pytest.mark.parametrize("a, b, default, stored, ruling", [
    (COMPANY, SALES, "department", {}, ("document", "SLS-1")),
    (COMPANY, SALES, "company_wide", {}, ("document", "CO")),
    (COMPANY, SALES, "ask_owner", {}, ("ask_owner", None)),
    (HR, ONLY_SALES, "department", {}, ("document", "SLS-B")), (HR, ONLY_SALES, "company_wide", {}, ("document", "HR-1")),
    *((HR, FIN, default, {}, ("ask_owner", None)) for default in ("department", "company_wide", "ask_owner")),
    *((COMPANY, SALES, default, {"priority": "document", "priority_doc_id": "CO"}, ("document", "CO")) for default in ("department", "company_wide", "ask_owner")),
    *((COMPANY, SALES, default, {"priority": "ask_owner"}, ("ask_owner", None)) for default in ("department", "company_wide")),
    (HR, FIN, "department", {"priority": "each_own"}, ("each_own", None)),
    (ONLY_SALES, ONLY_CX, "department", {}, ("each_own", None)), (ONLY_SALES, ONLY_CX, "ask_owner", {}, ("each_own", None)),  # 함께 볼 부서가 없음: 세칙이면 독자적
    (side("A", "SLS", "SLS", "FIN"), side("B", "FIN", "FIN"), "department", {}, ("ask_owner", None)),                       # 하나라도 겹침
    (HR, side("HR-2", "HR"), "department", {"priority": "each_own"}, ("ask_owner", None)),                                 # 정한 뒤에 소관이 같아짐
    (HR, side("HR-3", "HR", "HR"), "department", {"priority": "each_own"}, ("ask_owner", None)),                           # 한쪽이 부서 한정이어도
    (COMPANY, SALES, "department", {"priority": "each_own"}, ("document", "SLS-1"))])                                      # 정한 뒤에 한쪽이 전사 공통이 됨
def test_the_priority_of_a_pair_wins_over_the_company_setting(a, b, default, stored, ruling):
    for sides in ((a, b), (b, a)):
        assert rule_on(Pair(sides, **stored), default) == ruling


def test_the_card_the_screen_and_the_llm_say_the_same():
    pair = Pair((SALES, COMPANY), ("제3조", "제2조"))
    assert card(pair, POLICY) == {"source_doc_id": "SLS-1", "target_doc_id": "CO", "target_title": "CO 규정", "clause_pair": "제3조 ↔ 제2조",
                                  "priority_rule": "「SLS-1 규정」(영업 소관)의 기준을 우선 적용합니다.", "priority_doc_id": "SLS-1"}
    assert for_llm(pair, POLICY) == {"priority_rule": card(pair, POLICY)["priority_rule"], "regulations": [
        {"title": "CO 규정", "dept_name": "전사 공통", "clause": "제2조"}, {"title": "SLS-1 규정", "dept_name": "영업", "clause": "제3조"}]}
    assert guidance(Pair((HR, FIN)), POLICY) == (None, "어느 쪽을 따를지 정해지지 않았습니다. 재무 · 인사에 확인해 주세요.")
    assert guidance(Pair((HR, FIN), priority="each_own"), POLICY) == (None, "「FIN-1 규정」은(는) 재무에, 「HR-1 규정」은(는) 인사에 적용됩니다.")
    assert guidance(Pair((COMPANY, side("CO-2", "COMMON"))), POLICY)[1] == "어느 쪽을 따를지 정해지지 않았습니다. 문서 관리 부서에 확인해 주세요."  # 전사 공통은 물어볼 부서가 아님
    assert guidance(Pair((COMPANY, SALES), priority="ask_owner"), POLICY)[1] == "어느 쪽을 따를지 정해지지 않았습니다. 영업에 확인해 주세요."
    # 인사 소관이지만 영업에만 열린 세칙: 관리하는 부서가 아니라 적용되는 부서
    assert "「HR-S 규정」은(는) 영업에" in guidance(Pair((side("HR-S", "HR", "SLS"), side("HR-H", "HR", "HR"))), POLICY)[1]
    # 소관이 열람 부서에 들면 다른 열람 부서의 이름은 알리지 않음
    assert "고객지원" not in guidance(Pair((side("X", "SLS", "SLS", "CX"), side("Y", "FIN", "FIN"))), POLICY)[1]
    texts = parse_setting("answer_texts", {"conflict_priority": "{title} 먼저", "conflict_ask_owner": "{dept_names} 문의"})
    assert guidance(pair, Policy("company_wide", texts, NAMES)) == ("CO", "CO 규정 먼저")


def test_which_pairs_are_shown():
    """R2: 부서 세칙이 근거에 있거나 그 부서의 사람일 때. 가를 수 없는 쌍은 늘. 같은 쌍은 한 장."""
    both = {"CO": [Pair((COMPANY, SALES))], "SLS-1": [Pair((SALES, COMPANY))]}
    assert [p.sides[0].doc_id for p in to_show(both, set(), {"CO", "SLS-1"}).values()] == ["CO"]
    assert [p.sides[0].doc_id for p in to_show(dict(reversed(both.items())), set(), {"CO", "SLS-1"}).values()] == ["CO"]
    only_company = {"CO": both["CO"]}
    assert not to_show(only_company, {"FIN"}, {"CO"}) and to_show(only_company, {"SLS"}, {"CO"})
    shared = {"HR-1": [Pair((HR, side("S", "SLS", "SLS", "CX")))]}  # 영업 소관이지만 고객지원에도 적용되는 세칙
    assert to_show(shared, {"CX"}, {"HR-1"}) and not to_show(shared, {"FIN"}, {"HR-1"})
    assert to_show({"HR-1": [Pair((HR, FIN))]}, {"SLS"}, {"HR-1"})


def test_the_labels_do_not_depend_on_the_hash_seed():
    code = ("import json, test_conflict_priority as t\n"
            "pairs = {d: [t.Pair(s, c)] for d, s, c in (('HR-1', (t.HR, t.FIN), ('인사 조', '재무 조')), ('FIN-1', (t.FIN, t.HR), ('재무 조', '인사 조')))}\n"
            "print(json.dumps([t.for_llm(p, t.POLICY) for p in t.to_show(pairs, {'FIN', 'HR'}, {'HR-1', 'FIN-1'}).values()], ensure_ascii=False))")
    env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}
    out = {subprocess.run([sys.executable, "-W", "ignore", "-c", code], env=env | {"PYTHONHASHSEED": str(seed)}, capture_output=True, text=True, check=True).stdout for seed in range(1, 5)}
    assert [json.loads(line)[0]["regulations"] for line in out] == [[{"title": "FIN-1 규정", "dept_name": "재무", "clause": "재무 조"}, {"title": "HR-1 규정", "dept_name": "인사", "clause": "인사 조"}]]


def _messages(conflicts, history=()):
    doc = NS(source_tier=1, title="여비 규정", dept_owner="FIN", effective_from=date(2026, 1, 1))
    evidence = [NS(doc=doc, content="1일 12,000원\n둘째 줄", section_path="제1장 > 제3조 (식대)")]
    return prompt.messages(evidence, "식대 한도는?", date(2026, 12, 28), [("FIN", "재무")], conflicts, history=history)


def test_an_answer_without_a_conflict_gets_the_same_words_as_before():
    """지문은 3번 규칙을 갈아 끼우기 전의 코드(547f03e2)로 낸 것."""
    got = [_messages([], history) for history in ((), [ConversationTurn(role="user", content="앞 질문")])]
    assert hashlib.sha256(json.dumps(got, ensure_ascii=False).encode()).hexdigest() == "db047ff006659b2c46f340242eff9d5886b79393c9afe29a28c8288c217eccfd"


def test_only_the_third_rule_changes_for_an_answer_with_a_conflict():
    system, user = (m["content"] for m in _messages([for_llm(Pair((HR, FIN)), POLICY)]))
    before, after = prompt.SYSTEM_PROMPT.splitlines(), system.splitlines()
    first = before.index("3. 전사 공통 규정 vs 부서 최신 세칙 충돌 시 처리:")
    fourth = next(line for line in before if line.startswith("4. "))
    assert after[:first] == before[:first] and after[after.index(fourth):] == before[before.index(fourth):]
    rule = "\n".join(after[first:after.index(fourth)])
    assert "부서 최신 세칙" not in rule and "두 근거를 모두 인용" in rule and "소속 부서를 보고 우선순위를 스스로 바꾸지 말고" in rule and "정해지지 않았다고 적혀 있으면" in rule and "`priority_rule`" in rule and "`regulations`" in rule
    assert "어느 쪽을 따를지 정해지지 않았습니다" in user
    assert _messages([for_llm(Pair((HR, FIN)), POLICY)], [ConversationTurn(role="user", content="앞")])[0]["content"] == system + prompt.MULTITURN_SYSTEM_APPENDIX


def test_nobody_else_compares_a_document_with_the_company_department():
    """전사 규정과 세칙을 가르는 판정이 다시 흩어지지 않게."""
    from pathlib import Path
    apps = Path(prompt.__file__).parents[1]
    found = {str(path.relative_to(apps)) for part in ("qa", "documents", "knowledge_engine") for path in (apps / part).rglob("*.py") if "COMMON_DEPT" in path.read_text(encoding="utf-8")}
    assert found == {"knowledge_engine/conflict_priority.py"}

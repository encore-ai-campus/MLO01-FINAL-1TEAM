"""`system_setting('answer_texts')` — 검색 · 답변 · 원문 보기가 화면에 내는 안내 문구. 다음 요청부터 반영됨.

기본값의 원문은 QA 기준서 v2.1(3.1 근거 부족, 3.2 협조 안내, 1.1 표준 양식 머리말, 3.3 시행 예정 · 면책)과 협업안내 v2.4 3.1절(개인 정보 안내 여섯).
개인 정보 안내의 `default` 와 규정 충돌의 셋은 원문이 없어 백엔드가 정한 글이다. 안 적은 칸은 기본값으로 읽는다. 문구는 한 줄이고 HTML 이 아니라 글로만 그려진다.
중괄호는 그 칸에 정해진 `{이름}` 만 받는다: 폭 지정(`{title:>9999999}`) 같은 채우기 문법이 요청마다 메모리를 쓰지 않게.
DB CHECK(증분 20261231_05)와 판정이 같고 통합 시험이 견준다. 면책 부서가 있는 부서인지는 저장하는 API 가 본다.
근거 부족 문구에 "볼 수 없는 문서가 있다"는 뜻을 적으면 존재 은닉(QA 기준서 3.1)이 깨진다. 글의 뜻이라 막지 못한다.
"""
import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints, model_validator

from rag_shared.policy.who import DeptCode, PolicyModel, check_unique

NOT_ONE_LINE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
TEXT_MAX = 500


def _text(needed: str | tuple[str, ...] = (), *others: str):
    """한 줄 문구. `needed` 는 꼭 있어야 하는 `{이름}`, `others` 는 써도 되는 것."""
    must = (needed,) if isinstance(needed, str) else needed
    slots = [f"{{{name}}}" for name in (*must, *others)]

    def check(text: str) -> str:
        if text != text.strip() or NOT_ONE_LINE.search(text):
            raise ValueError("must be one line without surrounding whitespace")
        if missing := [slot for slot in slots[:len(must)] if slot not in text]:
            raise ValueError(f"must contain {missing[0]}")
        rest = re.sub("|".join(map(re.escape, slots)), "", text) if slots else text
        if "{" in rest or "}" in rest:
            raise ValueError(f"braces may only be used for {', '.join(slots) or 'nothing here'}")
        return text
    return Annotated[str, StringConstraints(strict=True, min_length=1, max_length=TEXT_MAX), AfterValidator(check)]


Text = _text()


class LegalDisclaimer(PolicyModel):
    text: Text = "※ 본 답변은 사내 규정 원문에 기반한 안내이며 최종 법적·노무적 유권해석은 인사/법무 담당 부서의 확인이 필요합니다."
    depts: tuple[DeptCode, ...] = ("HR", "LGL")  # 이 부서가 소관인 문서를 인용하면 붙임. 비우면 붙이지 않음

    @model_validator(mode="after")
    def check_depts(self):
        check_unique(self.depts, "depts")
        if "*" in self.depts:
            raise ValueError("'*' is not a department code here")
        return self


class PersonalGuides(PolicyModel):
    """개인 · 실시간 정보를 물을 때 알려 주는 회사의 메뉴. 어느 낱말이 어느 안내인지는 `rag_api/rules/rules.yaml`."""
    approval: Text = "기안하신 문서의 결재 진행 상태는 사내 그룹웨어 [전자결재] 메뉴에서 확인해 주세요."
    corporate_card: Text = "개인별 법인카드 사용·미정산 및 출장비 정산 내역은 [재무 정산 시스템]에서 확인해 주세요."
    customer_case: Text = "개별 고객 문의 및 환불 건 처리 현황은 [CS/상담 관리 시스템]에서 확인해 주세요."
    year_end_tax: Text = "개인별 연말정산 환급액 및 정산 내역은 사내 그룹웨어 [급여/연말정산] 메뉴에서 확인해 주세요."
    payroll: Text = "개인별 급여 및 급여명세서는 사내 그룹웨어 [급여명세서] 메뉴에서 확인해 주세요."
    attendance: Text = "개인별 잔여 연차 및 휴가 사용 내역은 사내 그룹웨어 [근태/휴가] 메뉴에서 확인해 주세요."
    default: Text = "개인별·실시간 정보는 사내 규정 문서에 없어 조회할 수 없습니다. 사내 그룹웨어의 해당 메뉴에서 확인해 주세요."  # 맞는 메뉴가 없을 때


class AnswerTexts(PolicyModel):
    insufficient: Text = "질문하신 내용과 일치하는 사내 규정 근거를 찾지 못했습니다."
    cooperation_request: _text("dept_name", "dept_owner") = (  # 소관 부서의 표시 이름, 부서 코드
        "[열람 권한 안내] 요청하신 내용과 관련된 문서는 {dept_name}({dept_owner}) 소관 내부 한정 문서입니다. 열람이 필요한 경우 "
        "표준 업무협조전(STD-OPS-021)을 통해 {dept_name} 부서장에게 열람 협조를 요청해 주세요.")
    standard_template_header: _text("title") = (  # 인용에 공식 사규가 없을 때의 머리말. 인용한 첫 문서의 제목
        "현재 본 질문에 직접 해당하는 사내 공식 조항이 없어, 공공 표준 양식([{title}])을 기준으로 안내합니다.")
    scheduled_revision: _text("effective_from") = "[안내] 본 규정은 {effective_from} 시행 예정인 개정판 기준입니다."  # YYYY-MM-DD
    # 규정 충돌: 우선하는 쪽이 있을 때, 정해지지 않았을 때(물어볼 부서의 이름들), 부서마다 따로 적용될 때
    conflict_priority: _text("title", "dept_name") = "「{title}」({dept_name} 소관)의 기준을 우선 적용합니다."
    conflict_ask_owner: _text("dept_names") = "어느 쪽을 따를지 정해지지 않았습니다. {dept_names}에 확인해 주세요."
    conflict_each_own: _text(("title", "dept_name", "other_title", "other_dept_name")) = (
        "「{title}」은(는) {dept_name}에, 「{other_title}」은(는) {other_dept_name}에 적용됩니다.")
    legal_disclaimer: LegalDisclaimer = LegalDisclaimer()
    personal_guides: PersonalGuides = PersonalGuides()


GUIDES = tuple(PersonalGuides.model_fields)
DEFAULT_ANSWER_TEXTS = AnswerTexts()

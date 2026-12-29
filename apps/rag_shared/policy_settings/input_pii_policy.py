"""`system_setting('input_pii_policy')` — 입력 개인정보 거부 · 가림 종류(정책 설정화 계획 1.1 C5 · D2).

보안 회신 전에는 거부 종류를 지금 5종 밖으로 줄이지 못하고(더 막기만), 둘의 합은 알려진 7종(`cleanse.LABELS`)이며 겹치지 않는다(끄기 없음, ①).
`person_titles` 는 특정 사람의 급여를 찾을 때 코드의 직함(`person_names.TITLES`)에 더하는 회사의 직함이다. 더하기만 하고 빼는 칸은 없다: 빼면 급여가 드러난다. 새로 처리하는 글부터 듣는다.
`questions` 는 찾기와 답변에 들어온 질문 · 앞 대화와 캡처에서 읽은 글을 가릴지이다: `off` 는 쓰인 그대로, `mask` 는 가림(막을 종류가 든 앞 대화는 뺌). 다음 요청부터 듣는다.
`feedback` 은 신고에 적은 질문 · 답변 · 의견을 볼지이다: `off` 는 쓰인 그대로 저장, `protect` 는 막을 종류면 거부하고 나머지는 가림. 처리 메모와 관리 사유는 이 값과 상관없이 늘 봄.
`documents` 는 문서에서 걸렸을 때 하는 일이다. 지금은 `review`(가리지 않고 검수로) 하나이고, 찾는 것은 끄지 못한다. 어느 종류든 걸리면 검수로 가므로 `block_types` 와 상관없다.
점수 넷은 몇 점부터 걸린 것으로 볼지이다(규칙마다 정한 값이지 잰 확률이 아님, `pii_rules` · `salary`). 기본값보다 낮추어 더 넓게 볼 수만 있음: 올리면 찾지 않는 것과 같음.
`document_score` 는 문서의 번호, `hide_score` 는 저절로 가리거나 막는 곳(사유 · 켰을 때의 질문과 신고 · 내보내기 · LLM 에 보내는 글)의 번호.
`salary_check_score` 부터는 급여인지 사람이 확인할 금액, `salary_person_score` 부터는 특정 사람의 급여: 저절로 가리는 곳은 이것만 가리고, 문서는 승인할 때 사유를 물음.
길이와 개수의 한계는 원문 없음: `auto_classify` 의 낱말과 같게 둔다.
"""
from typing import Annotated, Literal

from pydantic import Field, model_serializer, model_validator

from rag_shared.cleanse import LABELS, PII_BLOCK, SURE, Bars
from rag_shared.policy.who import PolicyModel, check_unique
from rag_shared.policy_settings.auto_classify import Words


class InputPiiPolicy(PolicyModel):
    block_types: tuple[str, ...] = tuple(k for k in LABELS if k in PII_BLOCK)
    mask_types: tuple[str, ...] = tuple(k for k in LABELS if k not in PII_BLOCK)
    person_titles: Words = ()
    questions: Literal["off", "mask"] = "off"
    feedback: Literal["off", "protect"] = "off"
    documents: Literal["review"] = "review"
    document_score: Annotated[float, Field(strict=True, ge=0.01, le=SURE)] = 0.05
    hide_score: Annotated[float, Field(strict=True, ge=0.05, le=SURE)] = SURE
    salary_check_score: Annotated[float, Field(strict=True, ge=0.01, le=0.3)] = 0.3
    salary_person_score: Annotated[float, Field(strict=True, ge=0.3, le=0.7)] = 0.7

    @property
    def hides(self) -> Bars:
        """저절로 가리거나 막는 곳의 기준."""
        return Bars(self.person_titles, self.hide_score, self.salary_person_score)

    @model_serializer(mode="wrap")
    def _written_only(self, dump):
        """뒤에 더한 항목은 기본값이면 저장할 값에 적지 않음: 그 항목을 모르는 옛 앱은 적힌 값을 거부하고, 되돌리기 SQL 도 멈춤."""
        written = dump(self)
        for name in type(self).model_fields.keys() - {"block_types", "mask_types"}:
            if getattr(self, name) == type(self).model_fields[name].default:
                written.pop(name, None)
        return written

    @model_validator(mode="after")
    def check_types(self):
        check_unique(self.block_types, "block_types")
        check_unique(self.mask_types, "mask_types")
        block, mask = set(self.block_types), set(self.mask_types)
        if not (block | mask) <= set(LABELS):
            raise ValueError("unknown pii type")
        if not PII_BLOCK <= block:
            raise ValueError("block_types must keep the current blocked types")
        if block & mask or block | mask != set(LABELS):
            raise ValueError("block_types and mask_types must split all known pii types")
        return self


# 안내 글의 종류 이름과 순서. `…번호` 끼리는 "번호" 를 한 번만 붙여 지금 글(주민·외국인등록·여권·운전면허·카드·계좌번호)과 같게 씀
_NUMBERED = {"resident_registration_number": "주민·외국인등록", "passport_number": "여권", "driver_license_number": "운전면허",
             "card_number": "카드", "account_number": "계좌"}
_PLAIN = {"phone_number": "연락처", "salary": "급여"}


def pii_phrase(types) -> str:
    """종류 목록 → 안내 글의 종류 부분. 기본 막을 종류면 `주민·외국인등록·여권·운전면허·카드·계좌번호`(Swagger · 오류 문구 공용)."""
    numbered = [name for kind, name in _NUMBERED.items() if kind in types]
    plain = [name for kind, name in _PLAIN.items() if kind in types]
    return "·".join([*(["·".join(numbered) + "번호"] if numbered else []), *plain])

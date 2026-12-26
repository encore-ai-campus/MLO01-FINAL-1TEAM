"""`system_setting('input_pii_policy')` — 입력 개인정보 거부 · 가림 종류(정책 설정화 계획 1.1 C5 · D2).

보안 회신 전에는 거부 종류를 지금 5종 밖으로 줄이지 못하고(더 막기만), 둘의 합은 알려진 7종(`cleanse.LABELS`)이며 겹치지 않는다(끄기 없음, ①).
"""
from pydantic import model_validator

from rag_shared.cleanse import LABELS, PII_BLOCK
from rag_shared.policy.permission import PolicyModel, _check_unique


class InputPiiPolicy(PolicyModel):
    block_types: tuple[str, ...] = tuple(k for k in LABELS if k in PII_BLOCK)
    mask_types: tuple[str, ...] = tuple(k for k in LABELS if k not in PII_BLOCK)

    @model_validator(mode="after")
    def check_types(self):
        _check_unique(self.block_types, "block_types")
        _check_unique(self.mask_types, "mask_types")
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

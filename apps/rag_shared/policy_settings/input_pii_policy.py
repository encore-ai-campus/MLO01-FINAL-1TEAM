"""`system_setting('input_pii_policy')` — 입력 개인정보 거부 · 가림 종류(정책 설정화 계획 1.1 C5 · D2).

보안 회신 전에는 거부 종류를 지금 5종 밖으로 줄이지 못하고(더 막기만), 둘의 합은 알려진 7종(`cleanse.LABELS`)이며 겹치지 않는다(끄기 없음, ①).
"""
from pydantic import model_validator

from rag_shared.cleanse import LABELS, PII_BLOCK
from rag_shared.workflow_policy import PolicyModel, _check_unique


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

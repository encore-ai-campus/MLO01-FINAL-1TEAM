"""`system_setting('qa_history')` — 답변에 앞 대화를 쓰는 방법. 모든 칸이 필수이고 DB CHECK(증분 20261225_01)와 범위가 같다."""
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt

from rag_shared.policy.permission import PolicyModel


class QaHistoryPolicy(PolicyModel):
    prompt_turns: Annotated[StrictInt, Field(ge=0, le=999_999_999)]  # 답변 프롬프트에 넣는 앞 대화의 턴 수(0 이면 넣지 않음). 끝은 fn_setting_is_int 의 9자리
    include_assistant: StrictBool  # 앞 답변(assistant 턴)도 넣을지. 외부 LLM 에는 이 값과 관계없이 사용자 턴만
    rewrite_mode: Literal["always", "heuristic", "off"]  # 이어지는 질문을 단독 질문으로 다시 쓰기


DEFAULT_QA_HISTORY = QaHistoryPolicy(prompt_turns=4, include_assistant=True, rewrite_mode="always")

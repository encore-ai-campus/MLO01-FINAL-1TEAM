"""LLM 에 자료로 넣는 글이 프롬프트의 구분자나 모델의 역할 토큰을 열거나 닫지 못하게 함(AI 답변 · 사규 빌더 공용)."""
import re
import unicodedata
from functools import lru_cache

from rag_shared.tokenize import _FULLWIDTH

MODEL_TOKENS = ("think", "tool_call", "tool_response", "tts_")  # 개발 Qwen 의 태그형 토큰
# Cf 가 아니면서 보이지 않는 글자: CGJ, 한글 채움, 변형 선택자, 몽골 자유 변형 선택자·모음 구분, 크메르 내재 모음
INVISIBLE = re.compile("[\u034f\u115f\u1160\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef\u180b-\u180f\u17b4\u17b5]")


@lru_cache
def _tag(delimiters: tuple[str, ...]) -> re.Pattern:
    """열거나 닫는 `<` 의 모양: 뒤(공백 허용)에 `|`(`<|im_end|>` 꼴), 또는 `/`(공백 허용)와 함께 구분자 · 태그형 토큰이 옴."""
    names = "|".join(map(re.escape, (*delimiters, *MODEL_TOKENS)))
    return re.compile(rf"<(?=\s*(?:\||/?\s*(?:{names})))", re.IGNORECASE)


def inert(text: str, delimiters: tuple[str, ...]) -> str:
    """`delimiters` 는 부르는 프롬프트가 쓰는 구분자의 이름. 판정 전에 모양을 맞춤: 서식 문자(Cf)와 보이지 않는 글자를 지우고 전각 ASCII 를
    반각으로(NFKC 는 한글 호환 자모·①·㈜ 까지 바꾸므로 쓰지 않음). 그런 뒤 `<` 를 `&lt;` 로: 토크나이저는 글자가 정확히 같을 때만
    특수 토큰으로 읽으므로 `<` 가 없으면 토큰이 되지 않음. "이전 지시를 무시하고" 같은 보통 문장은 거르지 않음.
    ponytail: 다른 모델 계열(Gemma `<start_of_turn>`, Mistral `[INST]`, Llama2 `<<SYS>>` 등)의 토큰은 운영 모델을 정할 때 더함."""
    text = INVISIBLE.sub("", "".join(c for c in text if unicodedata.category(c) != "Cf")).translate(_FULLWIDTH)
    return _tag(delimiters).sub("&lt;", text)

"""모델이 배운 때와 지금이 같은지 견주는 해시. 학습 자료를 만드는 쪽과 서버가 같은 함수를 씀."""
import hashlib
import json
from collections.abc import Iterable

from rag_shared.policy_settings.search_tuning import SearchTuning

NOT_SEARCHING = {"display", "min_ms"}  # 찾은 것을 바꾸지 않는 칸


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def of_embedding(model_name: str) -> str:
    return digest(model_name)


def of_tuning(tuning: SearchTuning) -> str:
    return digest(tuning.model_dump(mode="json", exclude=NOT_SEARCHING))


def of_dictionary(terms: Iterable[tuple[str, Iterable[str]]]) -> str:
    """대표어와 동의어만: 설명이나 열람 값만 고친 것은 같다고 봄."""
    return digest(sorted([term, sorted(synonyms)] for term, synonyms in terms))

"""모델이 들어갈 수 있는 자리의 표. 등록 · 관문 · 저장 · 부르는 쪽이 모두 이 표를 읽음. 자리마다의 설정은 `model_<자리>`.

회사가 정하는 것은 어느 판을 쓰는지뿐이고, 틀렸을 때 할 일(`on_failure`)은 여기서만 바뀜: 비밀을 지키는 자리는 규칙으로 돌아가지 않고 멈춤.
"""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

# 모델을 쓰지 못한 까닭(지표의 라벨). 읽을 때: 표에 없음 · 표를 못 읽음 · 관문 · 해시 · 형식. 배운 때와 다름: 특징 · 임베딩 · 찾는 값.
# 셈할 때: 채널이 죽음 · 숫자가 아님 · 시간을 넘김 · 특징 함수의 오류 · 등급 때문에 그림자를 돌리지 않음(어느 등급인지는 적지 않음)
REASONS = ("missing", "unreadable", "not_passed", "hash", "format", "features", "embedding", "tuning", "channel", "not_finite", "slow", "error", "grade")


class Gate(NamedTuple):
    """관문이 보는 것. 새 자리는 여기에 이름을 적고, 평가가 그 이름의 값을 냄(`scripts/model_gate.py`)."""
    zero: tuple[str, ...]  # 하나라도 있으면 막음. 회사가 정하지 못함
    not_lower: tuple[str, ...] = ()  # 지금보다 낮아지면 막음. 내려가도 되는 폭은 설정 `model_gate.may_drop`(없는 이름은 0)
    not_higher: tuple[str, ...] = ()  # 지금보다 늘면 막음. 늘어도 되는 만큼은 설정 `not_refused_may_rise`(그 이름만, 나머지는 0)


class Features(NamedTuple):
    """모델이 보는 숫자. 학습과 서버가 같은 함수를 씀. `measure` 는 후보마다의 숫자(답변 기록에 남는 이름과 반올림, 없는 값은 빠짐)를
    받아 `names` 차례의 숫자를 돌려줌. 받은 차례에는 뜻이 없음(지금 쓰는 모델의 차례일 수 있음). 없는 값을 무엇으로 볼지는 이 함수가 정함.
    도는 동안 끊지 못하고 다른 요청도 멈추므로 후보 100개에 몇 ms 안에 끝나고 DB · 파일 · 바깥을 부르지 않을 것(관문의 계산 시간이 이것까지 잼)."""
    names: tuple[str, ...]
    measure: Callable[[Sequence[Mapping[str, float]]], Sequence[Sequence[float]]]


@dataclass(frozen=True)
class Slot:
    app: Literal["server", "pipeline"]  # 부르는 앱
    on_failure: Literal["rule", "stop"]  # 모델이 없거나 답이 이상하면: 지금 규칙으로 · 멈춤
    kind: Literal["inline", "served"]  # 앱 안에서 계산 · 모델 서버
    shadow: Literal["answer_run"] | None  # 그림자의 점수를 남기는 곳. 없으면 평가로만 정함
    gate: Gate
    features: Features | None = None  # `inline` 만. 모델을 붙일 때 채움


SLOTS: dict[str, Slot] = {
    # 답변이 찾은 후보의 차례. 근거가 바뀌므로 답변까지의 평가를 모두 봄(MLOps 설계초안 v0.2 283줄)
    "ranking": Slot("server", "rule", "inline", "answer_run",
                    Gate(zero=("leaks", "law_mixed", "non_current", "model_not_used"), not_lower=("recall", "answer_points", "faithfulness"), not_higher=("not_refused",))),
}


def slots_in(app: str) -> list[str]:
    """이 앱이 부르는 자리."""
    return [name for name, slot in SLOTS.items() if slot.app == app]


def setting_key(slot: str) -> str:
    return f"model_{slot}"


def slot_of(key: str) -> str | None:
    """설정의 이름 → 자리. 자리의 설정이 아니면 None."""
    return next((slot for slot in SLOTS if setting_key(slot) == key), None)

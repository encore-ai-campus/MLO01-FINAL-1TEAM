"""앱 안에서 계산하는 모델: 곱해서 더한 것(`weights`)과 나무들의 합. JSON 만 받아 읽는 동안 코드가 실행되지 않음.

도는 계산은 도중에 끊을 수 없으므로 크기를 읽을 때 막고(나무와 마디의 수, 자식 번호가 부모보다 커서 돌지 않음), 후보마다 시계를 봄.
"""
import math
import time
from collections.abc import Sequence
from typing import Annotated

from pydantic import Field, StrictInt, StringConstraints, field_validator, model_validator

from rag_shared.policy.who import PolicyModel

MAX_BYTES = 1024 * 1024  # DB CHECK(증분 20261228_03)와 같음
MAX_TREES, MAX_NODES = 500, 20_000
LIMIT_S = 0.05  # 한 번의 계산. 앱을 지키는 값이라 설정이 아님: 관문이 허용하는 계산 시간의 위 끝과 같음

Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Split = tuple[Annotated[StrictInt, Field(ge=0)], Number, StrictInt, StrictInt]  # 특징의 번호, 기준(이하면 왼쪽), 왼쪽, 오른쪽
Tree = tuple[Split | tuple[Number], ...]


class Unusable(Exception):
    """이 모델로 정하지 못함. `reason` 은 지표의 라벨."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class TrainedWith(PolicyModel):
    """배운 때의 값의 해시(`trained_with`). 빈 칸은 모름."""
    embedding: Digest | None = None
    search_tuning: Digest | None = None
    dictionary: Digest | None = None


class InlineModel(PolicyModel):
    slot: Name
    features: Annotated[tuple[Name, ...], Field(min_length=1, max_length=200)]
    base: Number = 0.0
    weights: tuple[Number, ...] = ()  # 비었으면 나무만
    trees: Annotated[tuple[Tree, ...], Field(max_length=MAX_TREES)] = ()
    trained_with: TrainedWith

    @field_validator("features")
    @classmethod
    def _once(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(names)) != len(names):
            raise ValueError("features must not repeat")
        return names

    @model_validator(mode="after")
    def _bounded(self):
        if not (self.weights or self.trees):
            raise ValueError("weights or trees must be given")
        if self.weights and len(self.weights) != len(self.features):
            raise ValueError("weights must match features")
        if sum(map(len, self.trees)) > MAX_NODES:
            raise ValueError("too many nodes")
        for tree in self.trees:
            _check_tree(tree, len(self.features))
        return self


def _check_tree(tree: Tree, features: int) -> None:
    if not tree:
        raise ValueError("a tree must not be empty")
    splits = [(at, *node) for at, node in enumerate(tree) if len(node) == 4]
    if any(feature >= features for _, feature, *_ in splits):
        raise ValueError("a node must use a known feature")
    if any(not at < child < len(tree) for at, _, _, *children in splits for child in children):
        raise ValueError("a node must point to later nodes")


def parse(text: str) -> InlineModel:
    """틀린 모델은 `ValueError`(pydantic). 들어온 값은 오류 글에 넣지 않음."""
    if len(text.encode()) > MAX_BYTES:
        raise ValueError("the model is too large")
    return InlineModel.model_validate_json(text)


def score(model: InlineModel, rows: Sequence[Sequence[float]], started: float, limit_s: float = LIMIT_S) -> list[float]:
    """줄마다의 점수. 하나라도 숫자가 아니거나 `started`(단조 시계)부터 시간을 넘으면 `Unusable`."""
    out = []
    for row in rows:
        if len(row) != len(model.features) or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in row):
            raise Unusable("not_finite")
        total = model.base + sum(w * v for w, v in zip(model.weights, row)) + sum(_leaf(tree, row) for tree in model.trees)
        if not math.isfinite(total):
            raise Unusable("not_finite")
        if time.monotonic() - started > limit_s:
            raise Unusable("slow")
        out.append(total)
    return out


def _leaf(tree: Tree, row: Sequence[float]) -> float:
    node = tree[0]
    while len(node) == 4:
        node = tree[node[2] if row[node[0]] <= node[1] else node[3]]
    return node[0]

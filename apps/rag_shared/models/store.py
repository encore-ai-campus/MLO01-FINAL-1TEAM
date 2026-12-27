"""표 `model_artifact` 에서 모델을 읽음(APP · PIPE 공용). 서버는 MLflow 와 저장소를 읽지 않음(경계 계약 0절 1번)."""
import hashlib
from dataclasses import dataclass
from typing import Annotated

from pydantic import StringConstraints

from rag_shared.models import inline
from rag_shared.models.inline import InlineModel, Unusable
from rag_shared.models.slots import SLOTS, setting_key
from rag_shared.policy.who import PolicyModel
from rag_shared.policy_settings.model_slot import ModelRef

ROW_SQL = "SELECT kind, content, sha256, (gate ->> 'passed')::boolean AS passed FROM model_artifact WHERE slot = $1 AND version = $2"


Label = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")]


class ServedModel(PolicyModel):
    """모델 서버에 올라간 모델의 이름과 판. 주소는 환경 변수라 여기 없음."""
    name: Label
    version: Label


@dataclass(frozen=True)
class Held:
    """설정이 가리킨 판을 읽은 것. 쓸 수 없으면 `model` 이 비고 `reason` 이 까닭."""
    ref: ModelRef
    model: InlineModel | ServedModel | None = None
    reason: str | None = None


class ModelStopped(RuntimeError):
    """`stop` 자리의 모델을 쓸 수 없음: 부르는 쪽은 그 일을 끝내지 않고 멈춤."""


def read_row(slot: str, ref: ModelRef, row) -> InlineModel | ServedModel:
    """표의 한 줄 → 모델. 쓸 수 없으면 `Unusable`."""
    if row is None:
        raise Unusable("missing")
    if not row["passed"]:
        raise Unusable("not_passed")
    if not (row["sha256"] == ref.sha256 == hashlib.sha256(row["content"].encode()).hexdigest()):
        raise Unusable("hash")
    if row["kind"] != SLOTS[slot].kind:
        raise Unusable("format")
    try:
        return inline.parse(row["content"]) if row["kind"] == "inline" else ServedModel.model_validate_json(row["content"])
    except ValueError:
        raise Unusable("format") from None


def features_fit(slot: str, model: InlineModel | ServedModel) -> bool:
    """모델이 보는 숫자가 이 코드의 것인지. 모델 서버의 모델은 해당 없음."""
    if not isinstance(model, InlineModel):
        return True
    features = SLOTS[slot].features
    return features is not None and model.features == features.names


async def load(conn, slot: str, ref: ModelRef) -> Held:
    try:
        model = read_row(slot, ref, await conn.fetchrow(ROW_SQL, slot, ref.version))
        return Held(ref, model)
    except Unusable as e:
        return Held(ref, reason=e.reason)


def usable(slot: str, held: Held | None) -> InlineModel | ServedModel | None:
    """쓸 모델. 없거나 못 쓰면 자리 표대로: `rule` 은 None(지금 규칙), `stop` 은 `ModelStopped`."""
    if held is not None and held.model is not None:
        return held.model
    if SLOTS[slot].on_failure == "stop":
        raise ModelStopped(f"{setting_key(slot)}: {held.reason if held else 'none'}")
    return None

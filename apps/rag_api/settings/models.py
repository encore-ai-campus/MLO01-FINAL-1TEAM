"""설정이 가리킨 모델을 읽어 앱에 둠. 설정 스냅샷과 따로 읽음: 표를 못 읽어도 다른 설정과 앱의 시작은 그대로이고, 그동안은 자리 표의 규칙으로 돎."""
import asyncio
import logging

import asyncpg

from rag_api.contracts.common import ApiError
from rag_api.knowledge_engine import ranking
from rag_api.settings import ontology
from rag_shared import metrics
from rag_shared.models import store, trained_with
from rag_shared.models.inline import Unusable
from rag_shared.models.slots import setting_key, slot_of, slots_in
from rag_shared.models.store import Held
from rag_shared.policy_settings.model_slot import ModelRef

log = logging.getLogger(__name__)
ROLES = ("champion", "shadow")
READ_LIMIT_S = 3.0  # 표가 잠겨 있어도 앱의 시작이 멈추지 않게. 넘으면 다음 갱신에 다시
UNREADABLE = "unreadable"


def _wanted(snapshot) -> list[tuple[str, ModelRef]]:
    chosen = [(slot, getattr(snapshot, setting_key(slot))) for slot in slots_in("server")]
    return list(dict.fromkeys((slot, ref) for slot, choice in chosen for ref in (choice.champion, choice.shadow) if ref))


async def follow(state, conn) -> None:
    """설정 스냅샷을 적용한 뒤마다. 이미 읽은 판은 다시 읽지 않고(표는 넣기만 됨), 못 읽은 것만 다시. 실패해도 올리지 않음."""
    held: dict = getattr(state, "models", {})
    now = {}
    for slot, ref in _wanted(state.settings_snapshot):
        before = held.get((slot, ref))
        now[slot, ref] = before if before and before.model else await _read(conn, slot, ref)
    wanted = set(_wanted(state.settings_snapshot))  # 읽는 사이 더 새 설정이 적용됐으면 그쪽이 읽은 것을 지우지 않음
    good = {key: h for key, h in getattr(state, "models", {}).items() if h.model}
    state.models = {key: h for key, h in {**now, **good}.items() if key in wanted}
    _tell_what_answers(state)
    _tell_if_the_dictionary_changed(state)


def _tell_what_answers(state) -> None:
    """고른 판마다 쓰지 못하는 까닭을 둠(`not_used`). 지표는 실제로 답하는 판이라 규칙이면 0, 경고는 까닭이 바뀔 때 한 번."""
    before = getattr(state, "models_not_used", {}).values()
    now = {}
    for slot in slots_in("server"):
        choice = getattr(state.settings_snapshot, setting_key(slot))
        why = {role: (slot, ref, reason) for role in ROLES if (ref := getattr(choice, role)) and (reason := _why_not(state, slot, ref))}
        metrics.model_in_use(slot, choice.champion.version if choice.champion and "champion" not in why else 0)
        now |= {(slot, role): found for role, found in why.items()}
    state.models_not_used = now
    for slot, ref, reason in dict.fromkeys(found for found in now.values() if found not in before):
        log.warning("모델을 쓰지 못함: %s 판 %d(%s)", slot, ref.version, reason, extra={"event": "model.unusable", "key": setting_key(slot), "version": ref.version, "code": reason})


def _why_not(state, slot: str, ref: ModelRef) -> str | None:
    """읽은 것이 없으면 그 까닭. `ranking` 은 배운 때와 지금이 같은지도 봄."""
    held = state.models.get((slot, ref), Held(ref, reason="missing"))
    if held.reason or slot != ranking.SLOT:
        return held.reason
    try:
        _ready(state, state.settings_snapshot, ref)
    except Unusable as e:
        return e.reason
    return None


def not_used(state, key: str) -> list[str]:
    """설정 `key` 를 저장한 응답의 경고: 골랐지만 지금 쓰지 못하는 모델과 까닭(`REASONS`). 모델이 쓰이는지를 바꾸는 설정에만."""
    if slot_of(key) is None and key != "search_tuning":
        return []
    return [f"WARN:MODEL_NOT_USED:{setting_key(slot)}:{role}:{reason}" for (slot, role), (_, _, reason) in state.models_not_used.items()]


async def _read(conn, slot: str, ref: ModelRef) -> Held:
    try:
        async with asyncio.timeout(READ_LIMIT_S):
            return await store.load(conn, slot, ref)
    except Exception:  # 증분 전의 DB · 권한 없음 · 잠김
        return Held(ref, reason=UNREADABLE)


def _tell_if_the_dictionary_changed(state) -> None:
    """용어 사전이 배운 때와 다르면 알리기만: 용어 하나를 고쳤다고 회사 전체의 차례가 바뀌지 않게. 사전이 바뀔 때마다 한 번."""
    if not state.models or ontology._current is None:
        return
    seen = (ontology.current().fingerprint, tuple(state.models))
    if getattr(state, "models_dictionary", None) == seen:
        return
    state.models_dictionary = seen
    now = trained_with.of_dictionary((c.canonical_term, c.synonyms) for c in ontology.current().concepts)
    for (slot, ref), held in state.models.items():
        learned = held.model and getattr(held.model, "trained_with", None)
        if learned and learned.dictionary != now:
            log.warning("용어 사전이 모델이 배운 때와 다름(계속 씀): %s 판 %d", slot, ref.version, extra={"event": "model.dictionary_changed", "key": setting_key(slot), "version": ref.version})


def _ready(state, snapshot, ref: ModelRef) -> ranking.Ranker | None:
    held = getattr(state, "models", {}).get((ranking.SLOT, ref), Held(ref, reason="missing"))
    return ranking.ready(held, state.engine.cfg.embed_model, snapshot.search_tuning)


def ranker(state, snapshot, role: str) -> ranking.Ranker | None:
    """이 요청이 쓸 `ranking` 모델. `role` 은 champion · shadow. 고르지 않았거나 지금 쓸 수 없으면 None(규칙)."""
    ref = getattr(snapshot.model_ranking, role) if snapshot is not None else None
    if ref is None:
        return None
    try:
        return _ready(state, snapshot, ref)
    except Unusable as e:
        metrics.model_skipped(ranking.SLOT, e.reason, shadow=role == "shadow")
        return None


REFUSED = {"missing": "표에 없는 판입니다.", "not_passed": "관문을 통과하지 않은 판입니다.", "hash": "모델 파일의 해시가 다릅니다.", "format": "읽을 수 없는 모델입니다.",
           "features": "모델이 보는 숫자가 이 서버의 코드와 다릅니다."}


async def check_saved(conn, key: str, value: dict) -> None:
    """자리의 설정에 적은 판이 그 자리에 등록되어 관문을 지났고 이 코드의 특징으로 도는지. 다른 자리의 판은 이 자리의 표에 없는 판. 그림자로 얼마나 돌았는지는 막지 않음:
    승인하는 사람이 정하고, 막으면 기록이 지워진 뒤 앞 판으로 되돌리지 못함."""
    slot = slot_of(key)
    if slot is None:
        return
    for role in ROLES:
        if value[role] is None:
            continue
        try:
            held = await store.load(conn, slot, ModelRef(**value[role]))
        except (asyncpg.UndefinedTableError, asyncpg.InsufficientPrivilegeError):
            raise ApiError(503, "SERVICE_UNAVAILABLE", "모델을 두는 표가 아직 서버 DB 에 없습니다.") from None
        reason = held.reason or (None if store.features_fit(slot, held.model) else "features")
        if reason:
            field = f"value.{role}"
            raise ApiError(422, "VALIDATION_FAILED", f"{field}: {REFUSED[reason]}", {"field": field})

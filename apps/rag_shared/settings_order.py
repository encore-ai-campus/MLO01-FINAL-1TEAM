"""설정 스냅샷 읽기 차례 번호(APP · PIPE 공용). 한쪽만 고쳐 늦게 끝난 옛 읽기가 새 판을 덮는 일이 없게 한 곳에 둠."""
from collections.abc import Awaitable, Callable


async def reload_in_order[S](state, read: Callable[[S | None], Awaitable[S]], apply: Callable[[S], object]) -> S:
    """`state.settings_snapshot` 을 넘겨 읽고 적용. 읽기 전에 앱마다 하나씩 늘어나는 차례 번호를 받고, 읽은 뒤 마지막으로 적용한
    번호보다 클 때만 적용해 늦게 끝난 옛 읽기가 새 스냅샷을 덮지 못함(버려도 더 나중에 시작한 읽기가 이미 적용함).
    잠그지 않아 연결 하나가 멈춰도 다른 자리는 기다리지 않음. 번호 받기 · 판정 · 적용은 await 없이(이벤트 루프 하나). 돌려주는 것은 이 읽기."""
    seq = state.settings_read_seq = getattr(state, "settings_read_seq", 0) + 1
    snap = await read(getattr(state, "settings_snapshot", None))
    if seq > getattr(state, "settings_applied_seq", 0):
        state.settings_applied_seq = seq
        apply(snap)
    return snap

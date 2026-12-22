"""활성 팩 파싱(`system_setting('active_packs')`). 서버와 파이프라인 앱이 같은 규칙으로 읽음(settings.md §4)."""
import json
import logging
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)


def active_pack(active_packs: str) -> str:
    """쉼표 구분 `base,<업무 팩>` 문자열에서 업무 팩 하나를 꺼냅니다(단위 시험·보조 파싱용)."""
    packs = {p.strip() for p in active_packs.split(",") if p.strip()}
    business = packs - {"base", "benchmark"}
    if "base" not in packs or "benchmark" in packs or len(business) != 1:
        raise ValueError(f"ACTIVE_PACKS 는 base 와 업무 팩 하나여야 합니다(benchmark 제외): {active_packs!r}")
    return business.pop()


def parse_active_packs_setting(raw: Any) -> str:
    """`system_setting('active_packs').setting_value` JSONB → 현재 활성 업무 팩 하나.

    기대 형태: `{"active_pack": "<pack>", "active_packs": ["base", "<pack>"]}`.
    `base`·`benchmark` 금지, 업무 팩 하나만 허용. 형식이 어긋나면 `ValueError`.
    """
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, Mapping):
        raise ValueError("system_setting('active_packs') 값이 JSON 객체가 아닙니다")
    pack = value.get("active_pack")
    packs = value.get("active_packs")
    if not isinstance(pack, str) or not pack.strip() or pack != pack.strip():
        raise ValueError(f"system_setting('active_packs').active_pack 이 올바르지 않습니다: {pack!r}")
    if pack in ("base", "benchmark"):
        raise ValueError(f"system_setting('active_packs').active_pack 은 base·benchmark 일 수 없습니다: {pack!r}")
    if not isinstance(packs, list) or not all(isinstance(p, str) and p.strip() == p and p for p in packs):
        raise ValueError(f"system_setting('active_packs').active_packs 목록이 올바르지 않습니다: {packs!r}")
    pack_set = set(packs)
    business = pack_set - {"base", "benchmark"}
    if "base" not in pack_set or "benchmark" in pack_set or business != {pack}:
        raise ValueError(f"system_setting('active_packs') 의 active_pack 과 active_packs 가 일치하지 않습니다: {value!r}")
    return pack


def read_active_pack(rows: Mapping[str, tuple[str, int]], current=None) -> tuple[str, int]:
    """스냅샷의 활성 팩과 그 판(APP · PIPE 공용). `rows` 는 키 → (JSON 글, 판).
    기동(`current` 없음)에는 키가 없거나 틀리면 멈추고(조용한 폴백 금지), 실행 중 갱신에는 팩과 그 판만 이전 값을 두고
    기술 진단 한 줄(나머지 키 · 부서는 새로 반영). 값은 남기지 않음."""
    row = rows.get("active_packs")
    try:
        if row is None:
            raise RuntimeError("system_setting('active_packs') 키가 없습니다")
        return parse_active_packs_setting(row[0]), row[1]
    except Exception:
        if current is None:
            raise
    version = None if row is None else row[1]
    log.warning("활성 팩 설정 갱신 실패, 팩과 그 판만 이전 값 유지: active_packs(판 %s)", version,
                extra={"event": "settings.refresh_failed", "key": "active_packs", "version": version})
    return current.active_pack, current.active_packs_version


def active_packs_setting_value(pack: str) -> dict[str, Any]:
    """`system_setting('active_packs').setting_value` 저장용 정규 JSON 객체."""
    if not isinstance(pack, str) or not pack.strip() or pack != pack.strip() or pack in ("base", "benchmark"):
        raise ValueError(f"올바른 업무 팩 이름이 아닙니다: {pack!r}")
    return {"active_pack": pack, "active_packs": ["base", pack]}

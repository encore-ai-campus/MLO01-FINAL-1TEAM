"""활성 팩(`ACTIVE_PACKS`). 서버와 파이프라인 앱이 같은 규칙으로 읽음(settings.md §4)."""


def active_pack(active_packs: str) -> str:
    """`ACTIVE_PACKS`(예: base,it_service)의 업무 팩 하나. base 와 업무 팩 하나가 아니거나 benchmark 가 있으면 시작하지 않음.
    ponytail: pack_config.json 과 맞추기(settings.md §4)는 팩 전환을 만들 때."""
    packs = {p.strip() for p in active_packs.split(",") if p.strip()}
    business = packs - {"base", "benchmark"}
    if "base" not in packs or "benchmark" in packs or len(business) != 1:
        raise ValueError(f"ACTIVE_PACKS 는 base 와 업무 팩 하나여야 합니다(benchmark 제외): {active_packs!r}")
    return business.pop()

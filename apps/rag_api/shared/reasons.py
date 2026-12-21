"""관리 사유 공용 정규화 · 개인정보 2단계 검사(문서 관리 · 업무 팩 강제 전환 공용)."""
import unicodedata

from rag_shared.cleanse import reason_pii
from rag_shared.errors import ApiError


def normalize_reason(value):
    """문자열이면 앞뒤 공백을 떼고 유니코드 NFC 로 정규화합니다."""
    if value is None or not isinstance(value, str):
        return value
    return unicodedata.normalize("NFC", value.strip())


def check_reason(reason: str | None) -> tuple[str | None, list[str]]:
    """사유 개인정보 두 단계(documents_admin.md §8 · settings.md §3.2, `rag_shared.cleanse.reason_pii`)."""
    if reason is None:
        return None, []
    masked, blocked, warn = reason_pii(reason)
    if blocked:
        raise ApiError(
            400,
            "VALIDATION_FAILED",
            "사유에 주민·외국인등록·여권·운전면허·카드·계좌번호가 있습니다.",
            {"issues": [f"DATA:PII_IN_REASON:{kind}" for kind in blocked]},
        )
    return masked, (["WARN:PII_IN_REASON"] if warn else [])

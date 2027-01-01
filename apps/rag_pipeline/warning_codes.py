"""접수에 남기는 경고 코드 가운데 받는 것."""
from rag_pipeline.convert.errors import NOTICE
from rag_shared.cleanse import LABELS
from rag_shared.source_header import HEADER_TEXT_KEYS


def _normalize_one(warning: str) -> str | None:
    if warning.startswith("WARN:UNKNOWN_KEY:"):
        # The key comes from uploaded text and can itself contain PII.
        return "WARN:UNKNOWN_KEY:redacted"
    match warning.split(":"):
        case ["WARN", "PII_IN_HEADER", key, kind] if key in HEADER_TEXT_KEYS and kind in LABELS:
            return warning
        case ["WARN", "PII_IN_REASON", kind] if kind in LABELS:
            return warning
        case _ if NOTICE.fullmatch(warning):  # 판에 남는 경고(변환 · 이관)
            return warning
    return None


def normalize_warning_codes(warnings: list[str]) -> list[str]:
    """Keep machine-generated warning codes without retaining uploaded field names.
    개인정보 종류는 고정 목록(cleanse.LABELS 7종, 계약 값)으로만 거름 — 거부 · 가림 설정을 보지 않음(워커에 스냅샷이 없음)."""
    return [code for warning in warnings if (code := _normalize_one(warning)) is not None]

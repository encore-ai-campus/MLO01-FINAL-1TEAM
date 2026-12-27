"""접수에 남기는 경고 코드 가운데 받는 것."""
from rag_pipeline.convert.errors import NOTICE
from rag_shared.cleanse import LABELS
from rag_shared.source_header import HEADER_TEXT_KEYS


def normalize_warning_codes(warnings: list[str]) -> list[str]:
    """Keep machine-generated warning codes without retaining uploaded field names.
    개인정보 종류는 고정 목록(cleanse.LABELS 7종, 계약 값)으로만 거름 — 거부 · 가림 설정을 보지 않음(워커에 스냅샷이 없음)."""
    result = []
    for warning in warnings:
        if warning.startswith("WARN:UNKNOWN_KEY:"):
            # The key comes from uploaded text and can itself contain PII.
            result.append("WARN:UNKNOWN_KEY:redacted")
        else:
            match warning.split(":"):
                case ["WARN", "PII_IN_HEADER", key, kind] if key in HEADER_TEXT_KEYS and kind in LABELS:
                    result.append(warning)
                case ["WARN", "PII_IN_REASON", kind] if kind in LABELS:  # 업로드 사유 경고(16차 2절 #7)
                    result.append(warning)
                case ["WARN", "DEPT_OWNER_DIFF"]:  # 이관이 다시 분류한 부서가 문서의 부서와 다름
                    result.append(warning)
                case _ if NOTICE.fullmatch(warning):  # 변환 경고(코드 · 개수 · 쪽). 판에서 읽음
                    result.append(warning)
    return result

"""문서를 볼 수 없는 사람에게 내는 업로드 작업: 처리 여부와 장애만(업로드 명세 4.1)."""
from typing import Any

# 문서를 볼 수 없는 사람에게도 그대로 내는 실패 코드: 넷은 앞부분, 넷은 같은 값일 때만. 나머지(머리말 · 열람 값 · 개인정보 등)는 문서의 단서라 가림
OPERATIONAL_PREFIXES = ("OPS:", "TEMP:", "DATA:CONVERT_", "DATA:CLASSIFY_")
OPERATIONAL_CODES = frozenset({"DATA:SOURCE_MISSING", "DATA:CHECKSUM_MISMATCH", "DATA:EMBED_TOKEN_LIMIT", "DATA:TOO_MANY_CHUNKS"})
HIDDEN_ERROR = "DATA:HIDDEN"


def _is_operational(code: str) -> bool:
    return code in OPERATIONAL_CODES or code.startswith(OPERATIONAL_PREFIXES)


def without_document(view: dict[str, Any]) -> dict[str, Any]:
    """`Job.view` 에서 처리 여부와 장애만 남긴 것: 어느 문서인지, 그 내용이 어떤지 알 수 있는 칸을 비움."""
    errors = [code if _is_operational(code) else HIDDEN_ERROR for code in view["errors"]]
    return view | {"doc_id": None, "doc_version": None, "version_id": None, "warnings": [], "reject_reason": None, "errors": list(dict.fromkeys(errors))}

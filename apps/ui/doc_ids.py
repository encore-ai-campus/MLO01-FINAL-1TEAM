"""WEB document identifiers shared by standard and scoped requests."""
import re

from ui.api_client import ApiFailure

DOC_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def valid_doc_id(value) -> bool:
    return isinstance(value, str) and value not in (".", "..") and DOC_ID_RE.fullmatch(value) is not None


def require_doc_id(value):
    if not valid_doc_id(value):
        raise ApiFailure(422, "VALIDATION_FAILED", "문서 식별자를 확인해 주세요.")

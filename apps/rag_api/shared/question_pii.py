"""찾기와 답변에 들어온 이번 질문의 개인정보를 가림. 문서 검색 · 이전 자료 검색 · AI 답변(REST · MCP)이 모두 이 함수를 지남."""
import logging
import unicodedata

from rag_shared.cleanse import hide_pii
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy

log = logging.getLogger(__name__)


def without_pii(question: str, policy: InputPiiPolicy, trace_id: str) -> str:
    """막을 종류도 거부하지 않고 가림. 가릴 것이 없으면 받은 글 그대로. 운영 로그에는 종류만 남김."""
    masked, kinds = hide_pii(unicodedata.normalize("NFC", question), policy.person_titles)
    if not kinds:
        return question
    log.info("질문의 개인정보를 가림: kinds=%s", ",".join(kinds), extra={"event": "question.pii_hidden", "trace_id": trace_id})
    return masked

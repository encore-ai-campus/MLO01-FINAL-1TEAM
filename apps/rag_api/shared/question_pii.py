"""질문의 개인정보를 가림. 찾기와 답변은 회사가 가리기로 했을 때만(설정 `input_pii_policy.questions`)이고, 파일로 나가는 Golden QA 내보내기는 늘 가림."""
import logging
import unicodedata

from rag_shared.cleanse import hide_pii
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy

log = logging.getLogger(__name__)


def hidden(question: str, policy: InputPiiPolicy) -> tuple[str, list[str]]:
    """(가린 글, 가린 종류). 막을 종류도 거부하지 않고 가림. 가릴 것이 없으면 받은 글 그대로."""
    masked, kinds = hide_pii(unicodedata.normalize("NFC", question), policy.person_titles)
    return (masked, kinds) if kinds else (question, [])


def without_pii(question: str, policy: InputPiiPolicy, trace_id: str) -> str:
    """찾고 답하는 데 쓸 글. 문서 검색 · 이전 자료 검색 · AI 답변(REST · MCP)과 캡처에서 읽은 글이 모두 지남. `off`(기본)면 쓰인 그대로. 운영 로그에는 종류만 남김."""
    if policy.questions == "off":
        return question
    masked, kinds = hidden(question, policy)
    if kinds:
        log.info("질문의 개인정보를 가림: kinds=%s", ",".join(kinds), extra={"event": "question.pii_hidden", "trace_id": trace_id})
    return masked

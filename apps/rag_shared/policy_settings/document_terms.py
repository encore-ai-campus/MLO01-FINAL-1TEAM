"""`system_setting('document_terms')` — 문서에서 나온 용어를 언제 다시 켤지. DB 트리거 `fn_sync_doc_acl_to_semantics` 가 읽음(증분 20261225_02)."""
from pydantic import StrictBool

from rag_shared.policy.permission import PolicyModel


class DocumentTermsPolicy(PolicyModel):
    turn_on_after_grade_a: StrictBool  # 열린 문서를 A급에서 내릴 때, 꺼졌던 승인 용어를 켤지. 이미 내린 문서에는 소급하지 않음


DEFAULT_DOCUMENT_TERMS = DocumentTermsPolicy(turn_on_after_grade_a=False)

"""시험이 쓰는 요청자: 회사가 보기 규칙을 저장하지 않았을 때 볼 수 있는 범위와 함께."""
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import Reader, reader


def default_reader(ctx: AuthContext) -> Reader:
    return reader(ctx)

"""인증 컨텍스트(보안 담당 접점). 정의는 `rag_shared.auth_context`(서버·파이프라인 공용)이고, 이 경로는 서버 코드와
인증 모듈이 쓰던 그대로 다시 내보냅니다. 같은 함수 객체라 `dependency_overrides[get_auth_context]` 도 그대로 동작합니다."""
from rag_shared.auth_context import AuthContext, get_auth_context, require_active, unauthenticated

__all__ = ["AuthContext", "get_auth_context", "require_active", "unauthenticated"]

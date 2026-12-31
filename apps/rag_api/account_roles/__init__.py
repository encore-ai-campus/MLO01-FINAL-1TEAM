"""계정의 역할 바꾸기(두 경로). 로그인 모듈과 쓰기를 나누기로 하면 빼기 쉽게 이 폴더 하나에 둔다.

빼는 법: 이 폴더, `adapters/rest/routes.py` 의 등록 두 줄, 시험 `tests/integration/test_api_account_roles.py` 와 OpenAPI 표의 두 경로.
설정 `account_permissions` 와 역할 저장(`settings/policies`)은 이 폴더를 부르지 않는다. 가입 승인 · 부서 옮기기 · 겸직 · 정지는 로그인 모듈의 일이다.
"""
from rag_api.account_roles.routes import router

__all__ = ["router"]

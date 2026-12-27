"""승인된 계정을 찾아 역할 · 이용 종료일을 바꾸고 계정을 바로 끄고 되살리고, 다른 부서를 정한 날까지 또는 겸직으로 열어 줌(여덟 경로). 로그인 모듈과 쓰기를 나누기로 하면 빼기 쉽게 이 폴더 하나에 둔다.

`people` 은 누가 무엇을 할 수 있는지와 찾기, `frame` 은 바꾸기마다 지나는 틀(잠금 · 다시 읽기 · 감사), `changes` 는 역할 · 종료일 · 바로 끄기 · 되살리기, `dept_access` 는 다른 부서를 여는 일. 가입 승인 · 부서 옮기기는 로그인 모듈의 일이다.
빼는 법: 이 폴더, `adapters/rest/routes.py` 의 등록 두 줄, 시험 `tests/integration/test_api_accounts.py` · `test_api_account_ends.py` · `test_api_deactivate.py` · `test_api_dept_access.py` · `test_api_extra_depts.py` 와 OpenAPI 표의 여덟 경로.
설정 `account_permissions` 와 역할 저장(`settings/policies`)은 이 폴더를 부르지 않는다.
"""
from rag_api.accounts.routes import router

__all__ = ["router"]

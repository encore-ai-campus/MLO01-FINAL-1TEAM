"""부서 관리자의 사전 변경 요청(정책 설정화 계획 2.2, 1.0 밖). 나중에 빼기 쉽게 이 폴더 하나에 둔다.

빼는 법: 2.2 커밋을 되돌림(이 폴더, `adapters/rest/routes.py` 의 등록 두 줄, 시험 `tests/integration/test_api_ontology_requests.py`
와 OpenAPI 표의 세 경로). 설정 키 `ontology_policy.change_requests` 는 W0 것이라 그대로 두거나 `enabled: false`. 키까지 지울
때만 DB `system_setting` 에서 그 키가 든 판을 먼저 정리한 뒤 코드(`tests/unit/test_policy_settings.py` 도). 다른 코드는 이 모듈을
부르지 않으며 이미 들어온 대기 요청은 사전 후보 검수(`settings/ontology_candidates`)가 그대로 승인 · 반려한다.
"""
from rag_api.ontology_requests.routes import router

__all__ = ["router"]

"""지키는 규칙(①, `policy_config.md` §2 ① · 정책 설정화 계획 0절 · 4.2): 규칙의 값과 판정(APP · PIPE 공용).

설정(`system_setting`)으로 넓히지 못하는 값이라 코드에 고정한다. A급 보호는 `protection`,
누가 어느 문서를 볼 수 있는지와 그 SQL 은 `document_view` 만 낸다.
문서와 판의 열람 값을 견주는 것은 `access_scope`. 여기서는 바깥에서 가져갈 이름을 다시 내보내기만 한다.
"""
from rag_shared.policy.access_scope import ACCESS_KEYS, approval_scope_fits, keeps_access, narrower_access, restored_access, version_scope
from rag_shared.policy.protection import ADMIN, GRADE_A, denial_reason

__all__ = ["ACCESS_KEYS", "ADMIN", "GRADE_A", "approval_scope_fits", "denial_reason", "keeps_access", "narrower_access", "restored_access", "version_scope"]

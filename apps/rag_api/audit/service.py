"""서버 쪽 이름. 이벤트 로그 쓰기는 두 앱이 같이 쓰도록 `rag_shared.audit` 에 있습니다(같은 객체)."""
from rag_shared.audit import client_ip, record, try_record  # noqa: F401

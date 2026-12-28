"""시험 계정: 정의는 이 파일 한 곳에만 둠. conftest 가 이 표로 계정을 넣고, 시험은 로그인 ID 를 `LOGIN[이름]` 으로 가져감
(계정 꼴이 바뀌면 여기만 고침). 저장소 init.sql 은 시연 계정 시드를 뺐으므로(로그인 정보 노출 방지) 시험이 직접 넣음. 비밀번호 없음.
로그인 ID 는 팀 DB 검사(소문자 · 앞뒤 공백 없음 · '@' 없음, infra/rehearsal/fixtures/local-auth-v22.sql:28)와
APP 로그인 입력 검사(apps/rag_api/auth/routes.py:40-42)를 함께 통과하는 꼴. 메인기획 배포본 시드(다른 ID)와 따로 들어감.
conftest 가 아닌 것은 integration_common 과 같은 까닭(두 conftest 의 모듈 이름이 같음).
"""
from typing import NamedTuple


class Account(NamedTuple):
    login_id: str
    name: str
    requested_dept_code: str
    dept_code: str | None
    extra_depts: list[str]
    role: str
    status: str


ACCOUNTS = {
    "admin": Account("admin", "김관리", "COMMON", "COMMON", [], "admin", "active"),
    "hr": Account("hr", "이인사", "HR", "HR", [], "dept_manager", "active"),
    "fin": Account("fin", "박재무", "FIN", "FIN", [], "dept_manager", "active"),
    "lgl": Account("lgl", "최법무", "LGL", "LGL", [], "employee", "active"),
    "ops_newhire": Account("ops.newhire", "정신입", "OPS", "OPS", [], "new_hire", "active"),
    "cx": Account("cx", "강고객", "CX", "CX", [], "employee", "active"),
    "pln": Account("pln", "조기획", "PLN", "PLN", ["SLS"], "employee", "active"),
    "eng": Account("eng", "윤개발", "ENG", "ENG", [], "employee", "active"),
    "inf": Account("inf", "신보안", "INF", "INF", [], "dept_manager", "active"),
    "sls_newhire": Account("sls.newhire", "한영업", "SLS", "SLS", [], "new_hire", "active"),
    "pending": Account("pending", "서대기", "HR", None, [], "new_hire", "pending"),
    "inactive": Account("inactive", "오퇴사", "FIN", "FIN", [], "employee", "inactive"),
    "revision": Account("revision", "박보완", "ENG", None, [], "new_hire", "revision_requested"),
    "rejected": Account("rejected", "최거절", "SLS", None, [], "employee", "rejected"),
}
LOGIN = {key: account.login_id for key, account in ACCOUNTS.items()}

# 격리 DB 시험이 직접 넣는 계정 로그인 ID 도 이 파일 한 곳에만 둠.
ISOLATED_LOGIN = {
    "d1_fin": "d1-fin",
    "d1_hr": "d1-hr",
    "review_deleted": "review-deleted-fixture",
    "mcp_qa_fin": "mcp-qa-fin",
    "doc_admin": "doc-admin-fixture",
    "audit_formula": "audit-formula-fixture",
}


def feedback_fixture_login(index: int) -> str:
    """격리 신고 시험의 역할별 임시 계정 로그인 ID."""
    return f"feedback-fixture-{index}"

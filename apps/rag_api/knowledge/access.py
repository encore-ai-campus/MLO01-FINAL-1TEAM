"""관계와 충돌 쌍을 고치는 화면이 같이 쓰는 것: 부른 사람, 문서 잠그기, 아직 없는 DB 권한."""
import logging
from collections.abc import Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import asyncpg

from rag_api.auth.context import AuthContext
from rag_api.shared.access_audit import audit_later, denial_detail
from rag_api.knowledge_engine.conflict_priority import Policy
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, view_sql
from rag_shared.policy.protection import denial_reason
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.sql import Sql, render

log = logging.getLogger(__name__)
Depts = Literal["all"] | tuple[str, ...]
CONFLICTS_WITH = "conflictsWith"
# 관계 · 할 일의 행보다 먼저, 늘 같은 차례로. 열람 값이나 판을 바꾸는 요청과 겹치면 한쪽이 기다림
DOCUMENT_LOCK_SQL = 'SELECT FROM document WHERE doc_id = ANY($1::text[]) ORDER BY doc_id COLLATE "C" FOR SHARE'


VIA = "knowledge"  # `acl_denied` 의 길: 관계 · 충돌 쌍 · 할 일의 화면
# 부른 것에 든 문서 가운데 이 화면이 닫은 것. 없는 번호면 줄이 없음
UNSEEN_DOCS_SQL = "SELECT d.doc_id, d.security_level FROM document d WHERE d.doc_id IN ({docs}) AND NOT ({open})"


@dataclass(frozen=True)
class Keeper:
    """부른 사람과 이 요청에 고정한 설정. `depts` 는 이 일을 맡은 부서(`feature_permissions` 의 범위)."""
    pool: Any
    who: Reader
    trace_id: str
    ip: str | None
    pii_policy: InputPiiPolicy
    policy: Policy  # 충돌 쌍의 기본 우선순위와 글
    depts: Depts = "all"

    @property
    def ctx(self) -> AuthContext:
        return self.who.ctx

    def keeps(self, dept_owner: str) -> bool:
        return self.depts == "all" or dept_owner in self.depts

    def checked(self, text: str | None, field: str | None = None) -> tuple[str | None, list[str]]:
        """사람이 적은 글의 개인정보 두 단계. `field` 는 사유가 아닌 칸의 이름(`error.field`)."""
        try:
            return check_reason(text, self.pii_policy)
        except ApiError as e:
            e.extra |= {"field": field} if field else {}
            raise

    async def record(self, conn, action: str, detail: dict) -> UUID:
        return await audit.record(conn, action, self.ctx.user_id, None, {**detail, "trace_id": self.trace_id}, self.ip)

    async def refuse_unseen(self, conn, docs: Sql, error: ApiError, seen: Sql | None = None) -> ApiError:
        """던질 오류. `docs`(문서 번호를 내는 SELECT) 가운데 있는데 닫힌 문서마다 `acl_denied` 한 줄(문서 관리와 같은 규칙, 서비스 기획서 v2.0 46줄).
        `seen` 은 화면이 여는 문서 `d` 의 조건: 안 적으면 지식의 것(볼 수 있고 A급이 아님).
        없는 것을 불러도 똑같이 한 번 읽고 감사는 응답 밖에서 써서, 답도 걸린 시간도 가르지 않음."""
        sql, args = render(UNSEEN_DOCS_SQL, docs=docs, open=seen or view_sql(self.who.view) + Sql(" AND ") + derivable_sql())
        for row in await conn.fetch(sql, *args):
            self.audit_denial(row["doc_id"], denial_reason(row["security_level"]))
        return error

    def audit_denial(self, doc_id: str, reason: str) -> None:
        audit_later(self.pool, self.trace_id, self.ctx.user_id, denial_detail(self.ctx, doc_id, VIA, reason, self.trace_id), self.ip)

    @asynccontextmanager
    async def writing(self):
        """쓰기 트랜잭션 하나. 증분 20261231_05 의 권한이 아직 없는 DB 면 되돌리고 503."""
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                yield conn
        except asyncpg.InsufficientPrivilegeError:
            log.error("관계 · 충돌 쌍을 고치는 권한이 서버 DB 에 없음(증분 20261231_05)", extra={"event": "db.privilege_missing", "trace_id": self.trace_id, "code": "42501"})
            raise ApiError(503, "SERVICE_UNAVAILABLE", "이 일을 할 권한이 아직 서버 DB 에 없습니다.") from None


async def lock_documents(conn, doc_ids: Iterable[str]) -> None:
    await conn.execute(DOCUMENT_LOCK_SQL, sorted(set(doc_ids)))

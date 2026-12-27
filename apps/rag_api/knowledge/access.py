"""관계와 충돌 쌍을 고치는 화면이 같이 쓰는 것: 부른 사람, 문서 잠그기, 아직 없는 DB 권한."""
import logging
from collections.abc import Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import asyncpg

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.conflict_priority import Policy
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader

log = logging.getLogger(__name__)
Depts = Literal["all"] | tuple[str, ...]
CONFLICTS_WITH = "conflictsWith"
# 관계 · 할 일의 행보다 먼저, 늘 같은 차례로. 열람 값이나 판을 바꾸는 요청과 겹치면 한쪽이 기다림
DOCUMENT_LOCK_SQL = 'SELECT FROM document WHERE doc_id = ANY($1::text[]) ORDER BY doc_id COLLATE "C" FOR SHARE'


@dataclass(frozen=True)
class Keeper:
    """부른 사람과 이 요청에 고정한 설정. `depts` 는 이 일을 맡은 부서(`feature_permissions` 의 범위)."""
    pool: Any
    who: Reader
    trace_id: str
    ip: str | None
    pii_block: Collection[str]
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
            return check_reason(text, self.pii_block)
        except ApiError as e:
            e.extra |= {"field": field} if field else {}
            raise

    async def record(self, conn, action: str, detail: dict) -> UUID:
        return await audit.record(conn, action, self.ctx.user_id, None, {**detail, "trace_id": self.trace_id}, self.ip)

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

"""문서에서 규칙으로 찾은 관계(`knowledge_assertion` 의 `rule`)를 넣는 문장 하나: 머리말의 앞뒤 단계 · 양식과 본문의 법령."""
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass

# 사람이 거둔 관계(`revoked` 이고 거둔 사람이 있음)는 새 판에서도 거둔 채로, 거둔 사람과 때를 함께 옮겨 넣음. 팩 설치가 끈 것은 사람이 없어 해당하지 않음
INSERT_SQL = """
INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, object_reference_code,
                                 source_doc_id, evidence_version_id, security_level, allowed_depts, source_type, status, is_active, approved_by, approved_at)
SELECT u.relation_type, u.subject_key, u.subject_key, u.object_key, u.object_key, u.object_reference_code, $5, $6, $7, $8, 'rule',
       CASE WHEN revoked.approved_by IS NULL THEN 'approved' ELSE 'revoked' END, revoked.approved_by IS NULL, revoked.approved_by, revoked.approved_at
FROM unnest($1::varchar[], $2::varchar[], $3::varchar[], $4::varchar[]) AS u(relation_type, subject_key, object_key, object_reference_code)
LEFT JOIN LATERAL (
    SELECT last.approved_by, last.approved_at
    FROM (SELECT status, approved_by, approved_at FROM knowledge_assertion k
          WHERE k.source_doc_id = $5 AND k.source_type = 'rule' AND k.relation_type = u.relation_type
            AND k.subject_key = u.subject_key AND k.object_key = u.object_key AND k.object_reference_code IS NOT DISTINCT FROM u.object_reference_code
          ORDER BY k.created_at DESC, k.assertion_id DESC LIMIT 1) last
    WHERE last.status = 'revoked') revoked ON true
RETURNING assertion_id, relation_type, subject_key, object_key, is_active
"""
RuleRow = tuple[str, str, str, str | None]  # (종류, 앞, 뒤, 가리키는 조문의 번호 `LAW-API-001872#제61조`)


@dataclass(frozen=True)
class SourceVersion:
    """관계가 나온 문서의 판. 관계는 문서의 열람 값을 물려받음."""
    doc_id: str
    version_id: uuid.UUID
    security_level: str
    allowed_depts: Collection[str]


async def insert_rule_rows(conn, source: SourceVersion, rows: Sequence[RuleRow]) -> list:
    """이름 칸에도 번호를 넣음: 가리키는 문서가 A급이면 그 제목이 지식 표에 남음(12차 5절 1)."""
    columns = [list(column) for column in zip(*rows)]
    return await conn.fetch(INSERT_SQL, *columns, source.doc_id, source.version_id, source.security_level, list(source.allowed_depts))

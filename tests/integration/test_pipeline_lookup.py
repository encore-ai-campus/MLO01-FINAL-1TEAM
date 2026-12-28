"""통합 적재 API 의 기존 문서 조회(`pg_lookup`)가 실제 스키마에서 소관 부서·허용 부서·보안 등급을 읽음."""
from rag_pipeline.ingestion import DocInfo, pg_lookup


def test_lookup_reads_owner_and_allowed_depts(with_pool):
    async def go(pool):
        doc_id = await pool.fetchval("SELECT doc_id FROM document ORDER BY doc_id LIMIT 1")
        row = await pool.fetchrow(
            """
            SELECT d.dept_owner, d.allowed_depts, d.security_level, d.doc_type,
                   EXISTS (
                       SELECT 1 FROM document_version v
                       WHERE v.doc_id = d.doc_id AND v.version_status = 'pending_review'
                   ) AS has_pending_review
            FROM document d WHERE d.doc_id = $1
            """,
            doc_id,
        )
        lookup = pg_lookup(pool)
        return (
            await lookup(doc_id),
            DocInfo(
                row["dept_owner"],
                tuple(row["allowed_depts"]),
                row["security_level"],
                row["doc_type"],
                bool(row["has_pending_review"]),
            ),
            await lookup("NO-SUCH-DOC"),
        )
    found, expect, missing = with_pool(go)
    assert found == expect and missing is None

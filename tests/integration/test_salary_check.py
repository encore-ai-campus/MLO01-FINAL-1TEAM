"""`python -m rag_pipeline.salary_check`: 급여가 남은 판의 문서 번호와 판만 알림. 실제 rag_pipeline 계정으로, 읽기만."""
import asyncio
import uuid

from rag_pipeline import salary_check

PAY = "---\ndoc_id: {0}\n---\n| 성명 | 연봉 |\n|---|---|\n| 홍길동 | {1} |\n"


def test_only_numbers_of_versions_that_still_show_pay_are_told(with_pool, test_dsn, monkeypatch, capsys):
    bodies = {("T-SAL-1", "v1.0"): "52,000,000", ("T-SAL-1", "v1.1"): "[급여]", ("T-SAL-2", "v1.0"): "41,000,000", ("T-SAL-3", "v1.0"): "협의 |\n\n## 제2조\n\n이수민 씨 매월 삼백오십만 원"}

    async def fill(pool):
        for doc_id in ("T-SAL-1", "T-SAL-2", "T-SAL-3"):
            await pool.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts)"
                               " VALUES ($1, '명단', 'official_policy', 'HR', 'B', ARRAY['HR'])", doc_id)
        for (doc_id, version), pay in bodies.items():
            vid = await pool.fetchval("INSERT INTO document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                      " VALUES ($1, $2, $3, $4, $5, 'archived') RETURNING version_id",
                                      uuid.uuid4(), doc_id, version, PAY.format(doc_id, pay), "0" * 64)
            await pool.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc_id, vid)

    async def clean(pool):
        await pool.execute("DELETE FROM document WHERE doc_id LIKE 'T-SAL-%'")

    monkeypatch.setattr(salary_check, "PAGE", 1)
    monkeypatch.setattr(salary_check.Config, "from_env", classmethod(lambda cls: cls(f"{test_dsn}{'&' if '?' in test_dsn else '?'}options=-crole%3Drag_pipeline", "raw")))
    with_pool(fill)
    try:
        assert asyncio.run(salary_check.main()) == 0
    finally:
        with_pool(clean)
    out = capsys.readouterr().out
    told = [line for line in out.splitlines() if line.startswith("T-SAL")]
    assert told == ["T-SAL-1 v1.0 지난 판이나 대기 판 급여가 남음", "T-SAL-2 v1.0 현행 급여가 남음", "T-SAL-3 v1.0 현행 확인 필요"]
    assert "홍길동" not in out and "000" not in out and "오십" not in out

"""문서에 적재된 업무 팩 조회."""


async def list_available(pool) -> list[str]:
    rows = await pool.fetch("""
        SELECT DISTINCT knowledge_pack
        FROM document
        WHERE knowledge_pack NOT IN ('base', 'benchmark')
        ORDER BY knowledge_pack
    """)
    return [row["knowledge_pack"] for row in rows]

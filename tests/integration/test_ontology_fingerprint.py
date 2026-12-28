"""온톨로지 지문(경계 계약 2.6, 6절 test_retag): 행 수·판이 같아도 서버가 읽는 열 하나만 고치면 지문이 바뀌어 사전을 다시 올림.
문서 열람 값이 바뀌면 트리거가 `ontology_concept.allowed_depts` 만 고치므로, 지문이 그대로면 서버가 옛 열람 범위로 B급 개념을 계속 보임."""
from rag_api.settings import ontology
from rag_shared.tokenize import current_dict_version

CID = "CON-FP-001"
RENAMED = "CON-FP-002"


def mine(concept_id=CID):
    return next((c for c in ontology.current().concepts if c.concept_id == concept_id), None)


# (고치는 열, 고치는 SQL, 고친 뒤 사전이 보여야 하는 모양) — 한 번에 한 열만 고쳐도 지문이 바뀌어야 함
EDITS = [
    ("allowed_depts", "allowed_depts = ARRAY['FIN']", lambda c: c.allowed_depts == ("FIN",)),
    ("synonyms", "synonyms = ARRAY['지문동의어', '새동의어']", lambda c: c.synonyms == ("지문동의어", "새동의어")),
    ("canonical_term", "canonical_term = '지문시험개념바뀜'", lambda c: c.canonical_term == "지문시험개념바뀜"),
    ("description", "description = '바뀐 설명'", lambda c: c.description == "바뀐 설명"),
    ("related_doc_ids", "related_doc_ids = ARRAY['XX-FIN-901']", lambda c: c.related_doc_ids == ("XX-FIN-901",)),
    ("dept_owner", "dept_owner = 'FIN'", lambda c: c.dept_owner == "FIN"),
    ("knowledge_pack", "knowledge_pack = 'it_service'", lambda c: c.knowledge_pack == "it_service"),
    ("dict_version", "dict_version = 'v9.9'", lambda c: "v9.9" in current_dict_version()),
    ("is_active off", "is_active = FALSE", lambda c: c is None),
    ("is_active on", "is_active = TRUE", lambda c: c is not None),
    ("status candidate", "status = 'candidate'", lambda c: c is None),
    ("status approved", "status = 'approved'", lambda c: c is not None),
    ("concept_id", f"concept_id = '{RENAMED}'", lambda c: c is None and mine(RENAMED) is not None),  # 마지막: 이름이 바뀜
]
# security_level 은 서버가 읽지 않고, 홀로 못 바꿈(B 는 부서 목록·C 는 ALL_EMP·D 는 PUBLIC 만 허용하는 CHECK 라 allowed_depts 와 함께 바뀜).
# 그래서 이 표에서 뺌. 지문에는 계약대로 들어 있음


def test_each_read_column_change_alone_reloads_the_dictionary(with_pool):
    async def go(pool):
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack,"
                " dept_owner, security_level, allowed_depts, status, is_active) VALUES ($1, '지문시험개념', ARRAY['지문동의어'],"
                " '{}', '설명', 'base', 'HR', 'B', ARRAY['HR'], 'approved', TRUE)", CID)
            try:
                ontology._current = None
                assert await ontology.reload_if_changed(conn) is True and mine().allowed_depts == ("HR",)
                assert await ontology.reload_if_changed(conn) is False  # 값이 같으면 그대로
                seen = []
                for column, set_sql, shown in EDITS:
                    await conn.execute(f"UPDATE ontology_concept SET {set_sql} WHERE concept_id = $1", CID)
                    before = current_dict_version()
                    seen.append((column, await ontology.reload_if_changed(conn), shown(mine())))
                    assert current_dict_version() != before  # 답변 기록에 적는 판
                    assert await ontology.reload_if_changed(conn) is False  # 다시 읽어도 같음
                return seen
            finally:
                await conn.execute("DELETE FROM ontology_concept WHERE concept_id IN ($1, $2)", CID, RENAMED)
                ontology._current = None
                await ontology.reload_if_changed(conn)  # 뒤 시험이 시험 개념 없는 사전을 쓰도록
    assert with_pool(go) == [(column, True, True) for column, _, _ in EDITS]


def test_the_type_of_the_source_document_reloads_the_dictionary(with_pool):
    """보기 규칙이 문서 종류를 가릴 수 있어, 출처 문서의 종류가 바뀌면 용어를 볼 수 있는 사람도 바뀜."""
    async def go(pool):
        async with pool.acquire() as conn:
            await conn.execute("INSERT INTO document (doc_id, title, doc_type, knowledge_pack, dept_owner, security_level, allowed_depts)"
                               " VALUES ('FP-SRC', '출처', 'ojt_guide', 'base', 'HR', 'C', ARRAY['ALL_EMP'])")
            await conn.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack, source_doc_id)"
                               " VALUES ($1, '출처있는개념', '{}', '{}', '설명', 'base', 'FP-SRC')", CID)
            try:
                await ontology.reload_if_changed(conn)
                before = mine().source_doc_type
                await conn.execute("UPDATE document SET doc_type = 'official_policy' WHERE doc_id = 'FP-SRC'")
                return before, await ontology.reload_if_changed(conn), mine().source_doc_type
            finally:
                await conn.execute("DELETE FROM ontology_concept WHERE concept_id = $1", CID)
                await conn.execute("DELETE FROM document WHERE doc_id = 'FP-SRC'")
                await ontology.reload_if_changed(conn)
    assert with_pool(go) == ("ojt_guide", True, "official_policy")


def test_candidate_rows_are_in_the_fingerprint(with_pool):
    """후보·회수 행도 지문에 들어감(승인으로 바뀌면 지문이 달라져야 하므로)."""
    async def go(pool):
        async with pool.acquire() as conn:
            before = await conn.fetchval(ontology.FINGERPRINT_SQL)
            await conn.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack,"
                " status) VALUES ($1, '후보개념', '{}', '{}', '설명', 'base', 'candidate')", CID)
            try:
                return before, await conn.fetchval(ontology.FINGERPRINT_SQL)
            finally:
                await conn.execute("DELETE FROM ontology_concept WHERE concept_id = $1", CID)
    before, after = with_pool(go)
    assert before and after and before != after

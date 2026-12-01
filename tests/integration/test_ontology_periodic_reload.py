"""앱 안에서 사전이 주기로 다시 읽히는지(경계 계약 2.6): 실행 중에 개념의 `allowed_depts` 만 고쳐도 새 열람 범위가 사전에 보임.
트리거가 문서 열람 값 변경에 맞춰 이 열만 고치므로, 시작 때 한 번만 읽으면 재시작 전까지 옛 열람 범위가 남음."""
import asyncio
import time

from rag_api.settings import ontology

CID = "CON-RF-001"


async def until(pred, timeout_s=20.0):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


def mine():
    return next((c for c in ontology.current().concepts if c.concept_id == CID), None)


def test_a_running_app_picks_up_a_changed_allowed_depts_within_the_period(api, monkeypatch):
    monkeypatch.setenv("ONTOLOGY_REFRESH_S", "0.2")  # 기본 5초를 짧게

    async def go(client, conn):
        try:
            await conn.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, related_doc_ids, description, knowledge_pack,"
                " dept_owner, security_level, allowed_depts) VALUES ($1, '주기시험개념', '{}', '{}', '설명', 'base', 'HR', 'B', ARRAY['HR'])", CID)
            appeared = await until(lambda: mine() is not None)
            seen_hr = mine().allowed_depts if appeared else None
            await conn.execute("UPDATE ontology_concept SET allowed_depts = ARRAY['FIN'] WHERE concept_id = $1", CID)  # 열 하나만
            changed = await until(lambda: mine().allowed_depts == ("FIN",))
            return seen_hr, changed
        finally:
            await conn.execute("DELETE FROM ontology_concept WHERE concept_id = $1", CID)
            ontology._current = None
            await ontology.reload_if_changed(conn)  # 뒤 시험이 시험 개념 없는 사전을 쓰도록
    assert api(go) == (("HR",), True)

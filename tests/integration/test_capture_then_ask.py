"""캡처에서 뽑은 코드로 이어서 묻기: 해결 규정과 담당 부서가 답에 나오는지(가짜 LLM)."""
from integration_accounts import LOGIN
from integration_common import fake_vec
from reading_server import png, reading_server
from requester import headers
from test_answer_record import app_account  # noqa: F401
from test_api_search import _requester  # noqa: F401  (autouse 고정물)

from rag_shared.source_check import security_level
from rag_shared.tokenize import tsv_source

URL, QA, SEARCH = "/api/v1/capture/text", "/api/v1/qa/answers", "/api/v1/search/documents"


def test_the_code_from_a_capture_leads_an_answer_to_the_rule(app_account, monkeypatch):
    """05 시나리오 118줄: 코드로 물으면 해결 규정과 담당 부서."""
    title, text = "전자결재 오류 처리 기준", "오류 코드 ERR-9417 은 전결 한도를 넘은 신청입니다. 재무팀에 예외 승인 양식을 냅니다."

    async def run(client, conn):
        async with conn.transaction():
            doc = {"doc_id": "IT-FIN-941", "allowed_depts": ["ALL_EMP"], "dept_owner": "FIN"}
            await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                               " VALUES ($1, $2, 'official_policy', 1, 'it_service', 'FIN', $3, $4)", doc["doc_id"], title, doc["allowed_depts"], security_level(doc))
            version = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                          " VALUES ($1, 'v1', '-', $2, 'active') RETURNING version_id", doc["doc_id"], "1" * 64)
            await conn.execute("INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                               " VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $5), $6::halfvec)", "IT-FIN-941::v1::c001", doc["doc_id"], version, text,
                               tsv_source(title, "제1조", text), str(fake_vec(f"{title} 제1조 {text}")))
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", version, doc["doc_id"])
        try:
            reader.says("결재를 진행할 수 없습니다", "오류 코드 ERR-9417")
            read = (await client.post(URL, content=png(), headers=headers(LOGIN["fin"]) | {"content-type": "image/png"})).json()
            [code] = read["error_codes"]
            question = f"이 오류는 어떻게 해결하나요? {read['lines'][code['line']]}"
            answer = (await client.post(QA, json={"question": question}, headers=headers(LOGIN["fin"]))).json()
            assert answer["result"] == "answered", answer
            [rule] = [e for e in answer["evidence"] if e["doc_id"] == "IT-FIN-941"]
            assert rule["dept_owner"] == "FIN"
            found = (await client.post(SEARCH, json={"query": code["code"]}, headers=headers(LOGIN["fin"]))).json()
            assert found["documents"][0]["doc_id"] == "IT-FIN-941"
        finally:
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'IT-FIN-941'")
            for table in ("chunk", "document_version", "document"):  # 다른 시험도 쓰는 DB
                await conn.execute(f"DELETE FROM {table} WHERE doc_id = 'IT-FIN-941'")
    with reading_server() as reader:
        monkeypatch.setenv("TEXT_READING_ORIGIN", reader.url)
        app_account(run)

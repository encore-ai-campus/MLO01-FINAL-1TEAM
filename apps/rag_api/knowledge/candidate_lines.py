"""충돌 후보 할 일에 적힌 자리(조각 · 줄의 차례 · 해시)를 지금 문서의 글로 바꿈. 할 일에는 글이 없어, 볼 수 있는 문서에서 그때그때 읽고 그대로인 줄만 보임."""
from collections.abc import Iterable, Mapping
from uuid import UUID

from rag_api.contracts.conflict_candidates import CandidateDocument, CandidateLine, CandidateMatch, ConflictCandidateDetail
from rag_api.documents.service import Opened
from rag_api.knowledge.tasks import read_tasks, seen_sql
from rag_shared.clause_numbers import lines_of
from rag_shared.current_version import KST
from rag_shared.knowledge_tasks import VERSION_PAIR
from rag_shared.policy.document_view import Viewer, view_sql
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.sql import Sql, render

DeptNames = Mapping[str, str]  # 부서 코드 → 표시 이름
_SHOWN_DOCS_SQL = "SELECT d.doc_id, d.title, d.dept_owner, d.security_level FROM document d WHERE d.doc_id = ANY({doc_ids}::text[]) AND {where}"
# 검수 대기 판의 조각은 `chunk_history` 에 있음
_LINES_SQL = """
SELECT c.chunk_id, c.section_path, c.content, v.version_id, v.doc_version
FROM (SELECT chunk_id, version_id, section_path, content FROM chunk WHERE version_id = ANY({versions}::uuid[])
      UNION ALL SELECT chunk_id, version_id, section_path, content FROM chunk_history WHERE version_id = ANY({versions}::uuid[])) c
JOIN document_version v ON v.version_id = c.version_id JOIN document d ON d.doc_id = v.doc_id
WHERE {where}
"""


def _where(view: Viewer) -> Sql:
    return view_sql(view) + Sql(" AND ") + derivable_sql()


async def documents_of(conn, view: Viewer, tasks: Iterable[dict], dept_names: DeptNames) -> dict[str, tuple[CandidateDocument, str]]:
    """할 일들에 든 문서: 번호 → (보일 것, 등급)."""
    sql, args = render(_SHOWN_DOCS_SQL, doc_ids=sorted({doc for task in tasks for doc in task["payload"]["docs"]}), where=_where(view))
    return {row["doc_id"]: (CandidateDocument(doc_id=row["doc_id"], title=row["title"], dept_owner=row["dept_owner"], dept_name=dept_names.get(row["dept_owner"], row["dept_owner"])), row["security_level"])
            for row in await conn.fetch(sql, *args)}


def summary(task: dict, documents: dict) -> dict:
    return {"task_id": task["task_id"], "documents": [documents[doc][0] for doc in task["payload"]["docs"]],
            "kinds": sorted({kind for item in task["payload"]["found"] for kind in item["kinds"]}), "created_at": task["created_at"].astimezone(KST)}


def _line(chunks: dict, version_id: str, doc_id: str, at: dict) -> CandidateLine | None:
    """적힌 자리의 줄. 그 뒤 글이 바뀌었으면(가린 값 등) None."""
    chunk = chunks.get((version_id, at["chunk_id"]))
    lines = lines_of(chunk["content"]) if chunk else []
    if at["line"] >= len(lines) or lines[at["line"]].sha256 != at["sha256"]:
        return None
    line = lines[at["line"]]
    return CandidateLine(doc_id=doc_id, section_path=chunk["section_path"], text=line.text, table_header=line.head or None)


def _matches(chunks: dict, payload: dict) -> list[CandidateMatch]:
    """두 줄이 모두 그대로인 것만."""
    pairs = [(item["kinds"], [_line(chunks, payload["versions"][doc], doc, item["lines"][doc]) for doc in payload["docs"]]) for item in payload["found"]]
    return [CandidateMatch(kinds=kinds, lines=lines) for kinds, lines in pairs if None not in lines]


async def details(conn, view: Viewer, tasks: list[dict], dept_names: DeptNames) -> tuple[list[ConflictCandidateDetail], dict[str, Opened]]:
    """할 일들의 두 줄과, 글이 나간 판(문서 → 열람 기록)."""
    documents = await documents_of(conn, view, tasks, dept_names)
    sql, args = render(_LINES_SQL, versions=[UUID(v) for task in tasks for v in task["payload"]["versions"].values()], where=_where(view))
    chunks = {(str(row["version_id"]), row["chunk_id"]): row for row in await conn.fetch(sql, *args)}
    versions = {version: row["doc_version"] for (version, _), row in chunks.items()}
    shown, opened = [], {}
    for task in tasks:
        payload = task["payload"]
        matches = _matches(chunks, payload)
        for doc in payload["docs"] if matches else ():
            version, (document, level) = payload["versions"][doc], documents[doc]
            opened[doc] = Opened(doc, document.dept_owner, UUID(version), versions[version], level, "conflict")
        shown.append(ConflictCandidateDetail(**summary(task, documents), matches=matches))
    return shown, opened


async def for_review(conn, view: Viewer, version_id: UUID, dept_names: DeptNames) -> tuple[list[ConflictCandidateDetail], dict[str, Opened]]:
    """검수 화면: 이 대기 판의 답 안 한 후보. 상대 문서를 볼 수 없는 것은 있다는 말도 없음."""
    tasks = await read_tasks(conn, seen_sql(view, waiting=True),
                             Sql("t.target_type = $? AND t.status = 'pending' AND t.target_id LIKE $?", (VERSION_PAIR, f"{version_id} %")), Sql("ORDER BY t.target_id"))
    return await details(conn, view, tasks, dept_names) if tasks else ([], {})

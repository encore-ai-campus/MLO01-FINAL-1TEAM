"""문서 형식 업로드 시험의 자리: 실권한 PG 17 + RustFS 위의 접수 앱 · 문서 관리 앱 · 워커."""
import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from typing import Any

from convert_files import docx, hp, htbl, hwpx, lines, p, pdf, tbl, tc
from openapi_check import check
from test_api_documents_admin import ADMIN_UID, DOCS, EMP_UID, _as, _ctx, _make_app
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_document_workflow_e2e import DESIGNATED_UID, UPLOAD, _make_pipe_app, _prepare_both
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import worker
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.auth_context import get_auth_context
from rag_shared.processing import read_source
from rag_shared.version_header import content_hash, split_header, version_id

FIRST = "출장비는 실비로 정산하고 영수증을 붙인다."
SECOND = "정산은 귀임한 날부터 14일 안에 한다."
RULES = (f"제1조(정산) {FIRST}", f"제2조(기한) {SECOND}")
CONTACTS = (("성명", "앞", "가운데", "끝"), ("홍길동", "010", "1234", "5678"))
FILES = {  # 같은 사규 세 벌. 번호가 표의 칸으로 나뉜 연락망이 하나씩 듦(PDF 는 하이픈 없는 번호)
    "docx": docx(*(p(f"<w:r><w:t>{t}</w:t></w:r>") for t in RULES), tbl(*([tc(p(f"<w:r><w:t>{c}</w:t></w:r>")) for c in row] for row in CONTACTS))),
    "hwpx": hwpx(*(hp(f"<hp:run><hp:t>{t}</hp:t></hp:run>") for t in RULES),
                 htbl(*((r, c, 1, 1, value) for r, row in enumerate(CONTACTS) for c, value in enumerate(row)))),
    "pdf": pdf(lines(*RULES, "연락처 01012345678")),
}
CLEAN_FILES = {  # 개인정보 없는 같은 사규 세 벌(바로 게시 규칙 시험용)
    "docx": docx(*(p(f"<w:r><w:t>{t}</w:t></w:r>") for t in RULES)),
    "hwpx": hwpx(*(hp(f"<hp:run><hp:t>{t}</hp:t></hp:run>") for t in RULES)),
    "pdf": pdf(lines(*RULES)),
}
FORM = {"title": "여비 규정", "doc_type": "official_policy", "source_tier": "1", "dept_owner": "FIN", "allowed_depts": "FIN",
        "effective_from": "2026-12-01"}


@dataclass
class Site:
    owner: Any
    pipe_pool: Any
    s3: Any
    raw: str
    uploads: Any
    admin: Any
    contexts: dict
    apps: tuple
    tokenizer: Any
    shared: dict = field(default_factory=dict)  # 한 프로세스의 워커들이 같이 쥐는 설정

    def worker(self, **kw) -> worker.Worker:
        return worker.Worker(self.pipe_pool, OriginalStore(S3Storage(self.s3, self.raw)), CountingEmbedder(), self.tokenizer, last_policy=self.shared, **kw)

    async def upload(self, name, data, actor="fin", *, mode="new", **form):
        res = await self.uploads.post(UPLOAD, data={"mode": mode, **form}, files={"file": (name, data)}, headers=_as(actor))
        check(self.apps[0], res)
        return res

    async def accepted(self, name, data, actor="fin", **form) -> dict:
        res = await self.upload(name, data, actor, **(FORM | form))
        assert res.status_code == 202, res.text
        return res.json()

    async def status(self, job_id, actor="fin") -> dict:
        res = await self.uploads.get(f"{UPLOAD}/{job_id}", headers=_as(actor))
        check(self.apps[0], res)
        return res.json()

    async def call(self, method, path, actor="admin", **kw):
        res = await self.admin.request(method, DOCS + path, headers=_as(actor), **kw)
        check(self.apps[1], res)
        return res

    async def run(self, times=1, w=None) -> None:
        w = w or self.worker()
        async with self.pipe_pool.acquire() as conn:
            for _ in range(times):
                assert await w.run_once(conn)

    async def result(self, job_id):
        return await self.owner.fetchrow("SELECT * FROM pipeline_job_result WHERE job_id = $1", uuid.UUID(job_id))

    async def version(self, doc_id):
        """가장 최근 판."""
        return await self.owner.fetchrow("SELECT * FROM document_version WHERE doc_id = $1 ORDER BY fn_parse_doc_version_key(doc_version) DESC LIMIT 1", doc_id)

    async def advisory_locks(self, kind: int | None = None) -> int:
        return await self.owner.fetchval("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = coalesce($1, classid::int)"
                                         " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())", kind)


async def check_number(owner, store, doc_id) -> None:
    """판의 번호와 내용 해시는 저장한 원본의 것 그대로(경계 계약 4.10 · 5.2): 판의 머리말에 무엇을 더 남기든 안 바뀜."""
    row = await owner.fetchrow("SELECT v.*, i.object_version_id, i.file_hash FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id WHERE v.doc_id = $1", doc_id)
    source = read_source(store.read(doc_id, row["object_version_id"], row["file_hash"]).decode())
    digest = content_hash(source.meta, source.body)
    assert (row["content_hash"], str(row["version_id"])) == (digest, version_id(doc_id, row["doc_version"], digest))
    assert split_header(row["raw_markdown"])[0]["glossary_terms"] == []  # 화면 입력과 이관에는 용어 칸이 없음


LIMIT_S = 60  # 규칙이 깨지면 워커가 서로 기다리는 시험이 있어, 매달리지 않고 실패하게 함
# 증분이 열마다 준 권한. 표 단위로 걷으면 함께 사라짐
COLUMN_UPDATES = """SELECT string_agg(quote_ident(a.attname), ', ') FROM pg_attribute a, aclexplode(a.attacl) x
WHERE a.attrelid = 'pipeline_job'::regclass AND x.grantee = 'rag_pipeline'::regrole AND x.privilege_type = 'UPDATE'"""


@contextlib.asynccontextmanager
async def site(s3, raw, tokenizer, limit_s=LIMIT_S):
    async with asyncio.timeout(limit_s), isolated_db() as db, role_pool(db, "rag_pipeline", max_size=6) as pipe_pool, role_pool(db, "rag_app") as app_pool:
        await _prepare_both(db.owner)
        # 시험 도우미가 준 표 단위 UPDATE 를 걷고 증분이 준 열 권한만 남겨 서버와 같게
        columns = await db.owner.fetchval(COLUMN_UPDATES)
        await db.owner.execute("REVOKE UPDATE ON pipeline_job FROM rag_pipeline")
        await db.owner.execute(f"GRANT UPDATE ({columns}) ON pipeline_job TO rag_pipeline")
        contexts = {"admin": _ctx(ADMIN_UID, "ADMIN", "FIN"), "fin": _ctx(FIN, "DEPT_MANAGER", "FIN"), "hr": _ctx(HR, "DEPT_MANAGER", "HR"),
                    "emp": _ctx(EMP_UID, "EMPLOYEE", "FIN"), "company_admin": _ctx(DESIGNATED_UID, "COMPANY_ADMIN", "COMMON")}  # 바로 게시하는 사람
        for ctx in contexts.values():  # 워커가 올린 사람을 계정 표에서 다시 읽음
            await db.owner.execute("UPDATE user_account SET role = lower($2), dept_code = $3 WHERE user_id = $1", ctx.user_id, ctx.role, ctx.dept_code)
        pipe_app, api_app = _make_pipe_app(pipe_pool, s3, raw, contexts), _make_app(app_pool)
        api_app.dependency_overrides[get_auth_context] = pipe_app.dependency_overrides[get_auth_context]
        async with http(pipe_app) as uploads, http(api_app) as admin:
            yield Site(db.owner, pipe_pool, s3, raw, uploads, admin, contexts, (pipe_app, api_app), tokenizer)

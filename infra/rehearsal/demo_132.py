"""Loopback-only demo rehearsal using fictional data and the real WEB screens."""
import asyncio
import hmac
import json
import os
from secrets import token_urlsafe
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from rag_api.auth import account_operations, routes
from rag_api.auth.login import COOKIE
from rag_api.contracts.common import trace_id
from rag_shared.errors import ApiError, install_error_handlers
from ui.main import create_app

PORT = int(os.environ.get("UPMUTOK_GROUPWARE_FIXTURE_PORT", "8142"))
ORIGIN = os.environ.get("UPMUTOK_GROUPWARE_FIXTURE_ORIGIN", f"http://localhost:{PORT}")
TEST_PASSWORD = "Upmutok132!"
DEPARTMENTS = {"HR": "인사팀", "IT": "IT팀"}
OJT_QUESTIONS = [
    "입사 첫날 그룹웨어와 사내 메신저는 어떻게 설정하나요?",
    "연차와 반차는 어디에서 신청하나요?",
]
accounts = {
    username: {"user_id": uuid4(), "login_id": username, "name": name,
               "role": role, "dept_code": "HR", "extra_depts": [], "status": "active", "password": TEST_PASSWORD}
    for username, name, role in (
        ("preview.lead", "테스트 부서장", "dept_manager"),
        ("preview.admin", "테스트 관리자", "admin"),
        ("preview.staff", "테스트 직원", "employee"),
        ("preview.new", "테스트 신입", "new_hire"),
    )
}
accounts["preview.pending"] = {
    "user_id": uuid4(), "login_id": "preview.pending", "name": "시연 신청자",
    "role": None, "dept_code": None, "requested_dept_code": "HR",
    "extra_depts": [], "status": "pending", "password": TEST_PASSWORD,
}
sessions = {}
jobs = {}
UPLOAD = "/admin/v1/ingestion/uploads"


async def session(token):
    account = accounts.get(sessions.get(token))
    if not account or account["status"] != "active":
        return None
    return {key: account[key] for key in ("user_id", "role", "dept_code", "extra_depts", "login_id", "name")}


async def verify(identifier, password, address, *, application=False, trace_id=None):
    account = accounts.get(identifier.strip().lower())
    if not account or not hmac.compare_digest(account["password"].encode(), password.encode()):
        raise ApiError(401, "UNAUTHENTICATED", "아이디와 비밀번호를 확인해 주세요.")
    if application:
        return {"status": account["status"], "can_edit": False}
    if account["status"] != "active":
        raise ApiError(403, "PENDING", "관리자 승인 후 로그인할 수 있습니다.")
    token = token_urlsafe(32)
    sessions[token] = account["login_id"]
    return token


async def logout(token):
    sessions.pop(token, None)


async def account_query(statement, actor, *args):
    if "register" in statement:
        identifier, name, password, _ = args
        if identifier in accounts:
            raise ApiError(409, "LOGIN_ID_EXISTS", "이미 사용 중인 아이디입니다.")
        user_id = uuid4()
        accounts[identifier] = {
            "user_id": user_id, "login_id": identifier, "name": name, "dept_code": None,
            "extra_depts": [], "role": None, "requested_dept_code": "HR", "password": password, "status": "pending",
        }
        return json.dumps({"user_id": str(user_id), "login_id": identifier, "status": "pending", "requested_dept_code": "HR"})
    if "pending" in statement:
        return json.dumps([
            {key: str(account[key]) for key in ("user_id", "login_id", "name", "requested_dept_code")}
            for account in accounts.values() if account["status"] == "pending"
        ])
    target, dept, role, _ = args
    account = next((record for record in accounts.values() if record["user_id"] == target), None)
    if not account or account["status"] != "pending" or dept not in DEPARTMENTS:
        return None
    account.update(status="active", dept_code=dept, role=role)
    return json.dumps({"status": "active"})


async def upstream(request):
    account = None
    cookie = request.headers.get("Cookie", "")
    if cookie.startswith(COOKIE + "="):
        account = await session(cookie.split("=", 1)[1])
    path = request.url.path
    trace = "local-preview"
    if path.startswith("/api/v1/auth/"):
        return await auth_transport.handle_async_request(request)
    if path == "/api/v1/ui/context":
        return httpx.Response(200, json={
            "authenticated": bool(account), "role": account["role"].upper() if account else None,
            "account_dept": account["dept_code"] if account else None, "departments": DEPARTMENTS,
            "ojt_questions": OJT_QUESTIONS if account and account["role"] == "new_hire" else [],
        })
    if path == "/api/v1/qa/answers" and not account:
        return httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED", "message": "로그인이 필요합니다.", "trace_id": trace}})
    def sample(doc_id, title, text, doc_type="official_policy"):
        return {"title": title, "text": text, "doc_id": doc_id, "doc_version": "v1",
                "doc_type": doc_type, "dept_name": "인사팀", "effective_from": "2026-12-01"}

    public = sample("PUBLIC-132", "공개 입사 안내", "입사 첫날에는 안내 데스크에서 방문 등록을 해 주세요.", "ojt_guide")
    project = sample("PUBLIC-PROJECT-132", "업무톡 프로젝트 소개",
                     "업무톡에서 사내 규정과 업무 절차를 찾고 답변의 근거 문서를 확인할 수 있어요.", "ojt_guide")
    qa_guide = sample("PUBLIC-QA-132", "오류 제보 방법",
                      "수행한 동작, 발생한 문제, 기대 결과를 정리해 담당자에게 알려주세요.", "ojt_guide")
    login_guide = sample("PUBLIC-LOGIN-132", "로그인 문제 해결",
                         "관리자가 발급한 사내 계정을 사용하고, 로그인 문제가 있으면 계정 담당자에게 문의해 주세요.", "ojt_guide")
    public_topics = [
        (public, ("공개", "입사", "출근")),
        (project, ("프로젝트", "서비스")),
        (qa_guide, ("qa", "오류", "제보")),
        (login_guide, ("계정", "로그인", "비밀번호")),
    ]
    staff = sample("IT-HR-132", "출장비 정산 안내", "출장비 정산 요청에 영수증을 첨부해 주세요.")
    onboarding = sample("OJT-HR-132", "입사 첫날 OJT 안내",
                        "발급받은 계정으로 그룹웨어에 로그인하고 사내 메신저에서 부서 채널에 참여합니다.", "ojt_guide")
    leave = sample("OJT-HR-133", "신입 근태 신청 안내", "연차와 반차는 그룹웨어의 근태 신청 메뉴에서 신청합니다.", "ojt_guide")
    notice = {"kind": "discoverable", "title": "해외출장 경비 정산 세칙", "dept_owner": "IT", "dept_name": "IT팀",
              "text": "원문 열람이 필요하면 소관 부서에 업무협조전을 제출해 주세요."}
    if path == "/api/v1/search/documents":
        query = json.loads(request.content)["query"].casefold()
        fallback = "키워드" in query
        results = [item for item, keywords in public_topics if any(keyword in query for keyword in keywords)]
        if account and "해외출장" not in query and ("출장" in query or fallback):
            results.append(staff)
        hits = [{**item, "snippets": [{"text": item["text"], "chunk_id": "c1", "section_path": "안내"}]} for item in results]
        return httpx.Response(200, json={
            "status": {"is_fallback": fallback, "reason_codes": ["EMBEDDING_UNAVAILABLE"] if fallback else []},
            "total": len(hits), "documents": hits,
            "reference_templates": [], "reference_cases": [], "term_cards": [],
            "notices": [notice] if account and "출장" in query else [],
        })
    if path == "/api/v1/qa/answers":
        question = json.loads(request.content)["question"]
        doc = onboarding if "입사 첫날" in question else leave if "연차" in question else staff
        if "원문" in question:
            return httpx.Response(200, json={
                "result": "fallback_excerpts", "status": {"is_fallback": True}, "trace_id": trace, "notices": [],
                "excerpts": [{**doc, "chunk_id": "c1"}],
            })
        return httpx.Response(200, json={
            "result": "answered", "status": {}, "trace_id": trace, "notices": [], "conflict_clauses": [],
            "answer": [{"text": doc["text"], "citations": ["c1"]}],
            "evidence": [{**doc, "chunk_id": "c1", "clause_label": "안내", "source_tier": 1}],
        })
    if path.startswith("/api/v1/documents/"):
        visible = [item for item, _ in public_topics]
        if account:
            visible.extend((staff, onboarding, leave))
        doc = next((item for item in visible if path.endswith("/" + item["doc_id"])), None)
        if doc:
            return httpx.Response(200, json={
                **doc, "body": doc["text"], "versions": [],
                "location": {"found": True, "text": doc["text"]} if request.url.params.get("chunk_id") else None,
            })
    return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "문서를 찾을 수 없습니다.", "trace_id": trace}})


os.environ.pop("WEB_LOCAL_LOGIN_ENABLED", None)
os.environ.pop("WEB_INGESTION_ENABLED", None)
os.environ.pop("APP_API_CA_FILE", None)
fixture_settings = {
    "login_origin": ORIGIN,
    "login_service": SimpleNamespace(session=session, verify=verify, logout=logout),
    "account_database_url": "synthetic fixture",
    "account_pool": SimpleNamespace(fetchval=account_query),
    "account_writes_enabled": os.environ.get("UPMUTOK_GROUPWARE_FIXTURE_ACCOUNT_WRITES") == "true",
}

def attach_fixture_auth(service):
    for key, value in fixture_settings.items():
        setattr(service.state, key, value)
    service.include_router(routes.router)
    service.include_router(account_operations.router)
    install_error_handlers(service, trace_id)

fixture_auth = FastAPI()
attach_fixture_auth(fixture_auth)
auth_transport = httpx.ASGITransport(app=fixture_auth)
app = create_app(api_origin="https://fixture.invalid", public_origin=ORIGIN, transport=httpx.MockTransport(upstream))
# The fixture always runs on loopback. WEB's TLS startup policy is unchanged.
app.state.local_login_enabled = app.state.ingestion_enabled = True
attach_fixture_auth(app)


async def require_uploader(request):
    viewer = await session(request.cookies.get(COOKIE))
    if not viewer:
        raise ApiError(401, "UNAUTHENTICATED", "로그인이 필요합니다.")
    if viewer["role"] not in ("admin", "dept_manager"):
        raise ApiError(403, "FORBIDDEN", "문서를 올릴 권한이 없습니다.")
    return viewer


@app.post(UPLOAD, status_code=202, max_body_size=2 * 1024 * 1024)
async def upload(request: Request):
    viewer = await require_uploader(request)
    if request.headers.get("Origin") != ORIGIN:
        raise ApiError(403, "INVALID_ORIGIN", "요청을 확인할 수 없습니다.")
    async with request.form() as body:
        file = body.get("file")
        name = getattr(file, "filename", "")
        mode = body.get("mode")
        if not name.lower().endswith(".md") or mode not in ("new", "new_version"):
            raise ApiError(422, "INVALID_INPUT", "Markdown 파일과 업로드 유형을 확인해 주세요.")
        job_id = uuid4()
        doc_id = body.get("doc_id") or "IT-HR-132"
        scenario = "poll.md" if body.get("reason") == "SSE 재조회 테스트" else name
    jobs[job_id] = (viewer["user_id"], monotonic(), scenario, doc_id)
    return {"job_id": str(job_id), "status": "accepted", "doc_id": doc_id}


async def get_job(request, job_id):
    viewer = await require_uploader(request)
    job = jobs.get(job_id)
    if not job or job[0] != viewer["user_id"]:
        raise ApiError(404, "NOT_FOUND", "작업을 찾을 수 없습니다.")
    return job


def progress(job_id, job):
    _, started, filename, doc_id = job
    elapsed = monotonic() - started
    status = "accepted" if elapsed < 1.4 else "processing" if elapsed < 4 else "published"
    if elapsed >= 4 and filename == "fail.md":
        status = "failed"
    return {"job_id": str(job_id), "doc_id": doc_id, "status": status, "queue_position": int(elapsed < 1.4),
            "errors": ["PREVIEW:TEST_FAILURE"] if status == "failed" else []}


@app.get(UPLOAD + "/{job_id}")
async def upload_status(job_id: UUID, request: Request):
    return progress(job_id, await get_job(request, job_id))


@app.get(UPLOAD + "/{job_id}/events")
async def upload_events(job_id: UUID, request: Request):
    job = await get_job(request, job_id)
    if job[2] == "poll.md":
        raise ApiError(503, "TEST_DISCONNECT", "폴링 동작 확인용 연결 오류입니다.")

    async def events():
        previous = None
        while True:
            data = progress(job_id, job)
            if data["status"] != previous:
                yield f"event: status\ndata: {json.dumps(data)}\n\n"
                previous = data["status"]
            if previous in ("published", "failed"):
                return
            await asyncio.sleep(0.25)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False, proxy_headers=False)

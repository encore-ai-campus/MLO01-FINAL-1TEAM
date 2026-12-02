"""통합 적재 API(약속서 03E v0.1): 권한·입력 검사·머리말 쓰기·원본 저장·접수·진행 상태. DB·저장소 없이(가짜 조회, boto3 Stubber)."""
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime

import boto3
import pytest
from asgi_client import request
from botocore.stub import ANY, Stubber

from rag_pipeline import ingestion
from rag_pipeline.ingestion import DocInfo, Job, MemoryIntake
from rag_pipeline.main import Config, create_app
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.version_header import parse_source

URL = "/admin/v1/ingestion/uploads"
DEPTS = {"FIN": True, "HR": True, "OLD": False}
HEADER = ('---\ndoc_id: IT-FIN-008\ntitle: "지출결의서 작성 매뉴얼"\ndoc_type: official_policy\nsource_tier: 1\n'
          'knowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [FIN]\neffective_from: "2026-12-01"\n---\n')
DOC = HEADER + "# 지출결의서\n\n## 제1조 (목적)\n본문.\n"
FORM = {"doc_id": "IT-FIN-009", "title": "외주 대금 정산", "doc_type": "official_policy", "source_tier": "1",
        "knowledge_pack": "it_service", "dept_owner": "FIN", "allowed_depts": "FIN,HR", "effective_from": "2026-12-01"}


def who(role="ADMIN", dept="FIN", status="ACTIVE", n=1) -> AuthContext:
    return AuthContext(principal_type="user", user_id=uuid.UUID(int=n), status=status, dept_code=dept, role=role,
                       active_pack="it_service", snapshot_at=datetime.now(UTC))


@pytest.fixture
def app():
    app = create_app()  # lifespan 대신 상태를 직접 둠
    docs: dict[str, DocInfo] = {"IT-FIN-008": DocInfo("FIN", ("FIN",)), "IT-HR-001": DocInfo("HR", ("ALL_EMP",)),
                                "IT-HR-002": DocInfo("HR", ("HR",))}

    async def lookup(doc_id):
        return docs.get(doc_id)
    app.state.cfg = Config("x", "base,it_service", "raw")
    app.state.active_pack, app.state.departments, app.state.lookup_doc = "it_service", DEPTS, lookup
    app.state.s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    app.state.intake = MemoryIntake()
    act_as(app, who())
    return app


def act_as(app, ctx: AuthContext):
    async def fake():
        return ctx
    app.dependency_overrides[get_auth_context] = fake


def upload(app, text: str | bytes = DOC, mode="new", name="a.md", stored: list | None = None, **form):
    """올리기. `stored` 를 주면 저장소가 받은 put_object 인자를 담음(주지 않으면 저장소를 부르면 안 됨)."""
    data = text.encode() if isinstance(text, str) else text
    with Stubber(app.state.s3) as stub:
        if stored is not None:
            stub.add_response("put_object", {"VersionId": "ver-1"}, {k: ANY for k in (
                "Bucket", "Key", "Body", "ContentType", "ChecksumSHA256", "Metadata",
                *(("ServerSideEncryption", "SSEKMSKeyId") if app.state.cfg.kms_key_id else ()))})
            stub_hook(app, stored)
        res = request(app, "POST", URL, files={"file": (name, data, "text/markdown")}, data={"mode": mode, **form})
        if res.status_code == 202:
            stub.assert_no_pending_responses()
    return res


def stub_hook(app, stored: list):
    app.state.s3.meta.events.register("before-parameter-build.s3.PutObject", lambda params, **_: stored.append(dict(params)))


def issues(res) -> list[str]:
    return res.json()["error"].get("issues", [])


# --- 받기 ---------------------------------------------------------------------------------------------------

def test_file_with_header_is_stored_as_uploaded_and_job_recorded(app):
    stored: list = []
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=stored, reason="정산 기한 개정 (제6조)")
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "accepted" and body["status_url"] == f"{URL}/{body['job_id']}"
    assert body["events_url"] == f"{URL}/{body['job_id']}/events" and body["warnings"] == []
    put = stored[0]
    data = DOC.replace("IT-FIN-008", "IT-FIN-010").encode()
    assert (put["Bucket"], put["Key"], put["Body"]) == ("raw", "IT-FIN-010.md", data)  # 올린 바이트 그대로
    assert put["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(data).digest()).decode()
    assert put["Metadata"]["uploader"] == str(uuid.UUID(int=1))
    assert put["Metadata"]["reason"].isascii() and "%EC" in put["Metadata"]["reason"]  # 한글 까닭은 퍼센트 인코딩
    job = app.state.intake.jobs[body["job_id"]]
    assert (job.object_key, job.object_version, job.sha256, job.doc_id) == (
        "IT-FIN-010.md", "ver-1", hashlib.sha256(data).hexdigest(), "IT-FIN-010")


def test_form_fields_become_the_header(app):
    stored: list = []
    assert upload(app, "# 외주 대금\n\n본문.\n", stored=stored, **FORM, effective_to="2027-06-30").status_code == 202
    meta, body = parse_source(stored[0]["Body"].decode())
    expect = {**FORM, "source_tier": 1, "allowed_depts": ["FIN", "HR"], "effective_to": "2027-06-30"}
    assert {k: meta[k] for k in expect} == expect and body == "# 외주 대금\n\n본문."


def test_standard_template_goes_under_its_prefix(app):
    stored: list = []
    form = {**FORM, "doc_type": "standard_template", "source_tier": "2"}
    form.pop("effective_from")
    assert upload(app, "양식 본문\n", stored=stored, **form).status_code == 202
    assert stored[0]["Key"] == "standard/IT-FIN-009.md"


def test_effective_to_is_written_into_an_existing_header(app):
    stored: list = []
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=stored, effective_to="2027-01-31").status_code == 202
    assert parse_source(stored[0]["Body"].decode())[0]["effective_to"] == "2027-01-31"
    other = DOC.replace("IT-FIN-008", "IT-FIN-010").replace("---\n#", 'effective_to: "2027-03-31"\n---\n#')
    res = upload(app, other, effective_to="2027-01-31")
    assert res.status_code == 422 and issues(res) == ["DATA:INVALID_VALUE:effective_to"]


def test_unknown_header_key_is_a_warning(app):
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010").replace("---\n#", "owner_note: x\n---\n#"), stored=[])
    assert res.status_code == 202 and res.json()["warnings"] == ["WARN:UNKNOWN_KEY:owner_note"]


def test_new_version_of_an_existing_document(app):
    assert upload(app, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202


# --- 입력 검사(422) ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw, expect", [
    ({"name": "a.docx"}, ["DATA:INVALID_VALUE:file"]),
    ({"text": "머리말 없음".encode("cp949")}, ["DATA:INVALID_VALUE:file"]),
    ({"mode": "replace"}, ["DATA:INVALID_VALUE:mode"]),
    ({"mode": "new_version"}, ["DATA:MISSING_FIELD:doc_id"]),
    ({"mode": "new_version", "doc_id": "IT-FIN-001"}, ["DATA:INVALID_VALUE:doc_id"]),  # 고른 문서 ≠ 머리말
    ({"title": "다른 제목"}, ["DATA:INVALID_VALUE:title"]),  # 머리말이 있는데 화면 입력
    ({"text": DOC.replace("dept_owner: FIN", "dept_owner: OLD")}, ["DATA:UNKNOWN_DEPT"]),  # 폐지 부서
    ({"text": DOC.replace('title: "지출결의서 작성 매뉴얼"\n', "")}, ["DATA:MISSING_FIELD:title"]),
    ({"text": "---\n: :\n본문"}, ["DATA:FRONTMATTER_PARSE"]),
    # 값 모양이 틀려도 500 이 아니라 422(목록은 집합·사전 조회에서, 어긋난 대괄호 주소는 urlsplit 에서 예외가 났었음)
    ({"text": DOC.replace("doc_type: official_policy", "doc_type: [official_policy, ojt_guide]")}, ["DATA:INVALID_VALUE:doc_type"]),
    ({"text": DOC.replace("knowledge_pack: it_service", "knowledge_pack: [it_service, base]")}, ["DATA:INVALID_VALUE:knowledge_pack"]),
    ({"text": DOC.replace("dept_owner: FIN", "dept_owner: [FIN, HR]")}, ["DATA:INVALID_VALUE:dept_owner"]),
    ({"text": DOC.replace("dept_owner: FIN\n", "dept_owner: FIN\nsource_url: http://[::1\n")}, ["DATA:INVALID_VALUE:source_url"]),
    # 숫자 읽기(`isdigit` 은 "²" 도 참, int 는 아주 긴 숫자를 거절)가 500 이던 화면 입력 경로
    ({"text": DOC.replace("source_tier: 1", "source_tier: ²"), "effective_to": "2027-01-01"}, ["DATA:INVALID_VALUE:source_tier"]),
    ({"text": "본문\n", **FORM, "source_tier": "²"}, ["DATA:INVALID_VALUE:source_tier"]),
    ({"text": "본문\n", **FORM, "source_tier": "9" * 5000}, ["DATA:INVALID_VALUE:source_tier"]),
    ({"text": "본문\n", **FORM, "title": "제목\nchapter_id: ²\n끝"}, ["DATA:INVALID_VALUE:title"]),  # 줄바꿈으로 키를 끼움
    # 숫자로만 된 값은 자릿수와 관계없이 같은 판정(정수로 읽혀 문서 ID·source_tier 가 아님), 정수 변환 상한을 넘으면 읽기 오류
    *(({"text": DOC.replace("doc_id: IT-FIN-008", f"doc_id: {n}")}, ["DATA:INVALID_VALUE:doc_id"]) for n in ("1" * 9, "1" * 10, "1" * 4300)),
    *(({"text": DOC.replace("source_tier: 1", f"source_tier: {n}")}, ["DATA:INVALID_VALUE:source_tier"]) for n in ("1" * 9, "1" * 10)),
    ({"text": DOC.replace("doc_id: IT-FIN-008", "doc_id: " + "1" * 5000)}, ["DATA:FRONTMATTER_PARSE"]),
    ({"text": DOC.replace("source_tier: 1", "source_tier: " + "1" * 5000), "effective_to": "2027-01-01"}, ["DATA:FRONTMATTER_PARSE"]),  # 화면 입력이 있을 때의 다시 읽기
])
def test_rejected_input(app, kw, expect):
    res = upload(app, **kw)
    assert res.status_code == 422 and res.json()["error"]["code"] == "VALIDATION_FAILED" and issues(res) == expect, res.text


def test_form_values_that_would_not_read_back_are_rejected(app):
    """큰따옴표·쉼표가 든 값은 머리말로 쓰면 다르게 읽혀 받지 않음."""
    res = upload(app, "본문\n", **{**FORM, "title": '"외주" 정산'})
    assert res.status_code == 422 and issues(res) == ["DATA:INVALID_VALUE:title"]
    res = upload(app, "본문\n", **{k: v for k, v in FORM.items() if k != "title"})
    assert res.status_code == 422 and issues(res) == ["DATA:MISSING_FIELD:title"]


def test_too_large_is_413(app):
    assert upload(app, DOC + "가" * ingestion.MAX_UPLOAD_BYTES).status_code == 413


# --- 권한 ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("ctx, status, code", [
    (AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(UTC)), 401, "UNAUTHENTICATED"),
    (who(status="PENDING"), 403, "ACCOUNT_PENDING"),
    (who("EMPLOYEE"), 403, "ROLE_REQUIRED"),
    (who("NEW_HIRE"), 403, "ROLE_REQUIRED"),
])
def test_only_admins_and_dept_managers_upload(app, ctx, status, code):
    act_as(app, ctx)
    res = upload(app)
    assert (res.status_code, res.json()["error"]["code"]) == (status, code)


@pytest.mark.parametrize("ctx, kw, status", [
    (who(), {}, 409),                                                          # 새 문서인데 이미 있음
    (who("DEPT_MANAGER", "HR"), {}, 409),                                      # 볼 수 없어도 ID 는 겹칠 수 없음
    (who(), {"mode": "new_version", "doc_id": "IT-FIN-999", "text": DOC.replace("IT-FIN-008", "IT-FIN-999")}, 404),
    (who("DEPT_MANAGER", "HR"), {"text": DOC.replace("IT-FIN-008", "IT-FIN-010")}, 403),  # 다른 부서 새 문서
    (who("DEPT_MANAGER", "FIN"), {"mode": "new_version", "doc_id": "IT-HR-001",  # 볼 수 있는 다른 부서 문서
                                  "text": DOC.replace("IT-FIN-008", "IT-HR-001")}, 403),
    (who("DEPT_MANAGER", "FIN"), {"mode": "new_version", "doc_id": "IT-HR-002",  # 볼 수 없는 문서는 404
                                  "text": DOC.replace("IT-FIN-008", "IT-HR-002")}, 404),
    (who("DEPT_MANAGER", "FIN"), {"mode": "new_version", "doc_id": "IT-FIN-008",  # 자기 문서를 다른 부서로 넘김
                                  "text": DOC.replace("dept_owner: FIN", "dept_owner: HR")}, 403),
])
def test_access(app, ctx, kw, status):
    act_as(app, ctx)
    res = upload(app, **kw)
    assert res.status_code == status, res.text
    assert app.state.intake.jobs == {}  # 저장·접수 없음(Stubber 에 응답이 없어 불렀으면 500)


def test_dept_manager_uploads_own_department(app):
    act_as(app, who("DEPT_MANAGER", "FIN"))
    assert upload(app, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[]).status_code == 202


def test_kms_key_is_sent_when_configured(app):
    app.state.cfg = Config("x", "base,it_service", "raw", kms_key_id="arn:aws:kms:key/1")
    stored: list = []
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=stored).status_code == 202
    assert (stored[0]["ServerSideEncryption"], stored[0]["SSEKMSKeyId"]) == ("aws:kms", "arn:aws:kms:key/1")


# --- 진행 상태 -------------------------------------------------------------------------------------------------

def add_job(app, uploader=1, status="accepted") -> Job:
    job = Job(str(uuid.uuid4()), str(uuid.UUID(int=uploader)), "IT-FIN-008", "IT-FIN-008.md", "ver-1", "ab", status=status)
    app.state.intake.jobs[job.job_id] = job
    return job


def test_status_shows_only_contract_fields(app):
    job = add_job(app)
    body = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert body["status"] == "accepted" and body["job_id"] == job.job_id
    assert not {"uploader", "object_key", "object_version", "sha256"} & set(body)


def test_status_of_someone_elses_job_is_404(app):
    job = add_job(app, uploader=2)
    act_as(app, who("DEPT_MANAGER"))
    assert request(app, "GET", f"{URL}/{job.job_id}").status_code == 404
    assert request(app, "GET", f"{URL}/{job.job_id}/events").status_code == 404
    act_as(app, who())  # 관리자는 모두
    assert request(app, "GET", f"{URL}/{job.job_id}").status_code == 200
    assert request(app, "GET", f"{URL}/{uuid.uuid4()}").status_code == 404


def test_events_send_each_change_and_close_on_final(app, monkeypatch):
    job = add_job(app)
    monkeypatch.setattr(ingestion, "POLL_S", 0)
    real_get, calls = app.state.intake.get, []

    async def get(job_id):  # 두 번째로 볼 때 처리 중, 세 번째에 반영 완료
        calls.append(job_id)
        job.status = {2: "processing", 3: "published"}.get(len(calls), job.status)
        return await real_get(job_id)
    app.state.intake.get = get
    res = request(app, "GET", f"{URL}/{job.job_id}/events")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    assert res.headers["x-accel-buffering"] == "no"  # 웹 앞단(nginx)이 모아 보내지 않게
    events = [json.loads(line[5:]) for line in res.text.splitlines() if line.startswith("data:")]
    assert [e["status"] for e in events] == ["accepted", "processing", "published"]
    assert res.text.count("event: status") == 3


def test_new_document_still_being_processed_cannot_be_taken_by_another_upload(app):
    """처리 전(문서 표에 없음)인 새 문서와 같은 ID 의 새 문서는 409: 다른 부서가 같은 키를 덮어 소관을 가로채지 못함."""
    text = DOC.replace("IT-FIN-008", "IT-FIN-010")
    act_as(app, who("DEPT_MANAGER", "FIN"))
    assert upload(app, text, stored=[]).status_code == 202
    act_as(app, who("DEPT_MANAGER", "HR", n=2))
    res = upload(app, text.replace("dept_owner: FIN", "dept_owner: HR").replace("[FIN]", "[HR]"))
    assert res.status_code == 409 and len(app.state.intake.jobs) == 1
    next(iter(app.state.intake.jobs.values())).status = "failed"  # 앞의 접수가 끝나면(실패) 다시 올릴 수 있음
    act_as(app, who("DEPT_MANAGER", "FIN"))
    assert upload(app, text, stored=[]).status_code == 202


def test_a_header_read_error_after_the_form_is_applied_is_422_not_500(app, monkeypatch):
    """머리말을 쓰거나 고친 뒤 다시 읽다 ValueError 가 나도(지금은 닿는 입력이 없지만) 500 이 아니라 `DATA:FRONTMATTER_PARSE` 422."""
    def broken(text):
        raise ValueError("x")
    monkeypatch.setattr(ingestion, "parse_source", broken)
    for kw in ({"text": DOC, "effective_to": "2027-01-01"}, {"text": "본문\n", **FORM}):
        res = upload(app, **kw)
        assert res.status_code == 422 and issues(res) == ["DATA:FRONTMATTER_PARSE"], res.text


def test_times_in_responses_are_korean_time(app):
    """밖으로 내는 시각은 한국 시간 +09:00(api/common.md 5절, 서비스 시간대는 Asia/Seoul 하나)."""
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[])
    body = request(app, "GET", f"{URL}/{res.json()['job_id']}").json()
    assert body["accepted_at"].endswith("+09:00"), body["accepted_at"]


def test_pipeline_db_connections_use_korean_time(monkeypatch):
    """DB 연결의 시간대도 Asia/Seoul(rag_api 와 같음): 설치의 DB 기본 시간대가 빠져도 시간대 없는 값을 한국 시각으로 읽고 씀."""
    import asyncio

    from fastapi import FastAPI

    from rag_pipeline import main
    seen = {}

    async def create_pool(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("여기서 멈춤")
    monkeypatch.setattr(main.asyncpg, "create_pool", create_pool)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/x")
    monkeypatch.setenv("ACTIVE_PACKS", "base,it_service")
    monkeypatch.setenv("RAW_BUCKET", "raw")

    async def start():
        async with main.lifespan(FastAPI()):
            pass
    with pytest.raises(RuntimeError, match="여기서 멈춤"):
        asyncio.run(start())
    assert seen["server_settings"] == {"timezone": "Asia/Seoul"}

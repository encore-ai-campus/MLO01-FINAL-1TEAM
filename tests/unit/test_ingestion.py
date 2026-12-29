"""통합 적재 API(약속서 03E v0.2): 권한·입력 검사·머리말 쓰기·원본 저장·접수·진행 상태. DB·저장소 없이(가짜 조회, 포트 가짜)."""
import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from asgi_client import request
from intake_fakes import MemoryIntake
from readers import default_reader
from storage_fakes import MemoryOriginalStore

from rag_pipeline import ingestion, intake_store
from rag_pipeline.ingestion import DocInfo, Job
from rag_pipeline.main import Config, create_app
from rag_pipeline.storage import StorageAccessError, StorageTransientError
from rag_shared import source_header
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.policy_settings import DEFAULTS
from rag_shared.version_header import parse_source

URL = "/admin/v1/ingestion/uploads"
DEPTS = {"FIN": True, "HR": True, "LGL": True, "OLD": False}
HEADER = ('---\ndoc_id: IT-FIN-008\ntitle: "지출결의서 작성 매뉴얼"\ndoc_type: official_policy\nsource_tier: 1\n'
          'knowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [FIN]\neffective_from: "2026-12-01"\n---\n')
DOC = HEADER + "# 지출결의서\n\n## 제1조 (목적)\n본문.\n"
FORM = {"doc_id": "IT-FIN-009", "title": "외주 대금 정산", "doc_type": "official_policy", "source_tier": "1",
        "knowledge_pack": "it_service", "dept_owner": "FIN", "allowed_depts": "FIN,HR", "effective_from": "2026-12-01"}


def who(role="ADMIN", dept="FIN", status="ACTIVE", n=1, extra=()) -> AuthContext:
    return AuthContext(principal_type="user", user_id=uuid.UUID(int=n), status=status, dept_code=dept, role=role,
                       extra_depts=list(extra), active_pack="it_service", snapshot_at=datetime.now(UTC))


def make_app(*, auth_resolver=None):
    app = create_app(auth_resolver=auth_resolver)  # lifespan 대신 상태를 직접 둠
    docs: dict[str, DocInfo] = {"IT-FIN-008": DocInfo("FIN", ("FIN",), "B"), "IT-HR-001": DocInfo("HR", ("ALL_EMP",), "C"),
                                "IT-HR-002": DocInfo("HR", ("HR",), "B"), "IT-LGL-001": DocInfo("LGL", ("LGL",), "A")}

    async def lookup(doc_id):
        return docs.get(doc_id)
    app.state.cfg = Config("x", "raw")

    async def nothing_kept(doc_id):
        return {}
    app.state.active_pack, app.state.departments, app.state.lookup_doc = "it_service", DEPTS, lookup
    app.state.lookup_previous = nothing_kept
    app.state.original_store = MemoryOriginalStore(bucket="raw")
    app.state.intake = MemoryIntake(docs)
    return app


@pytest.fixture
def app():
    app = make_app()
    act_as(app, who())
    return app


def act_as(app, ctx: AuthContext):
    async def fake():
        return ctx
    app.dependency_overrides[get_auth_context] = fake


def upload(app, text: str | bytes = DOC, mode="new", name="a.md", stored: list | None = None, **form):
    """올리기. `stored` 를 주면 저장소 포트가 받은 기록을 담음(주지 않으면 저장소를 부르면 안 됨)."""
    data = text.encode() if isinstance(text, str) else text
    store = app.state.original_store
    before = len(store.stored)
    res = request(app, "POST", URL, files={"file": (name, data, "text/markdown")}, data={"mode": mode, **form})
    added = store.stored[before:]
    if stored is None:
        assert added == [], f"거부된 요청이 저장소를 호출함: {added}"
    else:
        stored.extend(added)
        if res.status_code == 202:
            assert len(added) == 1
    return res


def issues(res) -> list[str]:
    return res.json()["error"].get("issues", [])


def test_no_version_id_from_raw_bucket_is_not_accepted(app):
    """저장소가 판 ID 를 돌려주지 않으면(버전 관리 꺼짐) 접수하지 않음 — 운영 오류 500(경계 계약 v2.1 1.1)."""
    app.state.original_store.fail["put"] = RuntimeError("원천 버킷이 판 ID 를 돌려주지 않았습니다(버전 관리 확인)")
    try:
        res = request(app, "POST", URL, files={"file": ("a.md", DOC.replace("IT-FIN-008", "IT-FIN-010").encode(), "text/markdown")},
                      data={"mode": "new"})
    finally:
        app.state.original_store.fail.clear()
    assert res.status_code == 500, res.text
    assert app.state.intake.jobs == {}


# --- 받기 ---------------------------------------------------------------------------------------------------

def test_file_with_header_is_stored_as_uploaded_and_job_recorded(app):
    stored: list = []
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=stored, reason="정산 기한 개정 (제6조)")
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "accepted" and body["status_url"] == f"{URL}/{body['job_id']}"
    assert body["events_url"] == f"{URL}/{body['job_id']}/events" and body["warnings"] == []
    assert body["doc_id"] == "IT-FIN-010" and body["trace_id"].startswith("adm-")
    put = stored[0]
    data = DOC.replace("IT-FIN-008", "IT-FIN-010").encode()
    assert (put["doc_id"], put["key"], put["data"]) == ("IT-FIN-010", "IT-FIN-010.md", data)  # 올린 바이트 그대로
    assert put["sha256"] == hashlib.sha256(data).hexdigest()
    job = app.state.intake.jobs[body["job_id"]]
    # 메타데이터는 대조용 접수 기록 ID · 올린 사람만. 사유는 감사에만(16차 2절 #7, pipeline.md §9)
    assert (put["reservation"].intake_id, put["reservation"].uploaded_by) == (job.intake_id, str(uuid.UUID(int=1)))
    assert job.intake_id != job.job_id
    assert (job.object_uri, job.object_version, job.sha256, job.doc_id) == (
        "store://original/IT-FIN-010.md", put["version_id"], hashlib.sha256(data).hexdigest(), "IT-FIN-010")


def test_form_fields_become_the_header(app):
    stored: list = []
    assert upload(app, "# 외주 대금\n\n본문.\n", stored=stored, **FORM, effective_to="2027-06-30").status_code == 202
    meta, body = parse_source(stored[0]["data"].decode())
    expect = {**FORM, "source_tier": 1, "allowed_depts": ["FIN", "HR"], "effective_to": "2027-06-30"}
    assert {k: meta[k] for k in expect} == expect and body == "# 외주 대금\n\n본문."


def test_every_document_type_goes_to_one_key_doc_id_md(app):
    """원천 키는 `{doc_id}.md` 하나(16차 3절 #10, 옛 standard/·benchmark/ 접두사 폐지)."""
    stored: list = []
    form = {**FORM, "doc_type": "standard_template", "source_tier": "2"}
    form.pop("effective_from")
    assert upload(app, "양식 본문\n", stored=stored, **form).status_code == 202
    assert stored[0]["key"] == "IT-FIN-009.md"


# --- 문서 ID 자동 채번(명세 v0.5 2절) ---------------------------------------------------------------------------

def test_headerless_new_document_gets_the_next_number_of_its_prefix_and_department(app):
    """`{접두사}-{소관 부서}-{순번}`: 같은 접두사의 가장 큰 번호 + 1, 세 자리. 처리 중인(문서 표에 아직 없는) 번호도 피함."""
    form = {k: v for k, v in FORM.items() if k != "doc_id"}
    got = []
    for doc_type, extra in [("official_policy", {}), ("official_policy", {}), ("ojt_guide", {}),
                            ("standard_template", {"source_tier": "2"}), ("benchmark_reference", {"source_tier": "2"})]:
        stored: list = []
        res = upload(app, "# 본문\n\n내용.\n", stored=stored, **{**form, "doc_type": doc_type, **extra})
        assert res.status_code == 202, res.text
        meta = parse_source(stored[0]["data"].decode())[0]
        assert meta["doc_id"] == res.json()["doc_id"] and stored[0]["key"] == f"{meta['doc_id']}.md"
        assert app.state.intake.jobs[res.json()["job_id"]].doc_id == meta["doc_id"]
        got.append(meta["doc_id"])
    assert got == ["IT-FIN-009", "IT-FIN-010", "IT-FIN-011", "STD-FIN-001", "BM-FIN-001"]  # IT-FIN-008 이 이미 있음
    act_as(app, who("DEPT_MANAGER", "HR"))
    res = upload(app, "본문\n", stored=[], **{**form, "dept_owner": "HR", "allowed_depts": "HR"})
    assert res.json()["doc_id"] == "IT-HR-003"  # IT-HR-001 · 002 가 있음


def test_number_goes_to_four_digits_after_999(app):
    app.state.intake.doc_ids.add("IT-FIN-999")
    res = upload(app, "본문\n", stored=[], **{k: v for k, v in FORM.items() if k != "doc_id"})
    assert res.json()["doc_id"] == "IT-FIN-1000"


@pytest.mark.parametrize("doc_id", ["it-fin-031", "IT-FIN-31", "XX-FIN-031", "IT-FIN-031a", "IT-FIN-０３１"])
def test_doc_id_typed_for_a_headerless_new_document_must_have_the_form(app, doc_id):
    res = upload(app, "본문\n", **{**FORM, "doc_id": doc_id})
    assert res.status_code == 422 and issues(res) == ["DATA:INVALID_VALUE:doc_id"]


def test_typed_doc_id_that_exists_is_409(app):
    assert upload(app, "본문\n", **{**FORM, "doc_id": "IT-FIN-008"}).status_code == 409


def test_raw_bucket_failure_abandons_the_reserved_job_and_is_503(app):
    """확실한 저장소 PUT 실패: 작업 결과 abandoned + 작업 행 지움 + 503(pipeline.md §3.1 10). 접수 확정은 하지 않음."""
    app.state.original_store.fail["put"] = StorageAccessError("AccessDenied", definitive_put_failure=True)
    try:
        res = request(app, "POST", URL, files={"file": ("a.md", DOC.replace("IT-FIN-008", "IT-FIN-010").encode(), "text/markdown")},
                      data={"mode": "new"})
    finally:
        app.state.original_store.fail.clear()
    assert (res.status_code, res.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    assert app.state.intake.jobs == {} and app.state.intake.reserved == {}
    assert list(app.state.intake.abandoned.values()) == [("IT-FIN-010", "OPS:RAW_PUT_FAILED")]
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[]).status_code == 202  # 다시 올릴 수 있음


def test_ambiguous_s3_failure_leaves_reservation_for_reconcile(app):
    app.state.original_store.fail["put"] = StorageTransientError("InternalError", definitive_put_failure=False)
    try:
        res = request(app, "POST", URL, files={"file": ("a.md", DOC.replace("IT-FIN-008", "IT-FIN-010").encode())},
                      data={"mode": "new"})
    finally:
        app.state.original_store.fail.clear()
    assert (res.status_code, res.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    assert list(app.state.intake.reserved.values()) == ["IT-FIN-010"]
    assert not app.state.intake.jobs and not app.state.intake.abandoned


def test_effective_to_is_written_into_an_existing_header(app):
    stored: list = []
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=stored, effective_to="2027-01-31").status_code == 202
    assert parse_source(stored[0]["data"].decode())[0]["effective_to"] == "2027-01-31"
    other = DOC.replace("IT-FIN-008", "IT-FIN-010").replace("---\n#", 'effective_to: "2027-03-31"\n---\n#')
    res = upload(app, other, effective_to="2027-01-31")
    assert res.status_code == 422 and issues(res) == ["DATA:INVALID_VALUE:effective_to"]


def test_unknown_header_key_does_not_override_required_field_validation(app):
    text = DOC.replace('title: "지출결의서 작성 매뉴얼"', "owner_note: x")
    res = upload(app, text)
    assert res.status_code == 422 and issues(res) == ["DATA:MISSING_FIELD:title"]
    assert not app.state.intake.jobs and not app.state.intake.reserved


def test_unknown_header_key_is_a_warning(app):
    raw = DOC.replace("IT-FIN-008", "IT-FIN-010").replace(
        "---\n#", '"person@example.test": "private uploaded text"\n---\n#',
    )
    res = upload(app, raw, stored=[])
    assert res.status_code == 202
    receipt = res.json()
    assert receipt["warnings"] == ["WARN:UNKNOWN_KEY:redacted"]
    status = request(app, "GET", receipt["status_url"])
    assert status.json()["warnings"] == receipt["warnings"]
    for response in (res, status):
        assert "person@example.test" not in response.text and "private uploaded text" not in response.text


def test_normalized_warning_codes_exclude_uploaded_key_text():
    from rag_pipeline.warning_codes import normalize_warning_codes

    assert normalize_warning_codes([
        "WARN:UNKNOWN_KEY:person@example.test",
        "WARN:PII_IN_HEADER:title:phone_number",
        "WARN:PII_IN_HEADER:uploaded_name:phone_number",
        "WARN:PII_IN_HEADER:title:private_text",
        "WARN:PII_IN_HEADER:title:resident_registration_number",
        "raw uploaded text",
    ]) == ["WARN:UNKNOWN_KEY:redacted", "WARN:PII_IN_HEADER:title:phone_number",
           "WARN:PII_IN_HEADER:title:resident_registration_number"]  # 종류 이름은 고정 목록으로만 거름(설정 안 봄)


def test_intake_insert_retains_warning_codes(monkeypatch):
    # 접수 확정은 2단계 예약(20261208_01)을 읽은 뒤라 경고 열이 늘 있음 → 열 없는 경우는 없음
    job = Job(str(uuid.uuid4()), str(uuid.uuid4()), "IT-FIN-008", None, None, "0" * 64, str(uuid.uuid4()),
              warnings=["WARN:UNKNOWN_KEY:person@example.test"])
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={
        "doc_lineage_key": job.doc_id, "trace_id": job.trace_id, "reservation_intake_id": uuid.UUID(job.intake_id),
        "reservation_uploaded_by": uuid.UUID(job.uploader), "reservation_source_type": "official_policy",
        "reservation_warnings": ["WARN:UNKNOWN_KEY:redacted"], "reservation_requires_review": False, "reservation_source_format": "md",
        "reservation_sha256": job.sha256,
        "reservation_put_started_at": datetime.now(UTC)})
    conn.execute = AsyncMock(side_effect=["INSERT 0 1", "UPDATE 1"])
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(ingestion.audit, "record", AsyncMock())

    asyncio.run(ingestion.PgIntake(pool).finalize_intake(job, "official_policy", {}, None))

    query, *args = conn.execute.await_args_list[0].args
    assert "INSERT INTO document_intake" in query and args[-3:] == [["WARN:UNKNOWN_KEY:redacted"], False, "md"]
    assert "person@example.test" not in repr(conn.execute.await_args_list)


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("has_warnings", [False, True])
def test_pg_status_reloads_the_versioned_warning_array(completed, has_warnings):
    now = datetime.now(UTC)
    row = dict(job_status="pending", uploaded_by=None, doc_lineage_key="IT-FIN-008",
               object_uri=None, object_version_id=None, file_hash=None, intake_id=None,
               ahead=0, created_at=now, trace_id=None, outcome="done", version_status="published",
               result_code=None, error_message=None, doc_version="v1", version_id=None, finished_at=now,
               warnings=["WARN:UNKNOWN_KEY:unrecognized"] if has_warnings else None, convert_warnings=["WARN:CONVERT_IMAGE:2:p3-4", "문서의 글", "WARN:CONVERT_IMAGE:2 문서의 글"], published_rule=None,
               source_format="pdf")
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=has_warnings)
    pool.fetchrow = AsyncMock(side_effect=[None, row] if completed else [row])
    job = asyncio.run(ingestion.PgIntake(pool).get(str(uuid.uuid4())))
    assert (job.status, job.view()["source_format"]) == ("published" if completed else "accepted", "pdf")
    converted = ["WARN:CONVERT_IMAGE:2:p3-4"] if completed else []  # 판이 생긴 뒤에만. 꼴이 다른 것은 버림
    assert job.warnings == (["WARN:UNKNOWN_KEY:redacted"] if has_warnings else []) + converted
    assert all(("i.warnings AS warnings" if has_warnings else "NULL::text[] AS warnings") in call.args[0]
               for call in pool.fetchrow.await_args_list)


def test_new_version_of_an_existing_document(app):
    assert upload(app, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202


# --- 입력 검사(422) ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw, expect", [
    ({"name": "a.xlsx"}, ["DATA:INVALID_VALUE:file"]),
    ({"name": "a.docx"}, ["DATA:CONVERT_FORMAT_MISMATCH"]),
    ({"text": "머리말 없음".encode("cp949")}, ["DATA:INVALID_VALUE:file"]),
    ({"mode": "replace"}, ["DATA:INVALID_VALUE:mode"]),
    ({"mode": "new_version"}, ["DATA:MISSING_FIELD:doc_id"]),
    ({"mode": "new_version", "doc_id": "IT-FIN-001"}, ["DATA:INVALID_VALUE:doc_id"]),  # 고른 문서 ≠ 머리말
    ({"title": "다른 제목"}, ["DATA:INVALID_VALUE:title"]),  # 머리말이 있는데 화면 입력
    ({"text": DOC.replace("dept_owner: FIN", "dept_owner: OLD")}, ["DATA:UNKNOWN_DEPT"]),  # 폐지 부서
    ({"text": DOC.replace('title: "지출결의서 작성 매뉴얼"\n', "")}, ["DATA:MISSING_FIELD:title"]),
    ({"text": DOC.replace('title: "지출결의서 작성 매뉴얼"', 'title: "   "')}, ["DATA:INVALID_VALUE:title"]),
    ({"text": DOC.replace('title: "지출결의서 작성 매뉴얼"', 'title: " \t "')}, ["DATA:INVALID_VALUE:title"]),
    ({"text": DOC.replace('title: "지출결의서 작성 매뉴얼"', 'title: "\u3000"')}, ["DATA:INVALID_VALUE:title"]),
    ({"text": "본문\n", **FORM, "title": "   "}, ["DATA:MISSING_FIELD:title"]),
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
    assert upload(app, DOC + "가" * DEFAULTS["request_limits"].upload_max_bytes).status_code == 413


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
    # 역할·유형 거부만 감사 acl_denied(16차 2절 #1), 다른 업로드 거부와 같은 모양. 로그인 · 승인 전은 권한 거부가 아님
    denied = [{"via": "upload", "doc_id": "IT-FIN-008", "mode": "new", "http_status": 403, "reason": "role_required",
               "actor_role": ctx.role.lower(), "trace_id": res.json()["error"]["trace_id"]}] if code == "ROLE_REQUIRED" else []
    assert app.state.intake.denied == denied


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
                                  "text": DOC.replace("dept_owner: FIN", "dept_owner: HR")}, 422),
    (who(), {"mode": "new_version", "doc_id": "IT-FIN-008",                    # 관리자도 새 판으로 소관 부서를 못 바꿈(15차 2절 3번)
             "text": DOC.replace("dept_owner: FIN", "dept_owner: HR")}, 422),
    (who(), {"mode": "new_version", "doc_id": "IT-LGL-001",                    # 관리자도 열람 부서 밖 A급 문서의 새 판은 404(16차 4절 #2)
             "text": DOC.replace("IT-FIN-008", "IT-LGL-001").replace("dept_owner: FIN", "dept_owner: LGL").replace(
                 "allowed_depts: [FIN]", "allowed_depts: [LGL]")}, 404),
])
def test_access(app, ctx, kw, status):
    act_as(app, ctx)
    res = upload(app, **kw)
    assert res.status_code == status, res.text
    if status == 422:  # 문구는 입구 규칙(ACL_CHANGED) 전과 같음
        assert issues(res) == ["DATA:DEPT_OWNER_CHANGED"]
        assert res.json()["error"]["message"] == "소관 부서를 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다."
    assert app.state.intake.jobs == {}  # 저장·접수 없음(Stubber 에 응답이 없어 불렀으면 500)
    # 올리기의 403 · 문서에 대한 404 만 감사 acl_denied(16차 2절 #1 · 4절 #2)
    doc_id = (kw.get("text") or DOC).split("doc_id: ")[1].split("\n")[0]
    reason = "dept_forbidden" if status == 403 or doc_id == "IT-HR-002" else "grade_a_denied" if doc_id == "IT-LGL-001" else "not_found"
    expect = [{"via": "upload", "doc_id": doc_id, "mode": kw.get("mode", "new"), "http_status": status,
               "reason": reason, "actor_role": ctx.role.lower(), "trace_id": res.json()["error"]["trace_id"]}]
    assert app.state.intake.denied == (expect if status in (403, 404) else [])


def test_hidden_a_grade_and_other_missing_documents_return_the_same_404(app):
    shapes = []
    requests = [("ADMIN", "IT-LGL-001", "LGL", "grade_a_denied"),
                ("DEPT_MANAGER", "IT-LGL-001", "LGL", "grade_a_denied"),
                ("DEPT_MANAGER", "IT-HR-002", "HR", "dept_forbidden"),
                ("DEPT_MANAGER", "IT-HR-999", "HR", "not_found")]
    for role, doc_id, dept, reason in requests:
        act_as(app, who(role))
        text = DOC.replace("IT-FIN-008", doc_id).replace("dept_owner: FIN", f"dept_owner: {dept}")
        text = text.replace("allowed_depts: [FIN]", f"allowed_depts: [{dept}]")
        res = upload(app, text, mode="new_version", doc_id=doc_id, reason="시험용 업로드 사유")
        trace = res.json()["error"]["trace_id"]
        assert res.status_code == 404 and res.json()["error"]["code"] == "NOT_FOUND"
        shapes.append((res.content.replace(trace.encode(), b"trace"), dict(res.headers)))
        assert app.state.intake.denied[-1] == {
            "via": "upload", "doc_id": doc_id, "mode": "new_version", "http_status": 404,
            "reason": reason, "actor_role": role.lower(), "trace_id": trace,
        }
    assert shapes == [shapes[0]] * len(requests)
    assert len(app.state.intake.denied) == len(requests)
    assert not app.state.intake.jobs and not app.state.intake.reserved


def test_department_denial_before_id_assignment_has_no_audit_doc_id(app):
    act_as(app, who("DEPT_MANAGER", "HR"))
    fields = {key: value for key, value in FORM.items() if key != "doc_id"}
    res = upload(app, "시험 문서", **fields)
    assert res.status_code == 403
    assert app.state.intake.denied == [{
        "via": "upload", "doc_id": None, "mode": "new", "http_status": 403, "reason": "dept_forbidden",
        "actor_role": "dept_manager", "trace_id": res.json()["error"]["trace_id"],
    }]
    assert not app.state.intake.jobs and not app.state.intake.reserved


def test_admin_uploads_a_grade_new_version_when_own_dept_is_allowed(app):
    text = DOC.replace("IT-FIN-008", "IT-LGL-001").replace("dept_owner: FIN", "dept_owner: LGL").replace("allowed_depts: [FIN]", "allowed_depts: [LGL]")
    act_as(app, who(dept="LGL"))
    assert upload(app, text, mode="new_version", doc_id="IT-LGL-001", stored=[]).status_code == 202


@pytest.mark.parametrize("change, expect", [
    (("allowed_depts: [FIN]", "allowed_depts: [FIN, HR]"), ["DATA:ACL_CHANGED"]),
    (("allowed_depts: [FIN]", "allowed_depts: [FIN]\nsecurity_level: A"), ["DATA:ACL_CHANGED"]),
    (("dept_owner: FIN\nallowed_depts: [FIN]", "dept_owner: HR\nallowed_depts: [HR]"), ["DATA:DEPT_OWNER_CHANGED", "DATA:ACL_CHANGED"]),
])
def test_new_version_cannot_change_access_values(app, change, expect):
    """새 판의 열람 값이 문서의 지금 값과 다르면 422 DATA:ACL_CHANGED(관리자도, 16차 4절 #8). 열람 값은 관리 화면에서만 바꿈."""
    res = upload(app, DOC.replace(*change), mode="new_version", doc_id="IT-FIN-008")
    assert res.status_code == 422 and issues(res) == expect, res.text
    assert res.json()["error"]["message"] == ("열람 값을" if len(expect) == 1 else "소관 부서·열람 값을") + " 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다."
    assert app.state.intake.denied == []


def test_new_version_with_the_same_access_values_or_no_level_is_accepted(app):
    """같은 값(순서만 다름 · 같은 등급), 등급을 적지 않음(문서 값을 이어받음)은 받음."""
    assert upload(app, DOC.replace("allowed_depts: [FIN]", "allowed_depts: [FIN]\nsecurity_level: B"), mode="new_version",
                  doc_id="IT-FIN-008", stored=[]).status_code == 202


def test_a_closed_department_is_refused_only_where_it_is_added(app):
    """끈 부서: 새 문서의 열람 부서로는 못 적고, 이미 든 문서의 새 판은 받음(서비스 기획서 v2.0 136줄)."""
    text = DOC.replace("allowed_depts: [FIN]", "allowed_depts: [FIN, OLD]")
    res = upload(app, text.replace("IT-FIN-008", "IT-FIN-010"))
    assert res.status_code == 422 and issues(res) == ["DATA:UNKNOWN_DEPT"], res.text
    assert upload(app, text, mode="new_version", doc_id="IT-FIN-008").status_code == 422

    async def lookup(doc_id):
        return DocInfo("FIN", ("FIN", "OLD"), "B")
    app.state.lookup_doc = lookup
    assert upload(app, text, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202


def test_dept_manager_uploads_own_department(app):
    act_as(app, who("DEPT_MANAGER", "FIN"))
    assert upload(app, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[]).status_code == 202


# --- 진행 상태 -------------------------------------------------------------------------------------------------

def add_job(app, uploader=1, status="accepted") -> Job:
    job = Job(str(uuid.uuid4()), str(uuid.UUID(int=uploader)), "IT-FIN-008", "IT-FIN-008.md", "ver-1", "ab", status=status)
    app.state.intake.jobs[job.job_id] = job
    return job


@pytest.mark.parametrize("dept, doc_id, uploader, shown", [
    ("FIN", "IT-FIN-008", 1, "사유"), ("HR", "IT-FIN-008", 1, None), ("FIN", "IT-LGL-001", 1, None),
    ("FIN", "IT-FIN-999", 1, None), ("FIN", "IT-FIN-008", 2, None)])
def test_reject_reason_needs_the_uploader_and_a_document_seen_now(app, dept, doc_id, uploader, shown):
    """부서를 옮김 · 소속 밖 A급이 됨 · 문서를 못 찾음 · 남의 작업(시스템 관리자)이면 사유만 빔(22차 3-1)."""
    job = add_job(app, uploader=uploader, status="rejected")
    job.doc_id, job.reject_reason = doc_id, "사유"
    act_as(app, who("ADMIN" if uploader == 2 else "DEPT_MANAGER", dept))
    body = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert (body["status"], body["reject_reason"]) == ("rejected", shown)


@pytest.mark.parametrize("status", ["accepted", "processing", "published", "pending_review", "rejected", "skipped", "failed"])
def test_status_shows_only_contract_fields(app, status):
    """진행 상태 7가지(약속서 03E 4절)가 모두 응답 모델(JobView)을 지나 200 으로 나감(값 목록 밖이면 500)."""
    job = add_job(app, status=status)
    body = request(app, "GET", f"{URL}/{job.job_id}").json()
    assert body["status"] == status and body["job_id"] == job.job_id
    assert not {"uploader", "object_uri", "object_version", "sha256", "intake_id"} & set(body)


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
    job.warnings = ["WARN:UNKNOWN_KEY:redacted", "WARN:PII_IN_REASON:phone_number"]
    initial = request(app, "GET", f"{URL}/{job.job_id}").json()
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
    assert events[0] == initial
    assert all(e["warnings"] == job.warnings for e in events)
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


def test_source_org_is_limited_to_the_column_width(app):
    """넘으면 접수한 뒤 워커가 DB 에 넣다 실패하므로 입구에서 알림."""
    text = DOC.replace("IT-FIN-008", "IT-FIN-010")
    for length, status in ((128, 202), (129, 422)):
        res = upload(app, text.replace("---\n# 지출", f"source_org: {'가' * length}\n---\n# 지출"), stored=[])
        assert res.status_code == status, res.text
    assert issues(res) == ["DATA:INVALID_VALUE:source_org"]


# --- 머리말 글 값의 개인정보(15차 1절 2번) ---------------------------------------------------------------------

@pytest.mark.parametrize("line, code", [
    ('title: "지출결의서 900101-1234567 매뉴얼"', "DATA:PII_IN_HEADER:title:resident_registration_number"),
    ('source_org: "계좌 110-123-456789"', "DATA:PII_IN_HEADER:source_org:account_number"),
    ('source_url: "https://example.test/a?no=900101-1234567"', "DATA:PII_IN_HEADER:source_url:resident_registration_number"),
    ('glossary_terms: [지출결의, 4111-1111-1111-1111]', "DATA:PII_IN_HEADER:glossary_terms:card_number"),
])
def test_header_pii_blocks_upload(app, line, code):
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010").replace("---\n# 지출", f"{line}\n---\n# 지출"))
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_FAILED"), res.text
    assert code in issues(res) and app.state.intake.jobs == {}


@pytest.mark.parametrize("line", ['title: "홍길동 과장 연봉 5,200만 원 조정 통보"', 'title: "홍길동 연봉 52,000,000원"', 'chapter_name: "성명: 홍길동 연봉: 52,000,000원"', 'glossary_terms: [지출결의, 홍길동 과장 급여 350만원]'])
def test_a_persons_pay_in_the_header_is_refused_whatever_the_setting_says(app, line):
    """머리말은 가릴 수 없고 특정 사람의 급여는 어느 문서에도 남으면 안 됨(2026-12-27 사용자). 기준의 금액은 받음."""
    key = line.partition(":")[0]
    header = "".join(row + "\n" for row in DOC.replace("IT-FIN-008", "IT-FIN-010").split("---\n")[1].splitlines() if not row.startswith(key + ":"))
    text = f"---\n{header}{{}}\n---\n# 지출\n본문.\n"
    res = upload(app, text.format(line))
    assert (res.status_code, issues(res), app.state.intake.jobs) == (400, [f"DATA:PII_IN_HEADER:{key}:salary"], {}), res.text
    assert res.json()["error"]["message"] == "머리말 글 값에 주민·외국인등록·여권·운전면허·카드·계좌번호·급여가 있습니다." and "길동" not in res.text
    assert upload(app, text.format('title: "과장급 연봉 5,200만 원 기준표"'), stored=[]).status_code == 202


def test_header_phone_only_warns(app):
    text = DOC.replace("IT-FIN-008", "IT-FIN-010").replace('title: "지출결의서 작성 매뉴얼"', 'title: "재무팀 010-1234-5678 안내"')
    res = upload(app, text, stored=[])
    assert res.status_code == 202, res.text
    assert "WARN:PII_IN_HEADER:title:phone_number" in res.json()["warnings"]


def test_source_url_phone_only_warns(app):
    res = upload(app, "본문\n", stored=[], **FORM, source_url="https://example.test/tel/010-1234-5678")
    assert res.status_code == 202 and "WARN:PII_IN_HEADER:source_url:phone_number" in res.json()["warnings"], res.text


@pytest.mark.parametrize("url", [
    "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=265959&efYd=20250223#0000",
    "https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq=2100000248758",
    "https://www.law.go.kr/LSW/flDownload.do?flSeq=1234567890123456",
    "https://www.law.go.kr/법령/근로기준법/(20520,20241022)",
    "https://www.moel.go.kr/policy/policydata/view.do?bbs_seq=20240100123",
    "https://www.moel.go.kr/common/downloadFile.do?file_seq=21240100456&bbs_seq=20240100123&bbs_id=29",
])
def test_public_source_urls_are_not_taken_for_personal_data(app, url):
    res = upload(app, "본문\n", stored=[], **FORM, source_url=url)
    assert res.status_code == 202 and res.json()["warnings"] == [], res.text


@pytest.mark.parametrize("reason, code", [
    ("주민번호 900101-1234567 정정", "DATA:PII_IN_REASON:resident_registration_number"),
    ("환급 계좌 110-123-456789", "DATA:PII_IN_REASON:account_number"),
    ("카드 4111-1111-1111-1111 분실", "DATA:PII_IN_REASON:card_number"),
])
def test_reason_pii_blocks_upload_before_anything_is_stored(app, reason, code):
    """업로드 사유의 치명 개인정보는 400(16차 2절 #7): 감사 · 저장 · 접수에 닿기 전에 막음."""
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), reason=reason)
    assert (res.status_code, issues(res)) == (400, [code]), res.text
    assert res.json()["error"]["message"].startswith("업로드 사유에") and app.state.intake.jobs == {}


def test_reason_phone_and_salary_are_masked_in_the_audit_and_warned(app):
    seen = []

    class Spy(MemoryIntake):
        async def record_intake(self, job, *, source_type, detail, ip):
            seen.append(detail)
            await super().record_intake(job, source_type=source_type, detail=detail, ip=ip)
    app.state.intake = Spy()
    res = upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[], reason="담당 010-1234-5678 연락. 홍길동 과장 급여 3,500,000원 조정")
    assert res.status_code == 202, res.text
    assert {"WARN:PII_IN_REASON:phone_number", "WARN:PII_IN_REASON:salary"} <= set(res.json()["warnings"])
    assert "010-1234-5678" not in seen[0]["reason"] and "[연락처]" in seen[0]["reason"] and "[급여]" in seen[0]["reason"]


def test_body_pii_is_not_checked_at_the_gate(app):
    """본문은 워커가 가림(입구에서 막지 않음)."""
    text = DOC.replace("IT-FIN-008", "IT-FIN-010").replace("본문.", "주민번호 900101-1234567")
    assert upload(app, text, stored=[]).status_code == 202


# --- 접수 기록에 넘기는 값(PgIntake 가 큐 · doc_upload 에 씀) --------------------------------------------------

def test_intake_gets_source_type_and_audit_detail(app):
    seen = []

    class Capture(MemoryIntake):
        async def record_intake(self, job, *, source_type, detail, ip):
            seen.append((source_type, detail, ip))
            await super().record_intake(job, source_type=source_type, detail=detail, ip=ip)
    app.state.intake = Capture()
    text = DOC.replace("IT-FIN-008", "IT-FIN-010").replace("official_policy", "benchmark_reference")
    res = upload(app, text, stored=[], reason="분기 개정")
    assert res.status_code == 202, res.text
    source_type, detail, _ = seen[0]
    assert source_type == "benchmark"  # benchmark_reference → benchmark(15차 2절 5번)
    assert detail["intake_id"] == app.state.intake.jobs[res.json()["job_id"]].intake_id and detail["doc_id"] == "IT-FIN-010"
    assert detail["object_key"] == "IT-FIN-010.md" and detail["reason"] == "분기 개정"
    assert detail["trace_id"].startswith("adm-") and detail["mode"] == "new"


def test_reason_is_cut_to_200_chars_in_audit(app):
    seen = []

    class Capture(MemoryIntake):
        async def record_intake(self, job, *, source_type, detail, ip):
            seen.append(detail)
            await super().record_intake(job, source_type=source_type, detail=detail, ip=ip)
    app.state.intake = Capture()
    assert upload(app, DOC.replace("IT-FIN-008", "IT-FIN-010"), stored=[], reason="가" * 300).status_code == 202
    assert seen[0]["reason"] == "가" * 200



# --- 앱 시작 ------------------------------------------------------------------------------------------------------

def test_pipeline_does_not_start_without_the_tokenizer(monkeypatch, tmp_path):
    """계약 3.4: 토크나이저가 없으면(경로 없음·빈 값·없는 파일) 900자 추정으로 대신하지 않고 DB 에 붙기 전에 멈춤. 있으면 DB 연결로 넘어감."""
    import asyncio

    from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256

    from rag_pipeline import main as pipeline_main

    pools = []

    async def create_pool(dsn, **kw):
        pools.append(dsn)
        raise ConnectionError("pool")  # 시작이 여기까지 왔다는 표시(진짜 DB 없이)

    async def start():
        async with pipeline_main.app.router.lifespan_context(pipeline_main.app):
            pass

    monkeypatch.setattr(pipeline_main.asyncpg, "create_pool", create_pool)
    for k, v in {"DATABASE_URL": "postgresql://unused/x", "RAW_BUCKET": "raw"}.items():
        monkeypatch.setenv(k, v)
    for value in (None, "", str(tmp_path / "없음.json")):
        monkeypatch.delenv("EMBED_TOKENIZER_PATH", raising=False) if value is None else monkeypatch.setenv("EMBED_TOKENIZER_PATH", value)
        with pytest.raises(FileNotFoundError, match="EMBED_TOKENIZER_PATH"):
            asyncio.run(start())
    assert pools == []
    monkeypatch.setenv("EMBED_TOKENIZER_PATH", tiny_tokenizer_path())
    with pytest.raises(ValueError, match="EMBED_TOKENIZER_SHA256"):  # 파일은 있는데 판이 다름(기본 기대값은 실제 KURE-v3 판)
        asyncio.run(start())
    monkeypatch.setenv("EMBED_TOKENIZER_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="EMBED_TOKENIZER_SHA256"):
        asyncio.run(start())
    assert pools == []
    monkeypatch.setenv("EMBED_TOKENIZER_SHA256", tiny_tokenizer_sha256())
    with pytest.raises(ConnectionError, match="pool"):
        asyncio.run(start())
    assert pools == ["postgresql://unused/x"]


def test_a_header_read_error_after_the_form_is_applied_is_422_not_500(app, monkeypatch):
    """머리말을 쓰거나 고친 뒤 다시 읽다 ValueError 가 나도(지금은 닿는 입력이 없지만) 500 이 아니라 `DATA:FRONTMATTER_PARSE` 422."""
    def broken(text):
        raise ValueError("x")
    monkeypatch.setattr(source_header, "parse_source", broken)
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
    monkeypatch.setenv("RAW_BUCKET", "raw")
    from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256  # 시작은 토크나이저 확인 뒤에 DB 에 붙음(실제 판 없이)
    monkeypatch.setenv("EMBED_TOKENIZER_PATH", tiny_tokenizer_path())
    monkeypatch.setenv("EMBED_TOKENIZER_SHA256", tiny_tokenizer_sha256())

    async def start():
        async with main.lifespan(FastAPI()):
            pass
    with pytest.raises(RuntimeError, match="여기서 멈춤"):
        asyncio.run(start())
    assert seen["server_settings"]["timezone"] == "Asia/Seoul"


def test_sync_quarter_is_korean_time_year_and_quarter():
    """접수 기록의 sync_quarter 는 한국 시각 기준(16차 3절 #7). UTC 3월 31일 밤은 한국 4월 1일."""
    assert [ingestion.quarter(datetime(*d, tzinfo=UTC)) for d in [(2026, 1, 1, 0), (2026, 3, 31, 14, 59), (2026, 3, 31, 15, 0),
                                                                    (2026, 12, 31, 14, 59), (2026, 12, 31, 15, 0)]] == [
        "2026-Q1", "2026-Q1", "2026-Q2", "2026-Q4", "2027-Q1"]


@pytest.mark.parametrize("exc", [asyncpg.SerializationError("x"), asyncpg.DeadlockDetectedError("x"), asyncpg.InterfaceError("x"),
                                 ConnectionResetError()])
def test_confirm_that_keeps_failing_transiently_is_503_after_the_retries(monkeypatch, exc):
    """접수 확정의 일시 오류: 같은 요청 안에서 다시 쓰고(§3.2), 그래도 실패하면 503(SERVICE_UNAVAILABLE). 500 이 아님."""
    import asyncio
    calls = []

    async def fail(*_):
        calls.append(1)
        raise exc
    monkeypatch.setattr(intake_store, "RETRY_DELAYS_S", (0, 0, 0))
    intake = ingestion.PgIntake(None)
    monkeypatch.setattr(intake, "finalize_intake", fail)
    job = Job(str(uuid.uuid4()), str(uuid.UUID(int=1)), "IT-FIN-010", "s3://raw/IT-FIN-010.md", "ver-1", "ab", str(uuid.uuid4()))
    with pytest.raises(ingestion.ApiError) as e:
        asyncio.run(intake.record_intake(job, source_type="official_policy", detail={}, ip=None))
    assert (e.value.http_status, e.value.code, len(calls)) == (503, "SERVICE_UNAVAILABLE", 4)


def test_employee_ojt_upload_sets_requires_review_and_can_poll_status_and_sse(app):
    act_as(app, who("EMPLOYEE", "FIN"))
    ojt_doc = (
        '---\ndoc_id: IT-FIN-091\ntitle: "재무 온보딩 가이드"\ndoc_type: ojt_guide\nsource_tier: 1\n'
        'knowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [ALL_EMP]\nsecurity_level: C\n'
        'effective_from: "2026-12-10"\n---\n# 재무 온보딩\n\n## 제1조\n본문입니다.\n'
    )
    res = upload(app, ojt_doc, stored=[])
    assert res.status_code == 202, res.text
    job_id = res.json()["job_id"]
    assert app.state.intake.reservations[job_id].requires_review is True
    assert app.state.intake.jobs[job_id].requires_review is True
    assert "requires_review" not in app.state.intake.jobs[job_id].view()
    status_res = request(app, "GET", f"{URL}/{job_id}")
    assert status_res.status_code == 200 and status_res.json()["job_id"] == job_id


def test_new_version_blocks_official_policy_downgrade_and_pre_lookup_mode_guard(app):

    from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

    # P1-2: EMPLOYEE downgrading official_policy IT-FIN-008 -> ojt_guide is blocked with 403
    act_as(app, who("EMPLOYEE", "FIN"))
    downgrade = (
        '---\ndoc_id: IT-FIN-008\ntitle: "변조 가이드"\ndoc_type: ojt_guide\nsource_tier: 1\n'
        'knowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [FIN]\nsecurity_level: B\n'
        'effective_from: "2026-12-10"\n---\n# 변조\n\n## 제1조\n본문.\n'
    )
    res = upload(app, downgrade, mode="new_version", doc_id="IT-FIN-008")
    assert (res.status_code, res.json()["error"]["code"]) == (403, "ROLE_REQUIRED")

    # P1-2: allowed_modes=[new] blocks mode=new_version BEFORE calling lookup_doc
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["roles"]["EMPLOYEE"]["allowed_modes"] = ["new"]
    app.state.upload_review_policy = read_old(raw)
    lookup_calls = []

    async def spy_lookup(doc_id):
        lookup_calls.append(doc_id)
        return None

    app.state.lookup_doc = spy_lookup
    res2 = upload(app, downgrade, mode="new_version", doc_id="IT-FIN-008")
    assert (res2.status_code, res2.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
    assert lookup_calls == []


PREVIOUS = {"title": "지금 제목", "doc_type": "official_policy", "dept_owner": "FIN", "allowed_depts": ["FIN"], "source_tier": 1,
            "knowledge_pack": "ecommerce", "chapter_id": "ch03", "chapter_name": "정산", "source_org": '"가나" 협회',
            "source_url": "https://example.test/a", "step_prev": ["IT-FIN-001"], "step_next": ["IT-FIN-002", "IT-FIN-003"],
            "required_form_id": "STD-FIN-001"}


def with_previous(app, info=DocInfo("FIN", ("FIN",), "B")) -> list[tuple[str, str]]:
    """IT-FIN-008 의 조회 결과를 바꿔 끼움. (조회 이름, 문서 ID)를 담는 목록을 돌려줌."""
    calls = []

    async def lookup(asked):
        calls.append(("doc", asked))
        return info if asked == "IT-FIN-008" else None

    async def previous(asked):
        calls.append(("previous", asked))
        return PREVIOUS
    app.state.lookup_doc, app.state.lookup_previous = lookup, previous
    return calls


def test_the_same_values_as_json_make_the_same_header(app):
    """발행 전 점검은 폼이 아니라 JSON 값으로 같은 함수를 부름: 정수 · 목록 · null 그대로."""
    assert upload(app, "본문\n", stored=[], **FORM, chapter_name="").status_code == 202
    values = {**FORM, "source_tier": 1, "allowed_depts": ["FIN", "HR"], "chapter_name": None}
    text, _ = source_header.with_header("본문\n", values)
    assert text == app.state.original_store.raw_bytes("IT-FIN-009").decode()


def test_new_document_without_a_pack_takes_the_pack_the_company_turned_on(app):
    act_as(app, who().model_copy(update={"active_pack": "ecommerce"}))
    form, stored = {k: v for k, v in FORM.items() if k != "knowledge_pack"}, []
    res = upload(app, "본문\n", stored=stored, **form)
    assert res.status_code == 202, res.text
    assert parse_source(app.state.original_store.raw_bytes("IT-FIN-009").decode())[0]["knowledge_pack"] == "ecommerce"
    # 서버가 번호를 매기는 새 문서도 같고, 보낸 값은 그대로, 빈 글자는 지금처럼 빠진 값
    res = upload(app, "본문\n", stored=[], **{k: v for k, v in form.items() if k != "doc_id"})
    assert parse_source(app.state.original_store.raw_bytes(res.json()["doc_id"]).decode())[0]["knowledge_pack"] == "ecommerce"
    upload(app, "본문\n", stored=[], **{**FORM, "doc_id": "IT-FIN-020"})
    assert parse_source(app.state.original_store.raw_bytes("IT-FIN-020").decode())[0]["knowledge_pack"] == "it_service"
    assert issues(upload(app, "본문\n", **{**form, "doc_id": "IT-FIN-021"}, knowledge_pack="")) == ["DATA:MISSING_FIELD:knowledge_pack"]


def test_revision_keeps_unsent_values_of_the_previous_version(app):
    calls = with_previous(app)
    base = {"mode": "new_version", "doc_id": "IT-FIN-008", "effective_from": "2027-01-01"}

    def stored_meta(**form):
        stored = []
        res = upload(app, "본문\n", stored=stored, **base, **form)
        assert res.status_code == 202, res.text
        return parse_source(stored[0]["data"].decode())[0]
    kept = stored_meta()
    assert {k: kept[k] for k in PREVIOUS} == PREVIOUS and kept["effective_from"] == "2027-01-01"
    assert kept["effective_to"] == "" and "security_level" not in kept
    assert calls == [("doc", "IT-FIN-008"), ("previous", "IT-FIN-008")]  # 한 번씩만 조회
    # 보낸 값은 보낸 대로, 빈 글자는 비움. 나머지는 이음
    changed = stored_meta(title="새 제목", source_org="", source_url="", chapter_name="")
    assert (changed["title"], changed["source_org"], changed["source_url"]) == ("새 제목", "", "")
    assert changed["chapter_name"] == "공통·미분류" and changed["step_next"] == PREVIOUS["step_next"]
    # 필수 칸을 빈 글자로 보내면 지금처럼 422, 시행일은 잇지 않음
    for key in ("title", "doc_type", "dept_owner", "allowed_depts", "source_tier", "knowledge_pack"):
        assert issues(upload(app, "본문\n", **base, **{key: ""})) == [f"DATA:MISSING_FIELD:{key}"]
    assert issues(upload(app, "본문\n", mode="new_version", doc_id="IT-FIN-008")) == ["DATA:MISSING_FIELD:effective_from"]


def test_source_is_taken_from_the_form(app):
    url = "https://www.moel.go.kr/policy/view.do?bbs_seq=20240100123&x=a,b#top"
    assert upload(app, "본문\n", stored=[], **FORM, source_org="고용노동부", source_url=url).status_code == 202
    new = parse_source(app.state.original_store.raw_bytes("IT-FIN-009").decode())[0]
    assert (new["source_org"], new["source_url"]) == ("고용노동부", url)
    with_previous(app)
    revision = {"mode": "new_version", "doc_id": "IT-FIN-008", "effective_from": "2027-01-01"}
    assert upload(app, "본문\n", stored=[], **revision, source_org="다라 협회").status_code == 202
    revised = parse_source(app.state.original_store.raw_bytes("IT-FIN-008").decode())[0]
    assert (revised["source_org"], revised["source_url"]) == ("다라 협회", PREVIOUS["source_url"])  # 보낸 것은 보낸 값, 안 보낸 것은 앞 판의 값
    for bad in ("javascript:alert(1)", "www.moel.go.kr", "ftp://example.test/a"):
        assert issues(upload(app, "본문\n", **revision, source_url=bad)) == ["DATA:INVALID_VALUE:source_url"]
    assert issues(upload(app, "본문\n", **revision, source_org="가" * 129)) == ["DATA:INVALID_VALUE:source_org"]
    assert upload(app, "본문\n", stored=[], **revision, source_org="가" * 128).status_code == 202
    for key, value in (("source_org", "고용노동부"), ("source_url", url)):  # 머리말이 있는 파일
        assert issues(upload(app, mode="new_version", doc_id="IT-FIN-008", **{key: value})) == [f"DATA:INVALID_VALUE:{key}"]


@pytest.mark.parametrize("text", ["본문\n", DOC])
def test_values_of_cells_not_taken_from_the_form_are_refused_not_dropped(app, text):
    with_previous(app)
    form = {"mode": "new_version", "doc_id": "IT-FIN-008"} | ({} if text == DOC else {"effective_from": "2027-01-01"})
    for key in ("step_prev", "step_next", "required_form_id", "glossary_terms"):
        res = upload(app, text, **form, **{key: "IT-FIN-002"})
        assert res.status_code == 422 and issues(res) == [f"DATA:INVALID_VALUE:{key}"]
    # 빈 글자는 연결을 비움(머리말이 있는 파일에서는 아무 일도 없음)
    assert upload(app, text, stored=[], **form, step_next="", step_prev=" ", glossary_terms="").status_code == 202
    meta = parse_source(app.state.original_store.raw_bytes("IT-FIN-008").decode())[0]
    assert meta["step_next"] == [] and meta.get("required_form_id") == (None if text == DOC else "STD-FIN-001")


def test_access_values_come_from_the_document_not_the_header():
    document = {"doc_id": "D-1", "title": "제목", "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "base",
                "dept_owner": "HR", "allowed_depts": ["HR", "FIN"]}
    raw = "---\ndoc_id: D-1\ndept_owner: FIN\nallowed_depts: [FIN]\n---\n본문"
    for published in (True, False):
        kept = source_header.kept_values(document, raw, published=published)
        assert (kept["dept_owner"], kept["allowed_depts"]) == ("HR", ["HR", "FIN"])


def test_kept_links_written_as_numbers_are_kept_as_text(app):
    """DB 를 직접 고친 판처럼 연결 목록에 숫자가 있어도 500 이 아니라 글로 이음."""
    document = {"doc_id": "IT-FIN-008", "dept_owner": "FIN", "allowed_depts": ["FIN"], **{k: PREVIOUS[k] for k in (
        "title", "doc_type", "source_tier", "knowledge_pack")}}
    raw = "---\ndoc_id: IT-FIN-008\nstep_prev: [123, IT-FIN-001]\n---\n본문"
    kept = source_header.kept_values(document, raw, published=True)
    text, _ = source_header.with_header("본문\n", {"doc_id": "IT-FIN-008"}, fallback=kept)
    assert parse_source(text)[0]["step_prev"] == ["123", "IT-FIN-001"]


def test_file_with_header_takes_nothing_from_the_previous_version(app):
    calls = with_previous(app)
    assert upload(app, mode="new_version", doc_id="IT-FIN-008", stored=[]).status_code == 202
    assert app.state.original_store.raw_bytes("IT-FIN-008") == DOC.encode() and calls == [("doc", "IT-FIN-008")]


@pytest.mark.parametrize("role, dept, level", [("DEPT_MANAGER", "HR", "B"), ("EMPLOYEE", "LGL", "A"), ("ADMIN", "LGL", "A")])
def test_unsent_values_do_not_reveal_a_hidden_document(app, role, dept, level):
    """볼 수 없는 문서와 없는 문서는 칸을 빼고 올려도 상태 · 본문 · 감사 · 하는 조회가 같음(앞 판은 읽지 않음)."""
    act_as(app, who(role, "FIN"))
    seen = []
    for info in (DocInfo(dept, (dept,), level), None):
        calls = with_previous(app, info)
        res = upload(app, "본문\n", mode="new_version", doc_id="IT-FIN-008", effective_from="2027-01-01")
        body = res.json()
        body["error"].pop("trace_id")
        seen.append((res.status_code, body))
        assert calls == [("doc", "IT-FIN-008")]
    assert seen[0] == seen[1] and seen[0][0] == 422 and app.state.intake.denied == []
    assert seen[0][1]["error"]["issues"] == [f"DATA:MISSING_FIELD:{k}" for k in
                                             ("title", "doc_type", "knowledge_pack", "dept_owner", "allowed_depts", "source_tier")]


def test_revision_without_header_looks_up_only_allowed_modes_and_real_ids(app):
    from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

    calls = with_previous(app)
    assert issues(upload(app, "본문\n", mode="new_version", doc_id="it fin\x00", **{k: v for k, v in FORM.items() if k != "doc_id"})) == [
        "DATA:INVALID_VALUE:doc_id"]
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    raw["upload"]["roles"]["EMPLOYEE"]["allowed_modes"] = ["new"]
    app.state.upload_review_policy = read_old(raw)
    act_as(app, who("EMPLOYEE", "FIN"))
    assert upload(app, "본문\n", mode="new_version", **{**FORM, "doc_id": "IT-FIN-008"}).status_code == 403
    assert calls == []


def test_dept_manager_pending_review_conflict_returns_409_without_acl_denied(app):
    async def lookup_pending(doc_id):
        if doc_id == "IT-FIN-008":
            return DocInfo("FIN", ("FIN",), "B", "official_policy", has_pending_review=True)
        return None

    app.state.lookup_doc = lookup_pending
    act_as(app, who("DEPT_MANAGER", "FIN"))
    res = upload(app, DOC, mode="new_version", doc_id="IT-FIN-008")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CONFLICT")
    assert app.state.intake.denied == []

    act_as(app, who("ADMIN", "COMMON"))  # 기본값에서는 시스템 관리자의 것도 검수라 같이 막힘
    assert upload(app, DOC, mode="new_version", doc_id="IT-FIN-008").status_code == 409

    # Immediate publish (requires_review=False) still allowed per boundary contract 4.3
    act_as(app, who("COMPANY_ADMIN", "COMMON"))
    res_admin = upload(app, DOC, mode="new_version", doc_id="IT-FIN-008", stored=[])
    assert res_admin.status_code == 202, res_admin.text
    assert app.state.intake.jobs[res_admin.json()["job_id"]].requires_review is False


def test_an_employee_revising_a_grade_a_document_of_the_own_department_gets_the_404_of_a_missing_one(app):
    """사원은 자기 부서 A급도 못 봄(서비스 기획서 v2.0 46줄). 403 이면 그 문서가 있다는 것이 드러남. 감사에는 까닭이 남음."""
    async def lookup_grade_a(doc_id):
        if doc_id == "IT-FIN-098":
            return DocInfo("FIN", ("FIN",), "A", "ojt_guide", has_pending_review=False)
        return None

    app.state.lookup_doc = lookup_grade_a
    act_as(app, who("EMPLOYEE", "FIN"))
    rev_b = (
        '---\ndoc_id: IT-FIN-098\ntitle: "등급 변경 시도"\ndoc_type: ojt_guide\nsource_tier: 1\n'
        'knowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [FIN]\nsecurity_level: B\n'
        'effective_from: "2026-12-10"\n---\n# 등급 변경\n\n## 제1조\n본문.\n'
    )
    res = upload(app, rev_b, mode="new_version", doc_id="IT-FIN-098")
    missing = upload(app, rev_b.replace("098", "097"), mode="new_version", doc_id="IT-FIN-097")
    for answer in (res, missing):
        assert (answer.status_code, answer.json()["error"]["code"], answer.json()["error"]["message"]) == (404, "NOT_FOUND", "없는 문서입니다.")
    assert [(d["doc_id"], d["reason"]) for d in app.state.intake.denied[-2:]] == [("IT-FIN-098", "grade_a_denied"), ("IT-FIN-097", "not_found")]


# --- 접수 범위(#161 리뷰) ------------------------------------------------------------------------------------

@pytest.mark.parametrize("actor, text, mode, doc_id, scope", [
    # 새 문서: 등급을 적지 않으면 허용 부서로 추론한 등급
    (("ADMIN", "FIN"), DOC.replace("IT-FIN-008", "IT-FIN-010").replace("allowed_depts: [FIN]", "allowed_depts: [FIN, HR]"),
     "new", None, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}),
    # 새 판 · 등급 생략: 머리말로는 알 수 없는 그때 문서 등급(A)
    (("ADMIN", "LGL"), DOC.replace("IT-FIN-008", "IT-LGL-001").replace("FIN", "LGL"), "new_version", "IT-LGL-001",
     {"security_level": "A", "allowed_depts": ["LGL"]}),
    # 새 판 · 등급을 적음
    (("ADMIN", "HR"), DOC.replace("IT-FIN-008", "IT-HR-001").replace("dept_owner: FIN\nallowed_depts: [FIN]",
                                                                      "dept_owner: HR\nallowed_depts: [ALL_EMP]\nsecurity_level: C"),
     "new_version", "IT-HR-001", {"security_level": "C", "allowed_depts": ["ALL_EMP"]}),
])
def test_reservation_carries_the_scope_fixed_at_intake(app, actor, text, mode, doc_id, scope):
    act_as(app, who(*actor))
    res = upload(app, text, mode=mode, stored=[], **({"doc_id": doc_id} if doc_id else {}))
    assert res.status_code == 202, res.text
    kept = app.state.intake.reservations[res.json()["job_id"]]
    accepted = kept.accepted_scope
    assert kept.uploader_view == default_reader(who(*actor)).reads  # 워커가 다시 묻지 않게, 올린 사람이 볼 수 있던 범위도
    assert accepted == scope and type(accepted["allowed_depts"]) is list  # 튜플이면 승인 판정이 늘 거짓


def test_a_department_opened_for_a_while_is_in_the_view_kept_for_the_worker(app):
    act_as(app, who("ADMIN", "FIN").model_copy(update={"granted_depts": ["SLS"]}))
    res = upload(app, DOC, mode="new_version", doc_id="IT-FIN-008", stored=[])
    assert res.status_code == 202, res.text
    assert app.state.intake.reservations[res.json()["job_id"]].uploader_view.lent == ("SLS",)


@pytest.mark.parametrize("doc, scope, widened", [
    (None, {"security_level": "B", "allowed_depts": ["FIN"]}, False),  # 문서 없음
    ({"security_level": "B", "allowed_depts": ["FIN", "HR"]}, None, False),  # 배포 전 작업(범위 없음)
    ({"security_level": "B", "allowed_depts": ["FIN"]}, {"security_level": "B", "allowed_depts": ["FIN"]}, False),
    ({"security_level": "B", "allowed_depts": ["FIN", "HR"]}, {"security_level": "B", "allowed_depts": ["HR", "FIN"]}, False),
    ({"security_level": "B", "allowed_depts": ["FIN"]}, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}, False),
    ({"security_level": "A", "allowed_depts": ["FIN"]}, {"security_level": "B", "allowed_depts": ["FIN"]}, False),
    ({"security_level": "B", "allowed_depts": ["FIN", "HR"]}, {"security_level": "B", "allowed_depts": ["FIN"]}, True),
    ({"security_level": "B", "allowed_depts": ["FIN"]}, {"security_level": "A", "allowed_depts": ["FIN"]}, True),
    ({"security_level": "C", "allowed_depts": ["ALL_EMP"]}, {"security_level": "B", "allowed_depts": ["FIN"]}, True),
])
def test_worker_stops_only_when_document_scope_is_wider_than_intake(doc, scope, widened):
    from rag_pipeline.worker import _widened_since_intake

    assert _widened_since_intake(doc, scope) is widened


@pytest.mark.parametrize("account, status", [("ACTIVE", 503), ("PENDING", 403)])
def test_an_upload_is_refused_before_the_file_is_read_while_the_original_store_is_down(app, account, status):
    """권한은 먼저 봄: 올릴 수 없는 사람에게는 저장소의 상태를 알리지 않음."""
    act_as(app, who(status=account))
    app.state.servers = SimpleNamespace(alive=lambda name: name != "original_store")
    read = []

    async def body():
        read.append(1)
        yield b"x"
    response = request(app, "POST", URL, content=body(), headers={"content-type": "multipart/form-data; boundary=x"})
    assert response.status_code == status and not read

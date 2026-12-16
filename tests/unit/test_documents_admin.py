"""문서 관리 API 단위 시험: 상태 판정 · 기한/배지 · 변경점 · 사유 개인정보 · 권한 가드 · 계약 검증."""
import asyncio
import unicodedata
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from openapi_check import check
from pydantic import ValidationError

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AclRollbackRequest,
    AclUpdateRequest,
    DiscoverableRequest,
    DocumentListQuery,
    ExtendRequest,
    OptionalReasonRequest,
    RejectVersionRequest,
    UnpublishRequest,
)
from rag_api.documents.admin import build_document, can_view_rejection, check_reason, diff_markdown
from rag_api.main import create_app
from rag_api.shared.config import Config
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.current_version import KST

TODAY = date(2026, 12, 9)
NOW_KST = datetime(2026, 12, 9, 10, 0, tzinfo=KST)
V1 = UUID("00000000-0000-4000-8000-000000000001")
V2 = UUID("00000000-0000-4000-8000-000000000002")
CFG = Config(database_url="postgresql://unused")


def _doc(**overrides):
    base = {
        "doc_id": "IT-FIN-001",
        "title": "지출결의서 기준",
        "doc_type": "official_policy",
        "dept_owner": "FIN",
        "security_level": "C",
        "allowed_depts": ["ALL_EMP"],
        "is_discoverable": False,
        "review_reason": None,
        "is_admin_review_needed": False,
        "last_verified_at": None,
        "current_version_id": V1,
        "is_abandoned": False,
        "abandoned_at": None,
        "updated_at": NOW_KST,
    }
    return base | overrides


def _ver(vid=V1, tag="v1.0", status="active", *, start=date(2026, 1, 1), end=None, created=None, head=""):
    return {
        "version_id": vid,
        "doc_id": "IT-FIN-001",
        "doc_version": tag,
        "version_status": status,
        "effective_from": start,
        "effective_to": end,
        "created_at": created or datetime(2026, 7, 1, 9, 0, tzinfo=KST),
        "pii_purged_at": None,
        "head": head,
        "content_hash": "a" * 64,
    }


def _ctx(*, principal="user", status="ACTIVE", role="ADMIN", dept="COMMON", extra=(), uid=UUID(int=1)):
    return AuthContext(
        principal_type=principal,
        user_id=uid if principal == "user" else None,
        status=status if principal == "user" else None,
        role=role if principal == "user" else None,
        dept_code=dept if principal == "user" else None,
        extra_depts=tuple(extra) if principal == "user" else (),
        active_pack="it_service",
        snapshot_at=datetime(2026, 12, 9, 1, 0, tzinfo=UTC),
    )


# --- 상태 판정 · verify_due_on · flags ------------------------------------------------------------------------


def test_build_document_states_including_expired_active_before_daily_job():
    # published
    d = build_document(_doc(current_version_id=V1), [_ver(V1, "v1.0", "active", end=TODAY)], TODAY, CFG)
    assert d.state == "published" and d.current is not None and d.flags.expiring is True

    # 기간 만료 직후(00:05 종료 처리 전 단일 active 판): current=None, state=unpublished
    expired = build_document(
        _doc(current_version_id=V1),
        [_ver(V1, "v1.0", "active", end=TODAY - timedelta(days=1))],
        TODAY,
        CFG,
    )
    assert expired.state == "unpublished" and expired.current is None
    assert expired.verify_due_on is None and expired.flags.expiring is False and expired.flags.unverified is False

    # review_new (새 문서가 검수 대기)
    head = "---\ndept_owner: HR\nreview_reason: low_confidence\n---\n"
    review_new = build_document(
        _doc(current_version_id=None, review_reason="low_confidence", is_admin_review_needed=True),
        [_ver(V1, "v1.0", "pending_review", head=head)],
        TODAY,
        CFG,
    )
    assert review_new.state == "review_new" and review_new.pending is not None
    assert review_new.pending.recommended_dept_owner == "HR" and review_new.pending.review_reason == "low_confidence"

    # draft (모든 판이 rejected, 버리지 않음)
    draft = build_document(_doc(current_version_id=None), [_ver(V1, "v1.0", "rejected")], TODAY, CFG)
    assert draft.state == "draft" and draft.current is None and draft.pending is None

    # abandoned
    abandoned = build_document(
        _doc(current_version_id=None, is_abandoned=True, abandoned_at=NOW_KST),
        [_ver(V1, "v1.0", "rejected")],
        TODAY,
        CFG,
    )
    assert abandoned.state == "abandoned" and abandoned.abandoned_at == NOW_KST

    # unpublished + pending (급히 내린 뒤 검수 대기 판이 있음)
    unpub_pending = build_document(
        _doc(current_version_id=None),
        [_ver(V2, "v1.1", "pending_review", head=head), _ver(V1, "v1.0", "archived", end=TODAY)],
        TODAY,
        CFG,
    )
    assert unpub_pending.state == "unpublished" and unpub_pending.current is None and unpub_pending.pending is not None


def test_verify_due_on_and_expiry_notice_days_boundaries():
    # 짧은 주기(6개월): created 2026-06-08 → due 2026-12-08 < 2026-12-09 → unverified=True
    stale_ver = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 8, 9, 0, tzinfo=KST))
    d_stale = build_document(_doc(), [stale_ver], TODAY, CFG)
    assert d_stale.verify_due_on == date(2026, 12, 8) and d_stale.flags.unverified is True

    # 같은 날(2026-12-09)은 unverified 아님
    due_today = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 9, 9, 0, tzinfo=KST))
    d_ok = build_document(_doc(), [due_today], TODAY, CFG)
    assert d_ok.verify_due_on == TODAY and d_ok.flags.unverified is False

    # 긴 주기(12개월): official_policy + ch01
    ch01_ver = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 1, 9, 0, tzinfo=KST), head="---\nchapter_id: ch01\n---\n")
    d_long = build_document(_doc(doc_type="official_policy"), [ch01_ver], TODAY, CFG)
    assert d_long.verify_due_on == date(2027, 6, 1) and d_long.flags.unverified is False
    # non-official_policy 는 ch01 이어도 짧은 주기
    d_tpl = build_document(_doc(doc_type="standard_template"), [ch01_ver], TODAY, CFG)
    assert d_tpl.verify_due_on == date(2026, 12, 1) and d_tpl.flags.unverified is True

    # expiry_notice_days 경계(기본 30일 vs 사용자 지정 7일)
    end_30 = _ver(V1, "v1.0", "active", end=TODAY + timedelta(days=30))
    end_31 = _ver(V1, "v1.0", "active", end=TODAY + timedelta(days=31))
    assert build_document(_doc(), [end_30], TODAY, CFG).flags.expiring is True
    assert build_document(_doc(), [end_31], TODAY, CFG).flags.expiring is False
    short_cfg = Config(database_url="postgresql://unused", expiry_notice_days=7)
    assert build_document(_doc(), [end_30], TODAY, short_cfg).flags.expiring is False
    assert build_document(_doc(), [_ver(V1, "v1.0", "active", end=TODAY + timedelta(days=7))], TODAY, short_cfg).flags.expiring is True


# --- 변경점(diff_markdown) ------------------------------------------------------------------------------------


def test_diff_markdown_new_doc_and_updates():
    new_hunks = diff_markdown(None, "# 제목\n첫 줄\n")
    assert [(h.op, h.text) for h in new_hunks] == [("insert", "# 제목\n첫 줄\n")]

    base = "# 기준\n정산은 30일 이내입니다.\n끝.\n"
    target = "# 기준\n정산은 20일 이내입니다.\n끝.\n"
    hunks = diff_markdown(base, target)
    assert [(h.op, h.text) for h in hunks] == [
        ("equal", "# 기준\n"),
        ("delete", "정산은 30일 이내입니다.\n"),
        ("insert", "정산은 20일 이내입니다.\n"),
        ("equal", "끝.\n"),
    ]


# --- 사유 개인정보 · 계약 입력 검증 ---------------------------------------------------------------------------


def test_check_reason_blocks_fatal_pii_and_masks_contact_salary():
    assert check_reason(None) == (None, [])
    assert check_reason("정상 사유") == ("정상 사유", [])

    masked, warnings = check_reason("담당자 010-1234-5678 확인")
    assert masked == "담당자 [연락처] 확인" and warnings == ["WARN:PII_IN_REASON"]

    masked_sal, warn_sal = check_reason("홍길동 과장 연봉 8,000만원 조정 반영")
    assert "[급여]" in masked_sal and warn_sal == ["WARN:PII_IN_REASON"]

    with pytest.raises(ApiError) as exc:
        check_reason("주민번호 900101-1234567 포함")
    assert exc.value.http_status == 400 and exc.value.code == "VALIDATION_FAILED"
    assert exc.value.extra["issues"] == ["DATA:PII_IN_REASON:resident_registration_number"]


def test_request_contracts_enforce_nfc_length_strict_types_and_forbid_extra():
    nfd_200 = unicodedata.normalize("NFD", "가" * 200)
    assert len(nfd_200) > 200
    assert RejectVersionRequest(reason=f"  {nfd_200}  ").reason == "가" * 200

    with pytest.raises(ValidationError):
        RejectVersionRequest(reason="   ")
    with pytest.raises(ValidationError):
        RejectVersionRequest(reason="가" * 201)
    with pytest.raises(ValidationError):
        RejectVersionRequest(reason="ok", unknown=1)
    with pytest.raises(ValidationError):
        OptionalReasonRequest(reason="")
    with pytest.raises(ValidationError):
        UnpublishRequest(reason="a\x00b")
    with pytest.raises(ValidationError):
        ExtendRequest(effective_to="2026-12-09T00:00:00")
    with pytest.raises(ValidationError):
        ExtendRequest(effective_to=1234567890)
    assert ExtendRequest(effective_to="2027-06-30").effective_to == date(2027, 6, 30)
    assert ExtendRequest(effective_to=None).effective_to is None
    with pytest.raises(ValidationError):
        DiscoverableRequest(is_discoverable="true")
    with pytest.raises(ValidationError):
        DiscoverableRequest(is_discoverable=1)
    assert DiscoverableRequest(is_discoverable=True).is_discoverable is True
    with pytest.raises(ValidationError):
        DocumentListQuery(view="all", unknown="x")
    with pytest.raises(ValidationError):
        AclUpdateRequest(extra_key="x")
    with pytest.raises(ValidationError):
        AclRollbackRequest(log_id="not-a-uuid")


# --- 22차 3-1 반려 이력 공개 범위 -----------------------------------------------------------------------------


def test_can_view_rejection_follows_visible_set():
    admin = _ctx(role="ADMIN", dept="COMMON")
    mgr = _ctx(role="DEPT_MANAGER", dept="HR", extra=("OPS",))
    for allowed in (["PUBLIC"], ["ALL_EMP"], ["HR"], ["FIN"]):
        assert can_view_rejection(admin, allowed) is True
    assert can_view_rejection(mgr, ["PUBLIC"]) is True
    assert can_view_rejection(mgr, ["ALL_EMP"]) is True
    assert can_view_rejection(mgr, ["HR"]) is True
    assert can_view_rejection(mgr, ["OPS"]) is True
    assert can_view_rejection(mgr, ["FIN"]) is False


# --- 12개 경로 인증 · 역할 · 입력 HTTP 계약(DB 없음) ----------------------------------------------------------


ROUTES_ALL = [
    ("GET", "/admin/v1/documents", None),
    ("GET", "/admin/v1/documents/IT-FIN-001", None),
    ("GET", f"/admin/v1/documents/IT-FIN-001/versions/{V1}/diff", None),
    ("POST", f"/admin/v1/documents/IT-FIN-001/versions/{V1}/reject", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/abandon", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/unpublish", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/extend", {"effective_to": "2027-06-30"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/expire", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/verify", None),
    ("PATCH", "/admin/v1/documents/IT-FIN-001/acl", {"dept_owner": "HR"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/acl/rollback", {"log_id": str(V1)}),
    ("PUT", "/admin/v1/documents/IT-FIN-001/discoverable", {"is_discoverable": True}),
]


@pytest.mark.parametrize("ctx_obj, expected_status, expected_code", [
    (_ctx(principal="anonymous"), 401, "UNAUTHENTICATED"),
    (_ctx(principal="system"), 401, "UNAUTHENTICATED"),
    (_ctx(status="PENDING", role="ADMIN"), 403, "ACCOUNT_PENDING"),
    (_ctx(status="REVISION_REQ", role="ADMIN"), 403, "ACCOUNT_PENDING"),
    (_ctx(status="REJECTED", role="ADMIN"), 403, "ACCOUNT_REJECTED"),
    (_ctx(role="EMPLOYEE", dept="FIN"), 403, "ROLE_REQUIRED"),
    (_ctx(role="NEW_HIRE", dept="FIN"), 403, "ROLE_REQUIRED"),
])
def test_all_12_routes_reject_unauthenticated_inactive_and_non_manager_roles(ctx_obj, expected_status, expected_code):
    app = create_app()
    app.dependency_overrides[get_auth_context] = lambda: ctx_obj

    async def go():
        async def conforms(res):
            await res.aread()
            check(app, res)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            event_hooks={"response": [conforms]},
        ) as client:
            for method, path, payload in ROUTES_ALL:
                res = await client.request(method, path, json=payload)
                assert (res.status_code, res.json()["error"]["code"]) == (expected_status, expected_code), (method, path)
                if expected_status == 401:
                    assert res.headers.get("www-authenticate") == "Bearer"

    asyncio.run(go())


def test_admin_only_routes_reject_dept_manager_and_missing_dept_code_returns_503():
    app = create_app()
    current = {"ctx": _ctx(role="DEPT_MANAGER", dept="FIN")}
    app.dependency_overrides[get_auth_context] = lambda: current["ctx"]

    async def go():
        async def conforms(res):
            await res.aread()
            check(app, res)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            event_hooks={"response": [conforms]},
        ) as client:
            for method, path, payload in (
                ("PATCH", "/admin/v1/documents/IT-FIN-001/acl", {"dept_owner": "HR"}),
                ("POST", "/admin/v1/documents/IT-FIN-001/acl/rollback", {"log_id": str(V1)}),
            ):
                res = await client.request(method, path, json=payload)
                assert (res.status_code, res.json()["error"]["code"]) == (403, "ROLE_REQUIRED")

            current["ctx"] = _ctx(role="DEPT_MANAGER", dept="")
            res = await client.get("/admin/v1/documents")
            assert (res.status_code, res.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")

            current["ctx"] = _ctx(role="ADMIN", dept="COMMON")
            too_long = "A" * 65
            res = await client.get(f"/admin/v1/documents/{too_long}")
            assert (res.status_code, res.json()["error"]["code"]) == (422, "VALIDATION_FAILED")
            res = await client.get("/admin/v1/documents/IT-FIN-001/versions/not-a-uuid/diff")
            assert (res.status_code, res.json()["error"]["code"]) == (422, "VALIDATION_FAILED")

    asyncio.run(go())

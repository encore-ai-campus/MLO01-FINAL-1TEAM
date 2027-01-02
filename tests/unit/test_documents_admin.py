"""문서 관리 API 단위 시험: 상태 판정 · 기한/배지 · 변경점 · 사유 개인정보 · 권한 가드 · 계약 검증."""
import asyncio
import time
import unicodedata
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from openapi_check import check
from pydantic import ValidationError

from readers import default_reader
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AclRollbackRequest,
    AclUpdateRequest,
    DiscoverableRequest,
    DocumentListQuery,
    ExtendRequest,
    OptionalReasonRequest,
    ReactivateVersionRequest,
    RejectVersionRequest,
    RollbackVersionRequest,
    UnpublishRequest,
)
from rag_api.documents.admin import Access, build_document, can_view_rejection, check_reason
from rag_api.documents.compare import diff_markdown
from rag_api.main import create_app
from rag_pipeline.restore_request import RestoreRequest
from rag_pipeline.worker import Claimed, JobError, Worker
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.current_version import KST
from rag_shared.policy.permission import granted
from rag_shared.policy_settings import DEFAULTS, parse_setting

TODAY = date(2026, 12, 9)
NOW_KST = datetime(2026, 12, 9, 10, 0, tzinfo=KST)
V1 = UUID("00000000-0000-4000-8000-000000000001")
V2 = UUID("00000000-0000-4000-8000-000000000002")
CYCLE = DEFAULTS["document_review_cycle"]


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
        "source_intake_id": 1,
        "version_id": vid,
        "doc_id": "IT-FIN-001",
        "doc_version": tag,
        "version_status": status,
        "effective_from": start,
        "effective_to": end,
        "created_at": created or datetime(2026, 7, 1, 9, 0, tzinfo=KST),
        "pii_purged_at": None,
        "head": head,
        "source_format": "md",
        "convert_warnings": [],
        "uploaded_by": None,
        "via": "upload",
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


def _who(ctx, policy=DEFAULTS["upload_review_permissions"]):
    return Access(default_reader(ctx), granted(default_reader(ctx), DEFAULTS["document_permissions"].rules), granted(default_reader(ctx), policy.review_rules), policy, "t-unit")


# --- 상태 판정 · verify_due_on · flags ------------------------------------------------------------------------


def test_build_document_states_including_expired_active_before_daily_job():
    # published
    d = build_document(_doc(current_version_id=V1), [_ver(V1, "v1.0", "active", end=TODAY)], TODAY, CYCLE)
    assert d.state == "published" and d.current is not None and d.flags.expiring is True

    # 기간 만료 직후(00:05 종료 처리 전 단일 active 판): current=None, state=unpublished
    expired = build_document(
        _doc(current_version_id=V1),
        [_ver(V1, "v1.0", "active", end=TODAY - timedelta(days=1))],
        TODAY,
        CYCLE,
    )
    assert expired.state == "unpublished" and expired.current is None
    assert expired.verify_due_on is None and expired.flags.expiring is False and expired.flags.unverified is False

    # review_new (새 문서가 검수 대기)
    head = "---\ndept_owner: HR\nreview_reason: low_confidence\n---\n"
    review_new = build_document(
        _doc(current_version_id=None, review_reason="low_confidence", is_admin_review_needed=True),
        [_ver(V1, "v1.0", "pending_review", head=head)],
        TODAY,
        CYCLE,
    )
    assert review_new.state == "review_new" and review_new.pending is not None
    assert review_new.pending.recommended_dept_owner == "HR" and review_new.pending.review_reason == "low_confidence"

    # draft (모든 판이 rejected, 버리지 않음)
    draft = build_document(_doc(current_version_id=None), [_ver(V1, "v1.0", "rejected")], TODAY, CYCLE)
    assert draft.state == "draft" and draft.current is None and draft.pending is None

    # abandoned
    abandoned = build_document(
        _doc(current_version_id=None, is_abandoned=True, abandoned_at=NOW_KST),
        [_ver(V1, "v1.0", "rejected")],
        TODAY,
        CYCLE,
    )
    assert abandoned.state == "abandoned" and abandoned.abandoned_at == NOW_KST

    # unpublished + pending (급히 내린 뒤 검수 대기 판이 있음)
    unpub_pending = build_document(
        _doc(current_version_id=None),
        [_ver(V2, "v1.1", "pending_review", head=head), _ver(V1, "v1.0", "archived", end=TODAY)],
        TODAY,
        CYCLE,
    )
    assert unpub_pending.state == "unpublished" and unpub_pending.current is None and unpub_pending.pending is not None


def test_verify_due_on_and_expiry_notice_days_boundaries():
    # 짧은 주기(6개월): created 2026-06-08 → due 2026-12-08 < 2026-12-09 → unverified=True
    stale_ver = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 8, 9, 0, tzinfo=KST))
    d_stale = build_document(_doc(), [stale_ver], TODAY, CYCLE)
    assert d_stale.verify_due_on == date(2026, 12, 8) and d_stale.flags.unverified is True

    # 같은 날(2026-12-09)은 unverified 아님
    due_today = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 9, 9, 0, tzinfo=KST))
    d_ok = build_document(_doc(), [due_today], TODAY, CYCLE)
    assert d_ok.verify_due_on == TODAY and d_ok.flags.unverified is False

    # 긴 주기(12개월): official_policy + ch01
    ch01_ver = _ver(V1, "v1.0", "active", created=datetime(2026, 6, 1, 9, 0, tzinfo=KST), head="---\nchapter_id: ch01\n---\n")
    d_long = build_document(_doc(doc_type="official_policy"), [ch01_ver], TODAY, CYCLE)
    assert d_long.verify_due_on == date(2027, 6, 1) and d_long.flags.unverified is False
    # non-official_policy 는 ch01 이어도 짧은 주기
    d_ojt = build_document(_doc(doc_type="ojt_guide"), [ch01_ver], TODAY, CYCLE)
    assert d_ojt.verify_due_on == date(2026, 12, 1) and d_ojt.flags.unverified is True
    # 외부 참고 사례와 팩으로 들어온 문서(접수가 없음)는 점검하지 않아 기한이 없음(서비스 기획서 v2.0 55줄)
    for kind, intake in (("benchmark_reference", 1), ("standard_template", None)):
        none = build_document(_doc(doc_type=kind), [{**ch01_ver, "source_intake_id": intake}], TODAY, CYCLE)
        assert none.verify_due_on is None and none.flags.unverified is False

    # expiry_notice_days 경계(기본 30일 vs 사용자 지정 7일)
    end_30 = _ver(V1, "v1.0", "active", end=TODAY + timedelta(days=30))
    end_31 = _ver(V1, "v1.0", "active", end=TODAY + timedelta(days=31))
    assert build_document(_doc(), [end_30], TODAY, CYCLE).flags.expiring is True
    assert build_document(_doc(), [end_31], TODAY, CYCLE).flags.expiring is False
    week = CYCLE.model_copy(update={"expiry_notice_days": 7})
    assert build_document(_doc(), [end_30], TODAY, week).flags.expiring is False
    assert build_document(_doc(), [_ver(V1, "v1.0", "active", end=TODAY + timedelta(days=7))], TODAY, week).flags.expiring is True


# --- 변경점(diff_markdown) ------------------------------------------------------------------------------------


def test_diff_markdown_new_doc_and_updates():
    new_hunks = diff_markdown(None, "# 제목\n첫 줄\n").hunks
    assert [(h.op, h.text) for h in new_hunks] == [("insert", "# 제목\n첫 줄\n")]

    base = "# 기준\n정산은 30일 이내입니다.\n끝.\n"
    target = "# 기준\n정산은 20일 이내입니다.\n끝.\n"
    hunks = diff_markdown(base, target).hunks
    assert [(h.op, h.text) for h in hunks] == [
        ("equal", "# 기준\n"),
        ("delete", "정산은 30일 이내입니다.\n"),
        ("insert", "정산은 20일 이내입니다.\n"),
        ("equal", "끝.\n"),
    ]


def pieces(base, target, *, is_coarse=False):
    hunks, coarse = diff_markdown(base, target)
    assert coarse is is_coarse
    assert "".join(h.text for h in hunks if h.op != "insert") == base  # 두 글이 한 글자도 빠지지 않음
    assert "".join(h.text for h in hunks if h.op != "delete") == target
    assert all(x.op != y.op for x, y in zip(hunks, hunks[1:])) and all(h.text for h in hunks)
    return [(h.op, h.text) for h in hunks]


def test_diff_shows_only_what_changed_around_blank_lines():
    assert pieces("가\n\n나", "가\n\n나\n\n다") == [("equal", "가\n\n"), ("delete", "나"), ("insert", "나\n\n다")]
    assert pieces("가\n\n나\n", "가\n\n나\n\n다\n") == [("equal", "가\n\n나\n"), ("insert", "\n다\n")]  # 끝에 더한 조항만
    assert pieces("가\n나\n다\n", "가\n \n\n나\n다\n") == [("equal", "가\n"), ("insert", " \n\n"), ("equal", "나\n다\n")]  # 빈 줄만 더함
    assert pieces("가\r\n\r\n나\r\n", "가\r\n\r\n라\r\n") == [("equal", "가\r\n\r\n"), ("delete", "나\r\n"), ("insert", "라\r\n")]
    assert pieces("가\n\n나\n\n끝", "다\n\n라\n\n끝") == [("delete", "가\n\n나\n"), ("insert", "다\n\n라\n"), ("equal", "\n끝")]  # 사이의 빈 줄이 "같은 줄"로 끼지 않음
    assert pieces("", "") == [] and pieces("", "가\n") == [("insert", "가\n")]


@pytest.mark.parametrize("line", ["", "| - | - |"])  # 문서의 절반이 빈 줄, 절반이 같은 표 줄
def test_a_full_rewrite_of_5000_lines_is_compared_within_a_second(line):
    old = [f"제{i}조 이 조항은 {i % 97} 에 관한 것이다" for i in range(2500)]
    base, target = f"\n{line}\n".join(old), f"\n{line}\n".join(text + " 개정" for text in old)
    began = time.process_time()
    diff_markdown(base, target)
    assert time.process_time() - began < 1
    changed_once = [*old[:1200], "제1200조 바꿈", *old[1201:]]
    assert pieces(base, f"\n{line}\n".join(changed_once))[1:3] == [("delete", old[1200] + "\n"), ("insert", "제1200조 바꿈\n")]


def test_short_lines_that_keep_coming_back_do_not_hold_the_server():
    """조항은 모두 바뀌고 사이의 짧은 줄만 되풀이됨: 줄 단위로 끝까지 견주면 9,999줄에 80초."""
    def text(word, lines):
        return "".join(f"담당: {i // 2 % 60}팀\n" if i % 2 else f"제{i}조 {word} 내용 {i}\n" for i in range(lines))
    began = time.process_time()
    big = pieces("머리\n" + text("옛", 9999) + "끝\n", "머리\n" + text("새", 9999) + "끝\n", is_coarse=True)
    assert time.process_time() - began < 3
    assert [op for op, _ in big] == ["equal", "delete", "insert", "equal"] and big[0][1] == "머리\n"
    assert len(pieces(text("옛", 1000), text("새", 1000))) == 1500  # 짧은 글은 줄 단위로


# --- 사유 개인정보 · 계약 입력 검증 ---------------------------------------------------------------------------


def test_check_reason_blocks_fatal_pii_and_masks_contact_salary():
    assert check_reason(None, DEFAULTS["input_pii_policy"]) == (None, [])
    assert check_reason("정상 사유", DEFAULTS["input_pii_policy"]) == ("정상 사유", [])

    masked, warnings = check_reason("담당자 010-1234-5678 확인", DEFAULTS["input_pii_policy"])
    assert masked == "담당자 ●●●-●●●●-●●●● 확인" and warnings == ["WARN:PII_IN_REASON"]

    masked_sal, warn_sal = check_reason("홍길동 과장 연봉 8,000만원 조정 반영", DEFAULTS["input_pii_policy"])
    assert masked_sal == "홍길동 과장 연봉 ●●●●●●● 조정 반영" and warn_sal == ["WARN:PII_IN_REASON"]

    with pytest.raises(ApiError) as exc:
        check_reason("주민번호 900101-1234567 포함", DEFAULTS["input_pii_policy"])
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
    with pytest.raises(ValidationError):
        RollbackVersionRequest(current_version_id="not-a-uuid")
    with pytest.raises(ValidationError):
        RollbackVersionRequest(current_version_id=V1, extra_field=1)
    assert RollbackVersionRequest(current_version_id=V1).reason is None
    assert RollbackVersionRequest(current_version_id=V1, reason="  롤백  ").reason == "롤백"
    with pytest.raises(ValidationError):
        ReactivateVersionRequest(version_id=V1, effective_to="2026-12-09T00:00:00")
    with pytest.raises(ValidationError):
        ReactivateVersionRequest(version_id=V1, unknown=True)
    assert ReactivateVersionRequest(version_id=V1).effective_to is None
    assert ReactivateVersionRequest(version_id=V1, effective_to="2027-06-30").effective_to == date(2027, 6, 30)


# --- 22차 3-1 반려 이력 공개 범위 -----------------------------------------------------------------------------


def test_allowed_actions_are_what_the_judge_says_for_this_document():
    states = ["browse", "view_rejections", "abandon", "unpublish", "extend", "expire", "verify"]
    shows = "set_discoverable"
    waiting = [_ver(V1, "v1.0", "pending_review", head="---\ndept_owner: FIN\n---\n")]

    def actions(role, dept, *, versions=(), rules=None, **doc):
        ctx = _ctx(role=role, dept=dept)
        who = _who(ctx) if rules is None else replace(_who(ctx), manage=granted(default_reader(ctx), parse_setting("document_permissions", {"rules": rules}).rules))
        return build_document(_doc(**doc), versions, TODAY, CYCLE, who=who).allowed_actions

    assert actions("ADMIN", "COMMON") == [*states, shows, "rollback", "reactivate", "update_acl", "change_owner"]
    assert actions("DEPT_MANAGER", "FIN") == states and actions("DEPT_MANAGER", "HR") == []
    grade_a = {"security_level": "A", "allowed_depts": ["FIN"]}
    every = [{"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "actions": [*states, shows, "rollback", "reactivate", "update_acl", "change_owner"]}]
    assert actions("DEPT_MANAGER", "FIN", rules=every, **grade_a) == [*states, shows, "rollback", "reactivate"]  # 열람 값 · 소관은 시스템 관리자만
    assert actions("ADMIN", "COMMON", **grade_a) == [a for a in states if a != "view_rejections"] + [shows, "update_acl", "change_owner"]  # 소속 밖 A급: view_rejections · 복원 제외(12-31 사용자)
    only_hr = [{"who": {"roles": ["EMPLOYEE"]}, "scope": "all", "actions": ["extend"]}]
    assert actions("DEPT_MANAGER", "FIN", rules=only_hr, versions=waiting) == ["browse"]  # 검수하느라 보임
    assert actions("DEPT_MANAGER", "FIN", rules=only_hr) == [] and actions("DEPT_MANAGER", "HR", rules=only_hr, versions=waiting) == []


@pytest.mark.parametrize("view", ["all", "review"])
def test_the_list_reads_each_header_once(monkeypatch, view):
    """목록 시간의 대부분이 머리말 읽기임. 대기 판은 문서마다 한 번, 현행 판은 점검 기한에 한 번."""
    from contextlib import asynccontextmanager

    from rag_api.documents.admin import list_documents
    from rag_shared import version_header

    head = "---\ndoc_type: official_policy\ndept_owner: FIN\nsecurity_level: C\nallowed_depts: [ALL_EMP]\n---\n"
    docs = [_doc(doc_id=f"D-{n}", current_version_id=UUID(int=n)) for n in range(1, 6)]
    versions = [_ver(UUID(int=n), "v1.0", head=f"{head}현행 {n}") | {"doc_id": f"D-{n}"} for n in range(1, 6)]
    versions += [_ver(UUID(int=100 + n), "v1.1", "pending_review", head=f"{head}대기 {n}") | {"doc_id": f"D-{n}", "uploaded_by": None} for n in range(1, 4)]

    class Conn:
        @asynccontextmanager
        async def acquire(self):
            yield self

        @asynccontextmanager
        async def transaction(self, **_):
            yield

        async def fetch(self, sql, *_):
            return versions if "document_version v" in sql else docs

    read, load = [], version_header.yaml.safe_load
    monkeypatch.setattr(version_header.yaml, "safe_load", lambda text: read.append(text) or load(text))
    found = asyncio.run(list_documents(Conn(), DocumentListQuery(view=view), _who(_ctx()), CYCLE, today=TODAY))
    assert len(found.documents) == (5 if view == "all" else 3)
    assert len(read) == 5 + 3


def test_can_view_rejection_follows_visible_set():
    admin = _who(_ctx(role="ADMIN", dept="COMMON"))
    mgr = _who(_ctx(role="DEPT_MANAGER", dept="HR", extra=("OPS",)))
    for allowed, want in ((["PUBLIC"], True), (["ALL_EMP"], True), (["HR"], False), (["FIN"], False)):
        assert can_view_rejection(admin, _doc(dept_owner='HR', security_level='B', allowed_depts=allowed)) is want
    assert can_view_rejection(mgr, _doc(dept_owner='HR', security_level='B', allowed_depts=["PUBLIC"])) is True
    assert can_view_rejection(mgr, _doc(dept_owner='HR', security_level='B', allowed_depts=["ALL_EMP"])) is True
    assert can_view_rejection(mgr, _doc(dept_owner='HR', security_level='B', allowed_depts=["HR"])) is True
    assert can_view_rejection(mgr, _doc(dept_owner='HR', security_level='B', allowed_depts=["OPS"])) is True
    assert can_view_rejection(mgr, _doc(dept_owner='HR', security_level='B', allowed_depts=["FIN"])) is False
    emp = _who(_ctx(role="EMPLOYEE", dept="HR"))
    assert can_view_rejection(emp, _doc(dept_owner='HR', security_level='B', allowed_depts=["PUBLIC"])) is False
    assert can_view_rejection(emp, _doc(dept_owner='HR', security_level='B', allowed_depts=["ALL_EMP"])) is False
    assert can_view_rejection(emp, _doc(dept_owner='HR', security_level='B', allowed_depts=["HR"])) is False


def test_build_document_sets_can_approve_and_can_reject_from_workflow_policy():

    policy = DEFAULTS["upload_review_permissions"]
    mgr_id = UUID("00000000-0000-4000-8000-000000000021")
    other_id = UUID("00000000-0000-4000-8000-000000000022")
    doc_row = {
        "doc_id": "IT-HR-001", "title": "인사 규정", "doc_type": "official_policy", "dept_owner": "HR",
        "security_level": "B", "allowed_depts": ["HR"], "is_discoverable": False,
        "review_reason": "manual_review", "is_admin_review_needed": True, "last_verified_at": None,
        "current_version_id": None, "is_abandoned": False, "abandoned_at": None,
        "updated_at": datetime(2026, 12, 10, 10, 0, tzinfo=KST),
    }
    ver_row = {
        "version_id": V1, "doc_id": "IT-HR-001", "doc_version": "v1.0", "version_status": "pending_review", "source_intake_id": 1,
        "effective_from": date(2026, 12, 10), "effective_to": None,
        "created_at": datetime(2026, 12, 10, 10, 0, tzinfo=KST), "pii_purged_at": None,
        "uploaded_by": mgr_id,
        "via": "upload",
        "source_format": "pdf",
        "convert_warnings": ["WARN:CONVERT_IMAGE:2:p3-4"],
        "head": ('---\ndoc_id: IT-HR-001\ntitle: "인사 규정"\ndoc_type: official_policy\ndept_owner: HR\n'
                 'allowed_depts: [HR]\nsecurity_level: B\nreview_reason: manual_review\n---\n'),
    }
    mgr_ctx = _ctx(role="DEPT_MANAGER", dept="HR").model_copy(update={"user_id": mgr_id})
    admin_ctx = _ctx(role="ADMIN", dept="COMMON").model_copy(update={"user_id": other_id})
    mgr_view = build_document(doc_row, [ver_row], date(2026, 12, 10), CYCLE, who=_who(mgr_ctx, policy))
    assert mgr_view.pending is not None
    assert mgr_view.pending.review_reason == "manual_review"
    assert (mgr_view.pending.source_format, mgr_view.pending.warnings) == ("pdf", ["WARN:CONVERT_IMAGE:2:p3-4"])
    assert mgr_view.pending.can_approve is False and mgr_view.pending.can_reject is True
    admin_view = build_document(doc_row, [ver_row], date(2026, 12, 10), CYCLE, who=_who(admin_ctx, policy))
    assert admin_view.pending is not None
    assert admin_view.title is None  # 볼 수 없는 문서의 원제목은 가리고 처리 상태만 반환
    assert admin_view.pending.can_approve is False and admin_view.pending.can_reject is False
    admin_hr_view = build_document(doc_row, [ver_row], date(2026, 12, 10), CYCLE, who=_who(_ctx(role="ADMIN", dept="HR").model_copy(update={"user_id": other_id}), policy))
    assert admin_hr_view.title == "인사 규정"
    assert admin_hr_view.pending.can_approve is True and admin_hr_view.pending.can_reject is True
    # HR 소속 기본 ADMIN 도 자기 부서 A급 문서의 원제목은 가리고 처리 상태만 반환, 전사 관리자는 원제목 표시
    grade_a_doc = {**doc_row, "security_level": "A", "allowed_depts": ["HR"]}
    admin_hr_a = build_document(grade_a_doc, [ver_row], date(2026, 12, 10), CYCLE, who=_who(_ctx(role="ADMIN", dept="HR").model_copy(update={"user_id": other_id}), policy))
    chief_a = build_document(grade_a_doc, [ver_row], date(2026, 12, 10), CYCLE, who=_who(_ctx(role="COMPANY_ADMIN", dept="EXEC").model_copy(update={"user_id": other_id}), policy))
    assert admin_hr_a.title is None and admin_hr_a.state == "review_new"
    assert chief_a.title == "인사 규정" and chief_a.state == "review_new"


# --- 12개 경로 인증 · 역할 · 입력 HTTP 계약(DB 없음) ----------------------------------------------------------


ROUTES_ALL = [
    ("GET", "/admin/v1/documents", None),
    ("GET", f"/admin/v1/documents/restore-jobs/{V1}", None),
    ("GET", "/admin/v1/documents/IT-FIN-001", None),
    ("GET", f"/admin/v1/documents/IT-FIN-001/versions/{V1}/diff", None),
    ("POST", f"/admin/v1/documents/IT-FIN-001/versions/{V1}/approve", {"reason": "승인"}),
    ("POST", f"/admin/v1/documents/IT-FIN-001/versions/{V1}/reject", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/abandon", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/unpublish", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/extend", {"effective_to": "2027-06-30"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/expire", {"reason": "사유"}),
    ("POST", "/admin/v1/documents/IT-FIN-001/verify", None),
    ("POST", "/admin/v1/documents/IT-FIN-001/rollback", {"current_version_id": str(V1)}),
    ("POST", "/admin/v1/documents/IT-FIN-001/reactivate", {"version_id": str(V1), "effective_to": None}),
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
                ("POST", "/admin/v1/documents/IT-FIN-001/rollback", {"current_version_id": str(V1)}),
                ("POST", "/admin/v1/documents/IT-FIN-001/reactivate", {"version_id": str(V1), "effective_to": None}),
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
            res = await client.post("/admin/v1/documents/IT-FIN-001/versions/not-a-uuid/approve")
            assert (res.status_code, res.json()["error"]["code"]) == (422, "VALIDATION_FAILED")
            res = await client.get("/admin/v1/documents/restore-jobs/not-a-uuid")
            assert (res.status_code, res.json()["error"]["code"]) == (422, "VALIDATION_FAILED")

    asyncio.run(go())


# --- 승인 접수: 열람 범위 확대면 409 APPROVAL_ACL_CONFLICT --------------------------------------------------


class _Pool:
    def __init__(self):
        self.conn = self

    def acquire(self):
        return self

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.parametrize(
    "head, accepted",
    [
        ("---\ndoc_id: IT-FIN-001\nallowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n", True),
        ("---\ndoc_id: IT-FIN-001\nallowed_depts: [HR]\nsecurity_level: A\n---\n", False),  # 문서(C 전 직원)가 넓음
        ("---\ndoc_id: IT-FIN-001\nallowed_depts: [ALL_EMP]\n---\n", False),  # 대기 판 등급 없음 → 닫힘
    ],
)
def test_approve_version_rejects_scope_wider_than_pending_before_enqueue(monkeypatch, head, accepted):
    from rag_api.contracts.documents_admin import OptionalReasonRequest
    from rag_api.documents.admin import restore

    enqueued = []

    async def fetch(pool, conn, who, doc_id):
        return _doc(), [_ver(), _ver(V2, "v1.1", "pending_review", head=head) | {"uploaded_by": None}]

    async def enqueue(*args, **kwargs):
        enqueued.append(args[1])  # 작업 적재와 요청 감사는 이 함수 안에서만 일어남
        return UUID(int=9)

    monkeypatch.setattr(restore, "_fetch_reviewed", fetch)
    monkeypatch.setattr(restore, "_enqueue_restore_job", enqueue)
    call = restore.approve_version(_Pool(), "IT-FIN-001", V2, OptionalReasonRequest(reason="확인함"), _who(_ctx(role="COMPANY_ADMIN")), pii_policy=DEFAULTS["input_pii_policy"])
    if accepted:
        assert asyncio.run(call).job_id == UUID(int=9)
        assert enqueued == ["approve"]
        return
    with pytest.raises(ApiError) as exc:
        asyncio.run(call)
    assert (exc.value.http_status, exc.value.code) == (409, "CONFLICT")
    assert exc.value.extra["detail"]["reason"] == "APPROVAL_ACL_CONFLICT"
    assert enqueued == []


# --- 파이프라인 RestoreRequest(approve) · _approve_header 단위 검증 -------------------------------------------


def _restore_job(payload: dict, *, doc_id="IT-FIN-001", target=V2) -> Claimed:
    import json

    return Claimed(
        job_id=UUID(int=99),
        lineage=doc_id,
        attempt_count=0,
        trace_id="adm-unit",
        intake_id=None,
        object_uri=None,
        object_version=None,
        file_hash=None,
        uploaded_by=None,
        job_type="restore",
        doc_id=doc_id,
        target_version_id=target,
        restore_payload=json.dumps(payload),
    )


def test_restore_request_approve_parsing_and_allows_conditions():
    base_payload = {
        "kind": "approve",
        "doc_id": "IT-FIN-001",
        "version_id": str(V2),
        "current_version_id": str(V1),
        "current_effective_to": "2026-12-31",
        "security_level": "C",
        "allowed_depts": ["ALL_EMP"],
        "is_discoverable": False,
        "dept_owner": "FIN",
        "requested_by": str(UUID(int=7)),
    }
    req = RestoreRequest.parse(_restore_job(base_payload))
    assert (req.kind, req.current_id, req.dept_owner, req.requested_by, req.end) == (
        "approve", V1, "FIN", UUID(int=7), None
    )

    doc_row = _doc(current_version_id=V1, dept_owner="FIN", security_level="C", allowed_depts=["ALL_EMP"])
    v1_row = {"version_id": V1, "doc_version": "v1.0", "version_status": "active", "version_key": [1, 0],
              "effective_to": date(2026, 12, 31)}
    v2_row = {"version_id": V2, "doc_version": "v1.1", "version_status": "pending_review", "version_key": [1, 1],
              "effective_to": None}

    assert req.allows(doc_row, [v2_row, v1_row], v2_row, TODAY) is True
    # 만료 직전(00:05 전) active 판도 DB current_effective_to 와 일치하면 허용
    expired_payload = base_payload | {"current_effective_to": "2026-12-01"}
    expired_req = RestoreRequest.parse(_restore_job(expired_payload))
    assert expired_req.allows(doc_row, [v2_row, v1_row | {"effective_to": date(2026, 12, 1)}], v2_row, TODAY) is True

    # 새 문서(current_version_id=None) 첫 판 승인 허용
    new_req = RestoreRequest.parse(_restore_job(base_payload | {"current_version_id": None, "current_effective_to": None}))
    assert new_req.allows(doc_row | {"current_version_id": None}, [v2_row], v2_row, TODAY) is True

    # 소관 부서 · ACL · 대상 상태가 바뀌면 거절
    assert req.allows(doc_row | {"dept_owner": "HR"}, [v2_row, v1_row], v2_row, TODAY) is False
    assert req.allows(doc_row | {"security_level": "B", "allowed_depts": ["FIN"]}, [v2_row, v1_row], v2_row, TODAY) is False
    assert req.allows(doc_row, [v2_row, v1_row], v2_row | {"version_status": "rejected"}, TODAY) is False
    assert req.allows(doc_row, [v2_row, v1_row | {"version_status": "archived"}], v2_row, TODAY) is False

    # 부서 순서만 바뀐 것은 같은 열람 값(리뷰: 부서 순서 무시), 부서가 늘면 거절
    multi = RestoreRequest.parse(_restore_job(base_payload | {"security_level": "B", "allowed_depts": ["IT", "HR"]}))
    b_doc = doc_row | {"security_level": "B"}
    assert multi.allows(b_doc | {"allowed_depts": ["HR", "IT"]}, [v2_row, v1_row], v2_row, TODAY) is True
    assert multi.allows(b_doc | {"allowed_depts": ["HR", "IT", "FIN"]}, [v2_row, v1_row], v2_row, TODAY) is False

    # approve 에 dept_owner 누락 / 빈 문자열 / 잘못된 requested_by 는 거부
    for bad in (
        {k: v for k, v in base_payload.items() if k != "dept_owner"},
        base_payload | {"dept_owner": "   "},
        base_payload | {"requested_by": "not-uuid"},
    ):
        with pytest.raises(ValueError):
            RestoreRequest.parse(_restore_job(bad))

    # 기존 rollback payload(dept_owner 없음) 하위 호환 유지
    legacy_rb = {
        "kind": "rollback",
        "doc_id": "IT-FIN-001",
        "version_id": str(V1),
        "current_version_id": str(V2),
        "current_effective_to": None,
        "security_level": "C",
        "allowed_depts": ["ALL_EMP"],
        "is_discoverable": False,
    }
    parsed_rb = RestoreRequest.parse(_restore_job(legacy_rb, target=V1))
    assert parsed_rb.dept_owner is None and parsed_rb.requested_by is None
    now = {"security_level": "C", "allowed_depts": ["ALL_EMP"], "is_discoverable": False}
    assert parsed_rb.after == now and req.after == now  # 옛 APP 의 작업과 승인은 요청 때 값 그대로

    # 새 작업: 열람 값 칸은 바뀔 값, before 는 요청 때 값
    narrowed = {"security_level": "B", "allowed_depts": ["FIN"], "is_discoverable": False}
    new_rb = RestoreRequest.parse(_restore_job(legacy_rb | narrowed | {"before": now}, target=V1))
    assert (new_rb.security_level, new_rb.allowed_depts, new_rb.is_discoverable) == ("C", ["ALL_EMP"], False) and new_rb.after == narrowed
    for bad in ({}, None, [], now | {"security_level": "Z"}, now | {"allowed_depts": "HR"}, now | {"is_discoverable": 0}):
        with pytest.raises(ValueError):
            RestoreRequest.parse(_restore_job(legacy_rb | {"before": bad}, target=V1))


def test_worker_approve_header_validates_required_metadata():
    valid = (
        "---\n"
        "doc_id: IT-FIN-001\n"
        "title: 지출결의서 기준\n"
        "doc_type: official_policy\n"
        "source_tier: 1\n"
        "knowledge_pack: it_service\n"
        "effective_from: 2026-12-01\n"
        "classification_method: auto_dict_rule\n"
        "step_prev: null\n"
        "step_next: [IT-FIN-002]\n"
        "required_form_id: FORM-001\n"
        "---\n# 본문\n"
    )
    head = Worker._approve_header(valid, "IT-FIN-001")
    assert head["classification_method"] == "auto_dict_rule"

    bad_headers = [
        "# 머리말 없음",
        valid.replace("doc_id: IT-FIN-001", "doc_id: OTHER-001"),
        valid.replace("title: 지출결의서 기준", "title: ''"),
        valid.replace("title: 지출결의서 기준", 'title: "   "'),
        valid.replace("title: 지출결의서 기준", 'title: "\\t\\n"'),
        valid.replace("title: 지출결의서 기준", 'title: "\u3000"'),
        valid.replace("title: 지출결의서 기준", f'title: "{"가" * 256}"'),
        valid.replace("doc_type: official_policy", "doc_type: unknown"),
        valid.replace("source_tier: 1", "source_tier: true"),
        valid.replace("source_tier: 1", "source_tier: 1.0"),
        valid.replace("source_tier: 1", "source_tier: 3"),
        valid.replace("knowledge_pack: it_service", "knowledge_pack: invalid"),
        valid.replace("classification_method: auto_dict_rule", "classification_method: llm_magic"),
        valid.replace("classification_method: auto_dict_rule", "classification_method: [auto_dict_rule]"),
        valid.replace("step_prev: null", "step_prev: [bad-id]"),
        valid.replace("step_next: [IT-FIN-002]", "step_next: IT-FIN-002"),
        valid.replace("step_next: [IT-FIN-002]", "step_next: [bad id]"),
        valid.replace("required_form_id: FORM-001", "required_form_id: 123"),
        valid.replace("required_form_id: FORM-001", 'required_form_id: "form 1"'),
    ]
    for raw in bad_headers:
        with pytest.raises(JobError) as exc:
            Worker._approve_header(raw, "IT-FIN-001")
        assert exc.value.code == "DATA:HEADER_INVALID"


def test_worker_restore_header_rejects_whitespace_title_and_keeps_legacy_compat():
    # 옛 판 호환: doc_type · knowledge_pack 등 전체 머리말 없이도 doc_id · 유효 제목만 있으면 허용
    legacy = "---\ndoc_id: IT-FIN-001\ntitle: 옛 판 규정\n---\n# 본문\n"
    head = Worker._restore_header(legacy, "IT-FIN-001")
    assert head["title"] == "옛 판 규정"

    bad_headers = [
        "# 머리말 없음",
        legacy.replace("doc_id: IT-FIN-001", "doc_id: OTHER-001"),
        legacy.replace("title: 옛 판 규정", "title: ''"),
        legacy.replace("title: 옛 판 규정", 'title: "   "'),
        legacy.replace("title: 옛 판 규정", 'title: "\\t\\n"'),
        legacy.replace("title: 옛 판 규정", 'title: "\u3000"'),
        legacy.replace("title: 옛 판 규정", f'title: "{"가" * 256}"'),
        legacy.replace("title: 옛 판 규정", "title: 123"),
    ]
    for raw in bad_headers:
        with pytest.raises(JobError) as exc:
            Worker._restore_header(raw, "IT-FIN-001")
        assert exc.value.code == "DATA:ARCHIVE_INVALID"


class _RestoreConn(_Pool):
    async def fetchval(self, sql, *args):
        return "chunk_history" in sql  # 청크는 chunk_history 에만 있음 → 승인 승격 갈래


@pytest.mark.parametrize("doc_scope, promoted", [({}, True), ({"security_level": "D", "allowed_depts": ["PUBLIC"]}, False)])
def test_worker_approve_skips_before_promotion_when_document_scope_is_wider(monkeypatch, doc_scope, promoted):
    from types import SimpleNamespace

    from rag_pipeline import worker_restore

    raw = (
        "---\ndoc_id: IT-FIN-001\ntitle: 지출결의서 기준\ndoc_type: official_policy\nsource_tier: 1\n"
        "knowledge_pack: it_service\neffective_from: 2026-12-01\nclassification_method: manual_frontmatter\n"
        "allowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n# 본문\n"
    )
    finished = []

    async def state(conn, job, request):
        return _doc(**doc_scope), {"raw_markdown": raw}

    async def no_lock(conn):
        return None

    async def finish(*args):
        finished.append(args[2].doc_id)

    monkeypatch.setattr(worker_restore, "lock_dictionary", no_lock)
    monkeypatch.setattr(worker_restore, "restore_state", state)
    monkeypatch.setattr(worker_restore, "finish_approve", finish)
    job = _restore_job({
        "kind": "approve", "doc_id": "IT-FIN-001", "version_id": str(V2), "current_version_id": str(V1),
        "current_effective_to": None, "security_level": "C", "allowed_depts": ["ALL_EMP"],
        "is_discoverable": False, "dept_owner": "FIN",
    })
    run = worker_restore.run_restore(SimpleNamespace(hooks={}), _RestoreConn(), job)
    if promoted:
        asyncio.run(run)
        assert finished == ["IT-FIN-001"]
        return
    with pytest.raises(JobError) as exc:
        asyncio.run(run)
    assert exc.value.code == "SKIP:STATE_CHANGED"
    assert finished == []

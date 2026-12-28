"""APP 불변 설정 스냅샷(`system_setting` 2키 + 등록부의 정책 키 + `department` 4열) 및 요청 고정(settings.md §1)."""
import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from fastapi import Request

from rag_api.settings import departments, models
from rag_api.settings.departments import QADepartments, sanitize_questions
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.packs import parse_active_packs_setting
from rag_shared.policy_settings import DEFAULTS, KEYS, MOVED, read_policies, reject_unknown_permissions, stored_keys, used_versions
from rag_shared.policy_settings.account_permissions import AccountPermissions
from rag_shared.policy_settings.anomaly_rules import AnomalyRules
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.policy_settings.answer_record import AnswerRecordPolicy
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.auto_classify import AutoClassifyPolicy
from rag_shared.policy_settings.builder_limits import BuilderLimits
from rag_shared.policy_settings.candidate_extraction import CandidateExtractionPolicy
from rag_shared.policy_settings.capture import CapturePolicy
from rag_shared.policy_settings.dept_grants import DeptGrantsPolicy
from rag_shared.policy_settings.document_conflicts import DocumentConflicts
from rag_shared.policy_settings.document_permissions import DocumentPermissions
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.policy_settings.document_terms import DocumentTermsPolicy
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.feature_permissions import FeaturePermissions
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.index_profile import IndexProfile
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.law_sync import LawSyncPolicy
from rag_shared.policy_settings.model_gate import ModelGate
from rag_shared.policy_settings.model_slot import ModelChoice
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge
from rag_shared.policy_settings.ontology_policy import OntologyPolicy
from rag_shared.policy_settings.original_reconcile import OriginalReconcilePolicy
from rag_shared.policy_settings.pack_gate import PackGate, PackGateMode
from rag_shared.policy_settings.qa_history import QaHistoryPolicy
from rag_shared.policy_settings.question_words import QuestionWords
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.policy_settings.retention_policy import RetentionPolicy
from rag_shared.policy_settings.roles import RolesPolicy
from rag_shared.policy_settings.scan import ScanPolicy
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.policy_settings.training_data import TrainingData
from rag_shared.policy_settings.upload_formats import UploadFormatsPolicy
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.settings_order import reload_in_order

log = logging.getLogger(__name__)
APP_POLICY_KEYS = tuple(KEYS)  # APP 은 등록부 키 모두
APP_SETTING_KEYS = ("active_packs", "public_ojt_questions", *stored_keys(APP_POLICY_KEYS))

APP_FINGERPRINT_SQL = """
SELECT md5(
    coalesce((SELECT string_agg(jsonb_build_array(setting_key, version, setting_value)::text, ';' ORDER BY setting_key)
              FROM system_setting
              WHERE setting_key = ANY($1::text[])), '')
    || '|' ||
    coalesce((SELECT string_agg(jsonb_build_array(dept_code, default_name, pack_labels_json, ojt_questions_json, is_active)::text,
                                ';' ORDER BY dept_code)
              FROM department), '')
)
"""

APP_SETTINGS_SQL = """
SELECT setting_key, setting_value::text AS val, version
FROM system_setting
WHERE setting_key = ANY($1::text[])
"""

MOVED_LATER_SQL = """
SELECT old.setting_key AS old_key, old.version AS old_version, new.setting_key AS key, new.version
FROM unnest($1::text[], $2::text[]) AS moved(old_key, key)
JOIN system_setting old ON old.setting_key = moved.old_key
JOIN system_setting new ON new.setting_key = moved.key
WHERE old.updated_at > new.updated_at
"""


@dataclass(frozen=True)
class AppSettingsSnapshot:
    active_pack: str
    active_packs_version: int
    public_ojt_questions: tuple[str, ...]
    public_ojt_version: int
    departments: Mapping[str, str]
    qa_departments: QADepartments
    fingerprint: str
    # 정책 키(선택, 계획 0.1). 기본값 = 키가 없을 때의 값이라 손으로 만든 스냅샷도 지금 동작 그대로
    upload_review_permissions: UploadReviewPermissions = DEFAULTS["upload_review_permissions"]
    feedback_policy: FeedbackPolicy = DEFAULTS["feedback_policy"]
    input_pii_policy: InputPiiPolicy = DEFAULTS["input_pii_policy"]
    ontology_policy: OntologyPolicy = DEFAULTS["ontology_policy"]
    retention_policy: RetentionPolicy = DEFAULTS["retention_policy"]  # APP 은 목록 · 저장만, 쓰는 곳은 DB 정리 함수 · PIPE
    request_limits: RequestLimitsPolicy = DEFAULTS["request_limits"]
    qa_history: QaHistoryPolicy = DEFAULTS["qa_history"]
    document_review_cycle: DocumentReviewCycle = DEFAULTS["document_review_cycle"]
    document_terms: DocumentTermsPolicy = DEFAULTS["document_terms"]  # APP 은 목록 · 저장만, 쓰는 곳은 DB 트리거
    law_sync: LawSyncPolicy = DEFAULTS["law_sync"]  # 받는 곳은 PIPE 의 작업, APP 은 조회 API 의 `future_known`
    upload_formats: UploadFormatsPolicy = DEFAULTS["upload_formats"]  # 쓰는 곳은 접수 앱 · 워커, APP 은 화면에 알려 줌
    answer_record: AnswerRecordPolicy = DEFAULTS["answer_record"]  # 기간(`pending_hours` · `keep_days`)은 DB 함수가 읽음
    document_permissions: DocumentPermissions = DEFAULTS["document_permissions"]
    document_view_permissions: DocumentViewPermissions = DEFAULTS["document_view_permissions"]
    roles: RolesPolicy = DEFAULTS["roles"]
    account_permissions: AccountPermissions = DEFAULTS["account_permissions"]
    feature_permissions: FeaturePermissions = DEFAULTS["feature_permissions"]
    answer_evidence: AnswerEvidence = DEFAULTS["answer_evidence"]
    answer_texts: AnswerTexts = DEFAULTS["answer_texts"]
    search_tuning: SearchTuning = DEFAULTS["search_tuning"]
    pack_gate: PackGate = DEFAULTS["pack_gate"]  # 목록 · 저장만. 전환은 그 트랜잭션에서 DB 를 바로 읽음(packs.py)
    pack_gate_mode: PackGateMode = DEFAULTS["pack_gate_mode"]  # 위와 같음
    anomaly_rules: AnomalyRules = DEFAULTS["anomaly_rules"]  # APP 은 목록 · 저장만, 쓰는 곳은 DB 정리 함수와 스트리밍
    model_ranking: ModelChoice = DEFAULTS["model_ranking"]  # 가리킨 모델은 따로 읽음(models.py)
    model_gate: ModelGate = DEFAULTS["model_gate"]  # APP 은 목록 · 저장만, 쓰는 곳은 관문 명령
    training_data: TrainingData = DEFAULTS["training_data"]  # APP 은 목록 · 저장만, 쓰는 곳은 DB 함수와 PIPE 의 작업
    offboarding_purge: OffboardingPurge = DEFAULTS["offboarding_purge"]  # APP 은 목록 · 저장만, 쓰는 곳은 PIPE 의 작업
    candidate_extraction: CandidateExtractionPolicy = DEFAULTS["candidate_extraction"]  # APP 은 목록 · 저장만, 쓰는 곳은 PIPE 의 작업
    dept_grants: DeptGrantsPolicy = DEFAULTS["dept_grants"]  # 목록 · 저장만. 한시 열람은 그 트랜잭션에서 DB 를 바로 읽음
    document_conflicts: DocumentConflicts = DEFAULTS["document_conflicts"]  # 우선순위는 APP, 올릴 때 찾기는 워커
    builder_limits: BuilderLimits = DEFAULTS["builder_limits"]  # 사규 빌더. 근거의 개수는 접수 앱도 봄
    original_reconcile: OriginalReconcilePolicy = DEFAULTS["original_reconcile"]  # APP 은 목록 · 저장만, 쓰는 곳은 워커의 대조
    auto_classify: AutoClassifyPolicy = DEFAULTS["auto_classify"]  # APP 은 목록 · 저장만, 쓰는 곳은 PIPE 의 이관 명령
    capture: CapturePolicy = DEFAULTS["capture"]
    scan: ScanPolicy = DEFAULTS["scan"]  # APP 은 목록 · 저장만, 쓰는 곳은 PIPE 의 워커 · 이관 · 퇴사자 폐기
    question_words: QuestionWords = DEFAULTS["question_words"]
    index_profile: IndexProfile = DEFAULTS["index_profile"]  # 쪼개는 곳은 PIPE, APP 은 정리된 근거 조각을 다시 만들 때
    # 정책 키마다 지금 쓰는 판(PIPE 와 같은 규칙, used_versions). 저장 응답 · 목록이 반영 여부를 견줌
    policy_versions: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))


async def _warn_moved_keys_changed_later(conn) -> None:
    """앞 판으로 되돌린 동안 옛 이름의 설정을 고친 채 다시 올렸으면 알림: 새 이름의 행이 먼저라 그 고침은 듣지 않음."""
    for row in await conn.fetch(MOVED_LATER_SQL, [moved.old_key for moved in MOVED.values()], list(MOVED)):
        log.warning("%s(판 %d)가 %s(판 %d)보다 늦게 바뀌었지만 쓰이지 않음: 필요한 고침은 %s 에 옮겨 저장",
                    row["old_key"], row["old_version"], row["key"], row["version"], row["key"],
                    extra={"event": "settings.moved_key_changed_later", "key": row["key"], "version": row["version"]})


async def load_app_snapshot(conn, *, current: AppSettingsSnapshot | None = None) -> AppSettingsSnapshot:
    """DB `system_setting` · `department` 에서 APP 불변 스냅샷을 읽습니다. 변경이 없으면 `current` 를 돌려줍니다.

    `system_setting('active_packs')` 키가 없거나 잘못됐으면 예외를 올려 기동·갱신을 실패시킵니다(조용한 폴백 금지).
    정책 키는 키마다 검증: 기동(`current` 없음) 때 틀리면 멈추고, 갱신 때 틀리면 그 키만 `current` 값 유지(`read_policies`).
    """
    if current is not None and await conn.fetchval(APP_FINGERPRINT_SQL, APP_SETTING_KEYS) == current.fingerprint:
        return current
    if current is None:
        await reject_unknown_permissions(conn)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        fp = await conn.fetchval(APP_FINGERPRINT_SQL, APP_SETTING_KEYS) or ""
        rows = await conn.fetch(APP_SETTINGS_SQL, APP_SETTING_KEYS)
        by_key = {r["setting_key"]: (r["val"], int(r["version"])) for r in rows}
        if "active_packs" not in by_key:
            raise RuntimeError("system_setting('active_packs') 키가 없습니다")
        pack = parse_active_packs_setting(by_key["active_packs"][0])
        pack_ver = by_key["active_packs"][1]
        pub_raw, pub_ver = by_key.get("public_ojt_questions", ("[]", 0))
        policies = read_policies(by_key, APP_POLICY_KEYS, current)
        if current is None:  # 기동 때 한 번
            await _warn_moved_keys_changed_later(conn)
        dept_names, qa_depts = await departments.load(conn, pack)
    return AppSettingsSnapshot(
        active_pack=pack,
        active_packs_version=pack_ver,
        public_ojt_questions=sanitize_questions(pub_raw),
        public_ojt_version=pub_ver,
        departments=MappingProxyType(dept_names),
        qa_departments=qa_depts,
        fingerprint=fp,
        policy_versions=MappingProxyType(used_versions(by_key, APP_POLICY_KEYS, policies, current)),
        **policies,
    )


def apply_app_snapshot(
    app,
    snapshot: AppSettingsSnapshot,
    *,
    on_pack_change: Callable[[str], None] | None = None,
) -> bool:
    """`app.state.settings_snapshot` 단일 참조를 원자 교체합니다. 바뀌었으면 True."""
    prev = getattr(app.state, "settings_snapshot", None)
    if prev is snapshot:
        return False
    app.state.settings_snapshot = snapshot
    if prev is not None and prev.active_pack != snapshot.active_pack and on_pack_change is not None:
        on_pack_change(snapshot.active_pack)
    return True


async def reload_app_snapshot(app, conn) -> AppSettingsSnapshot:
    """스냅샷 읽기 + 적용(주기 갱신 · 저장 직후 · 팩 조회 · 전환 공용). 읽기 차례 번호로 늦게 끝난 옛 읽기는 적용하지 않음
    (`reload_in_order`, PIPE 와 같은 규칙). 돌려주는 것은 이 읽기."""
    state = app.state
    snapshot = await reload_in_order(
        state,
        lambda current: load_app_snapshot(conn, current=current),
        lambda snap: apply_app_snapshot(app, snap, on_pack_change=getattr(state, "on_pack_change", None)),
    )
    await models.follow(state, conn)
    return snapshot


async def refresh_app_snapshot(app, conn) -> bool:
    """설정을 저장한 직후 이 APP 의 스냅샷을 바로 바꿈(OJT · 정책 저장 공용). 읽고 적용까지 끝났으면 True(바뀐 것이 없어도,
    더 나중에 시작한 읽기가 먼저 적용해 이 읽기를 버렸어도). 저장은 이미 커밋돼 실패해도 올리지 않음:
    이전 스냅샷을 두고 다음 주기 갱신(`SETTINGS_REFRESH_S`)에서 따라옴."""
    if app is None:
        return False
    try:
        cfg = app.state.cfg  # 상한은 주기 갱신과 같음: max(SETTINGS_REFRESH_S, DB 연결 시간 제한). 이 읽기만 감쌈
        async with asyncio.timeout(max(cfg.settings_refresh_s, cfg.db_connect_timeout_s)):
            await reload_app_snapshot(app, conn)
        return True
    except Exception as e:
        log.warning(
            "설정 저장 직후 로컬 설정 스냅샷 갱신 실패(다음 폴링에서 수렴): %s",
            type(e).__name__,
            extra={"event": "settings.refresh_failed", "code": type(e).__name__},
        )
        return False


def request_departments(request: Request) -> Mapping[str, str] | None:
    snap = pin_settings_snapshot(request)
    return snap.departments if snap is not None else getattr(request.app.state, "departments", None)


def request_qa_departments(request: Request) -> QADepartments | None:
    snap = pin_settings_snapshot(request)
    return snap.qa_departments if snap is not None else getattr(request.app.state, "qa_departments", None)

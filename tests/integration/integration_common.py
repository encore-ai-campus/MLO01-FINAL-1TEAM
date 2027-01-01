"""통합 시험 공용 값 · 도우미: 시험 데이터(retrieval_docs.json · 합성 법령)와 글자로 정해지는 가짜 임베딩.
conftest 가 아닌 것은, tests/unit · tests/integration 두 conftest 가 같은 모듈 이름 `conftest` 를 써서(__init__.py 없음)
`from conftest import` 가 어느 쪽을 가져갈지 수집 순서에 달려서(전체 수집 때 unit 쪽). 시험 파일은 여기서 가져감
(tests/security/test_static.py 가 `conftest` import 를 막음).
"""
import json
import math
import unicodedata
import zlib
from datetime import date
from pathlib import Path

import pytest

from rag_api.settings import ontology
from rag_shared import tokenize
from rag_shared.embedding import EMBED_DIM, embed_text


@pytest.fixture(autouse=True)
def keep_process_dictionary(monkeypatch):
    """프로세스에 하나뿐인 사전을 시험 뒤 되돌림(같은 프로세스의 색인 · 용어 통계 시험이 씀). 가져간 시험 파일에서만 저절로 돎."""
    for module, name in ((tokenize, "_state"), (ontology, "_current")):
        monkeypatch.setattr(module, name, getattr(module, name))


FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "retrieval_docs.json").read_text(encoding="utf-8"))
DOCS, CONCEPTS = FIXTURE["documents"], FIXTURE["concepts"]

# 관련 법령(참고, 경계 계약 4.15) 합성 판: (법령 코드, 판, 상태, 시행일, 종료일, 조각들). 모두 "출장비 정산" 이 들어 있어
# 판 고르기가 없으면 다 나옴. 시행 중인 것은 LAW-T-001 v2(조각 둘)·005·006·007 → 법령마다 하나, 최대 3건
LAWS = [
    ("LAW-T-001", "v2", "active", "2026-01-01", None, ["출장비 정산 기준은 실비로 한다", "출장비 정산 기한은 귀임 후 14일로 한다"]),
    ("LAW-T-001", "v1", "active", "2020-01-01", "2025-12-31", ["출장비 정산 끝난 판 조문"]),  # 끝난 판
    ("LAW-T-003", "v1", "active", "2030-01-01", None, ["출장비 정산 시행 전 조문"]),         # 시행 전 판
    ("LAW-T-004", "v1", "repealed", "2020-01-01", None, ["출장비 정산 폐지된 조문"]),         # active 아님
    ("LAW-T-002", "v1", "scheduled", "2026-01-01", None, ["출장비 정산 예정 조문"]),          # active 아님(날짜는 시행 중)
    ("LAW-T-005", "v1", "active", "2026-01-01", "2030-12-31", ["출장비 정산 증빙 조문"]),
    ("LAW-T-006", "v1", "active", "2025-06-01", None, ["출장비 정산 회계 조문"]),
    ("LAW-T-007", "v1", "active", "2024-01-01", None, ["출장비 정산 세무 조문"]),
    # 판 경계(BOUNDARY_DAY 에 오늘 시행·오늘 종료는 시행 중, 내일 시행·어제 종료는 아님). 시험이 today=BOUNDARY_DAY 로 부름
    ("LAW-T-101", "v1", "active", "2031-03-10", None, ["경계표지 갑"]),
    ("LAW-T-102", "v1", "active", "2020-01-01", "2031-03-10", ["경계표지 을"]),
    ("LAW-T-103", "v1", "active", "2031-03-11", None, ["경계표지 병"]),
    ("LAW-T-104", "v1", "active", "2020-01-01", "2031-03-09", ["경계표지 정"]),
]
BOUNDARY_DAY = date(2031, 3, 10)
# 시험의 오늘(2026-11-25 · 실제 날짜, BOUNDARY_DAY 전)에 시행 중인 (법령 코드, 판). 경계 행 102·104 는 2031년까지라 여기에 듦
CURRENT_LAWS = {("LAW-T-001", "v2"), ("LAW-T-005", "v1"), ("LAW-T-006", "v1"), ("LAW-T-007", "v1"), ("LAW-T-102", "v1"), ("LAW-T-104", "v1")}


def fake_vec(text: str) -> list[float]:
    """글자로 정해지는 가짜 단위 벡터: 공백 뺀 글자 두 개씩을 1,024 칸에 셈."""
    s = "".join(unicodedata.normalize("NFC", text).lower().split())
    v = [0.0] * EMBED_DIM
    for a, b in zip(s, s[1:]):
        v[zlib.crc32((a + b).encode()) % EMBED_DIM] += 1.0
    n = math.hypot(*v) or 1.0
    return [x / n for x in v]


async def intake_basis(conn, uploader, doc_id: str) -> dict:
    """접수 API 가 작업 행에 남기는 것(`Reservation` 의 칸): 올린 사람의 역할, 새 판이면 그때 문서의 종류와 열람 값."""
    role = await conn.fetchval("SELECT role FROM user_account WHERE user_id = $1::text::uuid", str(uploader))
    doc = await conn.fetchrow("SELECT doc_type, security_level, allowed_depts FROM document WHERE doc_id = $1", doc_id)
    scope = doc and {"security_level": doc["security_level"], "allowed_depts": list(doc["allowed_depts"])}
    return {"accepted_role": role, "accepted_doc_type": doc and doc["doc_type"], "accepted_scope": scope}


class FakeEmbedder:
    def __init__(self, fail: Exception | None = None):
        self.fail = fail

    def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise self.fail
        return fake_vec(text)

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [fake_vec(t) for t in texts]


def chunk_embed_text(doc: dict, section: str, content: str) -> str:
    return embed_text(doc["title"], None, None, section, content)


MIGRATIONS = Path(__file__).parents[2] / "infra" / "database" / "migrations" / "v2.1"
# 우리 증분(이름 → 그 증분이 만드는 객체가 있는지). 받은 기준 DB(RAG_INIT_SQL)에 이미 들어 있으면 다시 넣지 않고 그 DB 를 따라감
INCREMENTS = {
    "20261208_03_api_rate_limits": "SELECT to_regclass('api_rate.policy') IS NOT NULL",
    "20261208_01_ingest_reservation_recovery": "SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass("
                                               "'public.pipeline_job') AND attname = 'reservation_intake_id' AND NOT attisdropped)",
    "20261208_02_document_archive_pin": "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass("
                                        "'public.document_version') AND conname = 'chk_document_version_archive_pin')",
    "20261208_04_pipeline_intake_audit": (
        "SELECT to_regprocedure('public.fn_guard_pipeline_intake_link()') IS NOT NULL"
        " AND pg_get_functiondef('public.fn_guard_pipeline_intake_link()'::regprocedure) LIKE '%reconcile%'"
        " AND to_regprocedure('public.v21_guard_audit_action()') IS NOT NULL"
        " AND pg_get_functiondef('public.v21_guard_audit_action()'::regprocedure) LIKE '%''doc_upload'', ''acl_denied''%'"
    ),
    "20261209_01_review_task_update_grant": (
        "SELECT has_column_privilege('rag_app', 'public.review_task', 'status', 'UPDATE')"
        " AND has_column_privilege('rag_app', 'public.review_task', 'decided_by', 'UPDATE')"
        " AND has_column_privilege('rag_app', 'public.review_task', 'decision_note', 'UPDATE')"
        " AND has_column_privilege('rag_app', 'public.review_task', 'decided_at', 'UPDATE')"
    ),
    "20261209_02_pipeline_job_result_select_grant": (
        "SELECT has_table_privilege('rag_app', 'public.pipeline_job_result', 'SELECT')"
    ),
    "20261209_03_settings": (
        "SELECT to_regclass('public.system_setting') IS NOT NULL"
        " AND to_regclass('public.pack_eval_run') IS NOT NULL"
        " AND has_column_privilege('rag_app', 'public.department', 'ojt_questions_json', 'UPDATE')"
    ),
    "20261210_01_document_workflow_review": (
        "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass('public.document')"
        " AND conname = 'chk_document_review_reason')"
        " AND EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.document_intake')"
        " AND attname = 'requires_review' AND NOT attisdropped)"
        " AND EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.pipeline_job')"
        " AND attname = 'reservation_requires_review' AND NOT attisdropped)"
        " AND has_column_privilege('rag_pipeline', 'public.pipeline_job', 'reservation_requires_review', 'UPDATE')"
    ),
    "20261220_01_ingest_accepted_scope": (
        "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass('public.pipeline_job')"
        " AND conname = 'chk_pipeline_job_accepted_scope')"
    ),
    "20261220_02_audit_policy_ojt_actions": (
        "SELECT pg_get_functiondef('public.v21_guard_audit_action()'::regprocedure)"
        " LIKE '%''policy_update'',''ojt_update'',''golden_export''%'"
    ),
    "20261221_01_rag_app_feedback_ontology_update": (
        "SELECT has_column_privilege('rag_app', 'public.answer_feedback', 'review_status', 'UPDATE')"
        " AND has_column_privilege('rag_app', 'public.ontology_concept', 'canonical_term', 'UPDATE')"
    ),
    "20261223_01_retention_policy": "SELECT to_regprocedure('public.fn_purge_pipeline_job_results()') IS NOT NULL",
    "20261223_02_system_setting_checks": (
        "SELECT count(*) >= 9 FROM pg_constraint WHERE conrelid = to_regclass('public.system_setting')"
        " AND conname LIKE 'chk\\_system\\_setting\\_%' AND convalidated"
    ),
    "20261223_05_stored_value_checks": (
        "SELECT count(*) = 10 FROM pg_constraint WHERE conname IN ('chk_document_allowed_depts_items', 'chk_ontology_concept_synonyms_items',"
        " 'chk_ontology_concept_related_doc_ids_items', 'chk_ontology_concept_allowed_depts_items', 'chk_review_task_payload_object',"
        " 'chk_knowledge_assertion_condition_object', 'chk_pipeline_job_reservation_warnings_items',"
        " 'chk_pipeline_job_restore_payload_object', 'chk_document_intake_warnings_items', 'chk_pipeline_checkpoint_metadata_object')"
        " AND convalidated"
    ),
    "20261225_01_request_limits_check": (
        "SELECT count(*) = 2 FROM pg_constraint WHERE conrelid = to_regclass('public.system_setting') AND convalidated"
        " AND conname IN ('chk_system_setting_request_limits', 'chk_system_setting_qa_history')"
    ),
    "20261225_02_scheduled_jobs": (
        "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass('public.system_setting') AND convalidated"
        " AND conname = 'chk_system_setting_document_review_cycle')"
    ),
    "20261225_03_law_sync": "SELECT to_regprocedure('public.fn_purge_law_chunks()') IS NOT NULL",
    "20261226_01_upload_formats": (
        "SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.document_version')"
        " AND attname = 'convert_warnings' AND NOT attisdropped)"
    ),
    "20261226_03_narrow_document_access": (
        "SELECT to_regprocedure('public.fn_narrow_document_access(character varying,text,text[])') IS NOT NULL"
    ),
    "20261226_04_answer_record": "SELECT to_regclass('public.answer_run') IS NOT NULL",
    "20261227_01_document_permissions": "SELECT to_regprocedure('public.fn_check_setting_document_permissions(jsonb)') IS NOT NULL",
    "20261227_02_upload_review_permissions": "SELECT to_regprocedure('public.fn_check_setting_upload_review_permissions(jsonb)') IS NOT NULL",
    "20261227_03_admin_without_extra_depts": (
        "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass('public.user_account')"
        " AND conname = 'chk_user_account_admin_without_extra_depts')"
    ),
    "20261227_04_document_view_permissions": "SELECT to_regprocedure('public.fn_check_setting_document_view_permissions(jsonb)') IS NOT NULL",
    "20261227_05_account_roles": "SELECT to_regclass('public.account_role') IS NOT NULL",
    "20261227_06_doc_align": "SELECT NOT has_any_column_privilege('rag_pipeline', 'public.ontology_concept', 'UPDATE')",
    "20261227_07_feature_permissions": "SELECT to_regprocedure('public.fn_check_setting_feature_permissions(jsonb)') IS NOT NULL",
    "20261227_08_answer_rules": "SELECT to_regprocedure('public.fn_check_setting_answer_texts(jsonb)') IS NOT NULL",
    "20261227_09_lineage_tables": "SELECT to_regclass('public.doc_lineage_event') IS NOT NULL",
    "20261227_10_search_tuning": "SELECT to_regprocedure('public.fn_check_setting_search_tuning(jsonb)') IS NOT NULL",
    "20261227_11_original_gone": (
        "SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.document_intake')"
        " AND attname = 'original_gone_at' AND NOT attisdropped)"
    ),
    "20261228_01_quarter_kst": "SELECT prosrc LIKE '%Asia/Seoul%' FROM pg_proc WHERE oid = 'public.fn_ensure_next_quarter_partitions()'::regprocedure",
    "20261228_02_batch_checkpoint": "SELECT has_table_privilege('rag_batch', 'public.pipeline_checkpoint', 'INSERT, UPDATE')",
    "20261228_03_model_artifact": "SELECT to_regclass('public.model_artifact') IS NOT NULL",
    "20261228_04_answer_label": "SELECT to_regprocedure('public.fn_answer_candidates(text)') IS NOT NULL",
    "20261228_05_model_gate": "SELECT to_regprocedure('public.fn_check_setting_model_gate(jsonb)') IS NOT NULL",
    "20261228_06_training_data": "SELECT to_regprocedure('public.fn_training_answers()') IS NOT NULL",
    "20261229_01_offboarding_purge": "SELECT to_regclass('public.offboarding_purge') IS NOT NULL",
    "20261230_01_candidate_extraction": "SELECT to_regprocedure('public.fn_check_setting_candidate_extraction(jsonb)') IS NOT NULL",
    "20261230_02_llm_term_access": "SELECT to_regprocedure('public.fn_term_has_old_words(text,uuid)') IS NOT NULL",
    "20261231_01_embedding_swap": "SELECT to_regprocedure('public.fn_stored_embedding_model()') IS NOT NULL",
    "20261231_02_account_end_date": "SELECT to_regprocedure('public.fn_deactivate_expired_accounts()') IS NOT NULL",
    "20261231_03_archive_pin_intake_read": "SELECT has_column_privilege('rag_app', 'public.document_intake', 'via', 'SELECT')",
    "20261231_04_account_access": "SELECT to_regprocedure('public.fn_check_setting_dept_grants(jsonb)') IS NOT NULL",
    "20261231_05_knowledge": "SELECT to_regprocedure('public.fn_check_setting_document_conflicts(jsonb)') IS NOT NULL",
    "20261231_06_document_entry": "SELECT to_regprocedure('public.fn_check_setting_builder_limits(jsonb)') IS NOT NULL",
    "20261231_07_answer_llm_version": "SELECT prosrc LIKE '%''policy'', ''llm''%' FROM pg_proc WHERE oid = to_regprocedure('public.fn_is_answer_run(jsonb)')",
    "20261231_08_capture": "SELECT to_regprocedure('public.fn_check_setting_capture(jsonb)') IS NOT NULL",
    "20261231_09_scan": "SELECT to_regprocedure('public.fn_check_setting_scan(jsonb)') IS NOT NULL",
    "20261231_10_company_words": "SELECT to_regprocedure('public.fn_check_setting_question_words(jsonb)') IS NOT NULL",
    "20261231_11_index_profile": "SELECT to_regprocedure('public.fn_check_setting_index_profile(jsonb)') IS NOT NULL",
    "20261231_12_pii_review": "SELECT to_regprocedure('public.fn_hide_rejected_text()') IS NOT NULL",
    "20261231_13_pii_and_copy_ban": "SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.document_pii_finding') AND attname = 'score' AND NOT attisdropped)",
}
FORMATS = "20261226_01_upload_formats"
# 소유자 역할로 넣는 증분(소유자 확인 문이 지금 함수 · 표의 소유자 = 실행 역할을 봄)
OWNER_INCREMENTS = ("20261208_04_pipeline_intake_audit", "20261220_02_audit_policy_ojt_actions", "20261223_01_retention_policy",
                    "20261223_02_system_setting_checks", "20261223_05_stored_value_checks",
                    "20261225_01_request_limits_check", "20261225_02_scheduled_jobs", "20261225_03_law_sync", FORMATS,
                    "20261226_03_narrow_document_access", "20261226_04_answer_record", "20261227_01_document_permissions",
                    "20261227_02_upload_review_permissions", "20261227_03_admin_without_extra_depts", "20261227_04_document_view_permissions",
                    "20261227_05_account_roles", "20261227_06_doc_align", "20261227_07_feature_permissions", "20261227_08_answer_rules",
                    "20261227_09_lineage_tables", "20261227_10_search_tuning", "20261227_11_original_gone", "20261228_01_quarter_kst",
                    "20261228_02_batch_checkpoint", "20261228_03_model_artifact", "20261228_04_answer_label", "20261228_05_model_gate",
                    "20261228_06_training_data", "20261229_01_offboarding_purge", "20261230_01_candidate_extraction", "20261230_02_llm_term_access",
                    "20261231_01_embedding_swap", "20261231_02_account_end_date", "20261231_03_archive_pin_intake_read",
                    "20261231_04_account_access", "20261231_05_knowledge", "20261231_06_document_entry", "20261231_07_answer_llm_version",
                    "20261231_08_capture", "20261231_09_scan", "20261231_10_company_words",
                    "20261231_11_index_profile", "20261231_12_pii_review", "20261231_13_pii_and_copy_ban")
SETTING_CHECKS = "20261223_02_system_setting_checks"
VALUE_CHECKS = "20261223_05_stored_value_checks"
LIMIT_CHECKS = "20261225_01_request_limits_check"


async def own_partitions(conn, owner: str) -> None:
    for row in await conn.fetch("SELECT c.oid::regclass::text AS name FROM pg_class c WHERE c.oid = 'auth_audit_log'::regclass"
                                " OR c.oid IN (SELECT inhrelid FROM pg_inherits WHERE inhparent = 'auth_audit_log'::regclass)"):
        await conn.execute(f'ALTER TABLE {row["name"]} OWNER TO "{owner}"')


async def apply_increment(conn, name: str) -> bool:
    """증분이 기준 DB 에 없을 때만 소유자 연결로 넣음. 넣었으면 True."""
    if await conn.fetchval(INCREMENTS[name]):
        return False
    if name == "20261208_03_api_rate_limits":
        # 22차 회신 5-1: api_rate 스키마와 USAGE 권한은 DBA 가 미리 만듦
        await conn.execute(
            "CREATE SCHEMA IF NOT EXISTS api_rate;"
            " REVOKE ALL ON SCHEMA api_rate FROM PUBLIC;"
            " GRANT USAGE ON SCHEMA api_rate TO rag_app, rag_pipeline, rag_batch;"
        )
    if name in OWNER_INCREMENTS:  # 바꾸는 함수 · 제약을 더하는 표의 소유자로 넣음
        if name in (SETTING_CHECKS, VALUE_CHECKS, LIMIT_CHECKS):
            table = "ontology_concept" if name == VALUE_CHECKS else "system_setting"
            owner_role = await conn.fetchval(f"SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'public.{table}'::regclass")
        else:
            owner_role = await conn.fetchval(
                "SELECT pg_get_userbyid(proowner) FROM pg_catalog.pg_proc WHERE oid = $1::regprocedure",
                "public.fn_purge_doc_chunks(varchar)" if name == "20261223_01_retention_policy"
                else "public.fn_guard_pipeline_intake_link()",
            )
        sql = (MIGRATIONS / f"{name}.sql").read_text(encoding="utf-8")
        async with conn.transaction():
            if owner_role:
                quoted = owner_role.replace('"', '""')
                if name == "20261223_01_retention_policy":
                    # 서버는 20261209_03 을 이 역할이 넣어 system_setting 소유자가 같음. 도우미는 postgres 로 넣었으므로 맞춤
                    await conn.execute(f'ALTER TABLE public.system_setting OWNER TO "{quoted}"')
                if name in ("20261228_01_quarter_kst", "20261231_02_account_end_date"):  # 서버는 rag-v2.4.8.prepare.sql 이 감사 표의 주인을 옮김
                    await own_partitions(conn, quoted)
                if name == "20261229_01_offboarding_purge":  # 서버는 rag-v2.4.31.prepare.sql 이 줌
                    await conn.execute("GRANT SELECT (user_id, login_id, email, employee_no, status) ON public.user_account TO rag_pipeline")
                if name == VALUE_CHECKS:
                    # 서버는 20261209_01 전에 review_task 를 이 역할로 옮김(rag-v2.4.2.prepare.sql). 기준 덤프는 postgres 라 맞춤
                    await conn.execute(f'ALTER TABLE public.review_task OWNER TO "{quoted}"')
                await conn.execute(f'SET LOCAL ROLE "{quoted}"')
            await conn.execute(sql)
        return True
    await conn.execute((MIGRATIONS / f"{name}.sql").read_text(encoding="utf-8"))
    return True


async def drop_setting_checks(conn, *keys: str) -> None:
    """증분 20261223_02 전 DB 흉내: 이 격리 DB 에서만 키의 CHECK 를 뺌. DB 에 직접 넣은 틀린 값을 앱이 어떻게 읽는지 보는 시험용."""
    for key in keys:
        await conn.execute(f'ALTER TABLE public.system_setting DROP CONSTRAINT IF EXISTS "chk_system_setting_{key}"')

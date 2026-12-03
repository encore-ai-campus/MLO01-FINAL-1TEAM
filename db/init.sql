-- =============================================================================
-- [MLO_01_FINAL] 정보지식플랫폼(데이터베이스: rag) PostgreSQL 17+ 통합 초기화 스크립트 (init_v2.1.sql)
-- 작성/관리: 역할 1 (PM · DBA 메인)
-- 아키텍처 기준: 04_레이크하우스_및_DB_ERD_설계서_v2.1.md (4주차 코어 8 + 확장 8 = 16테이블)
--              + 회신서 14·15차(파이프라인 단순화 안 1 · 보안/감사 9항목 · uploaded_by · 마스킹/적재계정·키 확정 v2.1)
--   * 기존 init.sql(v1.12), init_v2.0.sql, init_v2.0.1.sql은 보존하고 v2.1 16테이블 통합 DDL을 반영함
-- 주요 v2.1 변경:
--   1. Delta Lake(bronze_raw_input, silver_document_content) 제거 → PG document_ingest_queue 신설(FOR UPDATE SKIP LOCKED)
--      및 document_version(pii_masked_count, chunk_archive_uri, uploaded_by) + S3 N-2 JSON(<bucket>/content/<version_id>.json) 전환
--   2. auth_audit_log 27종 액션 명세(reactivate·role_dept_change 유지 + dict_update·relation_type_update·doc_view·doc_upload·audit_log_view 추가)
--   3. 16개 논리 테이블 + 8개 분기 파티션 = 총 24개 CREATE TABLE IF NOT EXISTS, 3계정(rag_app/rag_pipeline/rag_batch) 권한 분리
-- =============================================================================

BEGIN;

-- 0. 데이터베이스 시간대 및 필수 확장 모듈 활성화
-- (KST 날짜 기본값 CURRENT_DATE 보장을 위해 DB 생성 직후 실행 권장: ALTER DATABASE rag SET timezone = 'Asia/Seoul';)
SET TIME ZONE 'Asia/Seoul';
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pg_textsearch;
-- [조건부] Apache AGE는 5W 초(12/15 중간 점검일) 5대 사전 확인 통과 시 별도 마이그레이션으로 활성화 (CREATE EXTENSION IF NOT EXISTS age;)

-- 0-1. updated_at 자동 갱신 트리거 함수
CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- =============================================================================
-- [1단계 · 4주차 코어 8테이블] 조직 · 인증 · 문서 상태 · 적재 큐 · 검색 청크 · 사전/개념
-- =============================================================================

-- 1. department — 부서 및 임시 조직 마스터 (8W 확장 컬럼 mission_profile/focus_concept_ids/pack_labels_json 선반영)
CREATE TABLE IF NOT EXISTS department (
    dept_code VARCHAR(32) PRIMARY KEY,
    default_name VARCHAR(64) NOT NULL,
    layer_group VARCHAR(32) NOT NULL CHECK (layer_group IN ('common', 'admin', 'business', 'tf')),
    ad_group_name VARCHAR(128),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    mission_profile TEXT,
    focus_concept_ids TEXT[] NOT NULL DEFAULT '{}',
    ojt_questions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    pack_labels_json JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- 2. user_account — 사용자 계정 및 RBAC (동적 부서 수용: 10개 부서 하드코딩 CHECK 해제)
CREATE TABLE IF NOT EXISTS user_account (
    user_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email VARCHAR(128) UNIQUE NOT NULL,
    employee_no VARCHAR(50),
    auth_provider VARCHAR(16) NOT NULL DEFAULT 'local' CHECK (auth_provider IN ('local', 'ad')),
    password_hash TEXT,
    external_ad_id VARCHAR(128),
    name VARCHAR(64) NOT NULL,
    requested_dept_code VARCHAR(32) REFERENCES department(dept_code),
    dept_code VARCHAR(32) REFERENCES department(dept_code),
    extra_depts TEXT[] NOT NULL DEFAULT '{}' CHECK (
        NOT ('PUBLIC' = ANY(extra_depts)) AND NOT ('ALL_EMP' = ANY(extra_depts))
    ),
    role VARCHAR(32) NOT NULL DEFAULT 'employee' CHECK (role IN ('admin', 'dept_manager', 'employee', 'new_hire')),
    status VARCHAR(32) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'revision_requested', 'rejected', 'active', 'inactive')),
    approved_by UUID REFERENCES user_account(user_id),
    approved_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_account_dept_status ON user_account (dept_code, status);
CREATE INDEX IF NOT EXISTS idx_user_account_extra_depts_gin ON user_account USING gin (extra_depts);

DROP TRIGGER IF EXISTS trg_user_account_updated_at ON user_account;
CREATE TRIGGER trg_user_account_updated_at
BEFORE UPDATE ON user_account FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

-- 3. auth_audit_log — 보안·인증·권한·사전·열람·업로드 감사 로그 (분기 파티션 · PG 4분기 → S3 Parquet 3년 WORM 보관)
CREATE TABLE IF NOT EXISTS auth_audit_log (
    log_id UUID DEFAULT gen_random_uuid(),
    actor_user_id UUID REFERENCES user_account(user_id) ON DELETE SET NULL,
    target_user_id UUID,
    action VARCHAR(32) NOT NULL, -- signup | approve | deactivate | reactivate | role_dept_change | login | acl_denied | signup_revision_requested | signup_reject | doc_approve | doc_reject | doc_unpublish | doc_verify | doc_extend | doc_expire | doc_reactivate | doc_acl_update | doc_acl_rollback | doc_rollback | review_revoke | builder_publish | pack_switch | dict_update | relation_type_update | doc_view | doc_upload | audit_log_view
    detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ip_address VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (log_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE TABLE IF NOT EXISTS auth_audit_log_2026_q4 PARTITION OF auth_audit_log FOR VALUES FROM ('2026-10-01T00:00:00Z') TO ('2027-01-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS auth_audit_log_2027_q1 PARTITION OF auth_audit_log FOR VALUES FROM ('2027-01-01T00:00:00Z') TO ('2027-04-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS auth_audit_log_2027_q2 PARTITION OF auth_audit_log FOR VALUES FROM ('2027-04-01T00:00:00Z') TO ('2027-07-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS auth_audit_log_default PARTITION OF auth_audit_log DEFAULT;

CREATE INDEX IF NOT EXISTS idx_auth_audit_log_action_created ON auth_audit_log (action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_auth_audit_log_actor ON auth_audit_log (actor_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_auth_audit_log_target ON auth_audit_log (target_user_id, action, created_at DESC);

-- 4. document — 문서 마스터 (A~D 보안 · 단일 current_version_id 포인터 · replaced_by_doc_id · 동적 부서)
CREATE TABLE IF NOT EXISTS document (
    doc_id VARCHAR(64) PRIMARY KEY,
    title VARCHAR(255) NOT NULL,
    doc_type VARCHAR(32) NOT NULL CHECK (doc_type IN ('official_policy', 'standard_template', 'ojt_guide', 'benchmark_reference')),
    source_tier SMALLINT NOT NULL DEFAULT 1 CHECK (source_tier IN (1, 2)),
    knowledge_pack VARCHAR(32) NOT NULL DEFAULT 'it_service' CHECK (knowledge_pack IN ('base', 'it_service', 'ecommerce', 'benchmark')),
    dept_owner VARCHAR(32) NOT NULL REFERENCES department(dept_code),
    security_level CHAR(1) NOT NULL DEFAULT 'C' CHECK (security_level IN ('A', 'B', 'C', 'D')),
    allowed_depts TEXT[] NOT NULL DEFAULT '{ALL_EMP}' CHECK (
        cardinality(allowed_depts) >= 1
        AND NOT ('PUBLIC' = ANY(allowed_depts) AND cardinality(allowed_depts) > 1)
        AND NOT ('ALL_EMP' = ANY(allowed_depts) AND cardinality(allowed_depts) > 1)
    ),
    classification_method VARCHAR(32) NOT NULL DEFAULT 'manual_frontmatter' CHECK (classification_method IN ('manual_frontmatter', 'auto_dict_rule')),
    is_admin_review_needed BOOLEAN NOT NULL DEFAULT FALSE,
    review_reason VARCHAR(32) CHECK (review_reason IN ('low_confidence', 'sensitive_dept', 'quarterly_overdue')),
    is_discoverable BOOLEAN NOT NULL DEFAULT FALSE,
    replaced_by_doc_id VARCHAR(64) REFERENCES document(doc_id), -- [6W 확장 선반영]
    sync_quarter VARCHAR(16) NOT NULL DEFAULT '2026-Q4',
    last_verified_at TIMESTAMPTZ,
    current_version_id UUID, -- 현행 active 버전 포인터 (미승인 pending_review/rejected/폐기 시 NULL)
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_security_level_discoverable CHECK (NOT (security_level = 'A' AND is_discoverable = TRUE)),
    CONSTRAINT chk_security_level_dept CHECK (NOT (security_level = 'B' AND ('PUBLIC' = ANY(allowed_depts) OR 'ALL_EMP' = ANY(allowed_depts)))),
    CONSTRAINT chk_security_level_public CHECK (NOT (security_level = 'D' AND allowed_depts <> ARRAY['PUBLIC']::text[])),
    CONSTRAINT chk_security_level_emp CHECK (NOT (security_level = 'C' AND allowed_depts <> ARRAY['ALL_EMP']::text[]))
);

CREATE INDEX IF NOT EXISTS idx_document_allowed_depts_gin ON document USING gin (allowed_depts);
CREATE INDEX IF NOT EXISTS idx_document_pack_sec ON document (knowledge_pack, security_level, dept_owner);
CREATE INDEX IF NOT EXISTS idx_document_active_search ON document (knowledge_pack, doc_type, source_tier, doc_id, current_version_id)
    WHERE current_version_id IS NOT NULL;

DROP TRIGGER IF EXISTS trg_document_updated_at ON document;
CREATE TRIGGER trg_document_updated_at
BEFORE UPDATE ON document FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

-- 5. document_version — 버전 이력 및 원문 (단일 version_status · 이전자료 PG FTS · v2.1 마스킹 건수 및 S3 N-2 JSON 경로)
CREATE TABLE IF NOT EXISTS document_version (
    version_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_id VARCHAR(64) NOT NULL REFERENCES document(doc_id) ON DELETE CASCADE,
    doc_version VARCHAR(32) NOT NULL,
    sync_quarter VARCHAR(16) NOT NULL DEFAULT '2026-Q4',
    source_origin VARCHAR(32) NOT NULL DEFAULT 'pipeline' CHECK (source_origin IN ('pipeline', 'builder')), -- [6W 확장 선반영]
    uploaded_by UUID REFERENCES user_account(user_id) ON DELETE SET NULL, -- [v2.1 회신 15차] 버전 등록자 영구 추적(Pack/시드는 NULL 허용)
    snapshot_uri TEXT, -- [6W 확장 선반영]
    raw_markdown TEXT NOT NULL,
    pii_masked_count INTEGER NOT NULL DEFAULT 0, -- [v2.1] Silver 제거 대체: 가린 민감정보 건수
    chunk_archive_uri TEXT, -- [v2.1] S3 단순 JSON(<bucket>/content/<version_id>.json) 비동기 저장 URI (N-2 역추적)
    content_hash VARCHAR(64) NOT NULL,
    version_status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (version_status IN ('active', 'pending_review', 'archived', 'rejected')),
    effective_from DATE NOT NULL DEFAULT CURRENT_DATE,
    effective_to DATE,
    source_org VARCHAR(128),
    source_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (doc_id, doc_version)
);

CREATE INDEX IF NOT EXISTS idx_document_version_doc_status ON document_version (doc_id, version_status);
CREATE INDEX IF NOT EXISTS idx_document_version_raw_fts ON document_version USING gin (to_tsvector('simple', raw_markdown))
    WHERE version_status = 'archived';
CREATE INDEX IF NOT EXISTS idx_document_version_archived_trgm ON document_version USING gin (raw_markdown gin_trgm_ops)
    WHERE version_status = 'archived';

-- 5-1. document_ingest_queue — [v2.1 신설] 사내 문서·빌더 적재 작업 큐 (구 Delta bronze_raw_input 대체 · FOR UPDATE SKIP LOCKED 다중 워커 소비)
CREATE TABLE IF NOT EXISTS document_ingest_queue (
    raw_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_lineage_key VARCHAR(128) NOT NULL,
    sync_quarter VARCHAR(16) NOT NULL DEFAULT '2026-Q4',
    source_type VARCHAR(32) NOT NULL CHECK (source_type IN ('official_policy', 'standard_template', 'ojt_guide', 'benchmark', 'builder')),
    object_uri TEXT NOT NULL,
    object_version_id VARCHAR(128),
    file_hash VARCHAR(64) NOT NULL,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    process_status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK (process_status IN ('pending', 'processing', 'processed', 'failed', 'skipped')),
    error_message TEXT,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    version_id UUID REFERENCES document_version(version_id) ON DELETE SET NULL,
    uploaded_by UUID REFERENCES user_account(user_id) ON DELETE SET NULL, -- [v2.1 회신 15차] 접수 시점 업로더 ID (워커가 document_version.uploaded_by로 승계)
    UNIQUE (object_uri, object_version_id)
);

CREATE INDEX IF NOT EXISTS idx_document_ingest_queue_pending
    ON document_ingest_queue (doc_lineage_key, ingested_at ASC)
    WHERE process_status = 'pending';
CREATE INDEX IF NOT EXISTS idx_document_ingest_queue_status
    ON document_ingest_queue (process_status, ingested_at DESC);

-- 6. chunk — 하이브리드 검색 청크 (HALFVEC 1024 + pg_textsearch BM25)
CREATE TABLE IF NOT EXISTS chunk (
    chunk_id VARCHAR(128) PRIMARY KEY,
    doc_id VARCHAR(64) NOT NULL REFERENCES document(doc_id) ON DELETE CASCADE,
    version_id UUID NOT NULL REFERENCES document_version(version_id) ON DELETE CASCADE,
    chunk_index INT NOT NULL,
    section_path TEXT NOT NULL,
    content TEXT NOT NULL,
    tsv TSVECTOR NOT NULL,
    embedding HALFVEC(1024) NOT NULL,
    concept_ids TEXT[] NOT NULL DEFAULT '{}',
    applied_dict_version VARCHAR(32) NOT NULL DEFAULT 'v1.0'
);

CREATE INDEX IF NOT EXISTS idx_chunk_doc_version ON chunk (doc_id, version_id);
CREATE INDEX IF NOT EXISTS idx_chunk_version_doc ON chunk (version_id, doc_id);
CREATE INDEX IF NOT EXISTS idx_chunk_embedding_hnsw ON chunk USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);
CREATE INDEX IF NOT EXISTS idx_chunk_tsv_gin ON chunk USING gin (tsv);
CREATE INDEX IF NOT EXISTS idx_chunk_concepts_gin ON chunk USING gin (concept_ids);

CREATE OR REPLACE FUNCTION tsv_to_text(t tsvector) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT coalesce(string_agg(u.lexeme, ' ' ORDER BY p), '')
  FROM unnest(t) AS u, unnest(u.positions) AS p
$$;

CREATE INDEX IF NOT EXISTS idx_chunk_bm25 ON chunk USING bm25 (tsv_to_text(tsv))
  WITH (text_config = 'simple', k1 = 1.2, b = 0.75);

-- 7. ontology_concept — 온톨로지 개념(TBox) + 용어/동의어 사전 통합 마스터 (4주차 코어 · A제외/B비노출)
CREATE TABLE IF NOT EXISTS ontology_concept (
    concept_id VARCHAR(64) PRIMARY KEY,
    dict_version VARCHAR(32) NOT NULL DEFAULT 'v2.1',
    schema_version VARCHAR(32) NOT NULL DEFAULT 'v2.1',
    canonical_term VARCHAR(128) NOT NULL,
    synonyms TEXT[] NOT NULL DEFAULT '{}',
    term_type VARCHAR(32) NOT NULL DEFAULT 'jargon' CHECK (term_type IN ('policy', 'form', 'process', 'jargon')),
    dept_owner VARCHAR(32) REFERENCES department(dept_code),
    parent_concept_id VARCHAR(64) REFERENCES ontology_concept(concept_id),
    related_doc_ids TEXT[] NOT NULL DEFAULT '{}',
    description TEXT NOT NULL,
    knowledge_pack VARCHAR(32) NOT NULL DEFAULT 'base' CHECK (knowledge_pack IN ('base', 'it_service', 'ecommerce', 'benchmark')),
    source_type VARCHAR(20) NOT NULL DEFAULT 'manual' CHECK (source_type IN ('pack', 'manual', 'llm_approved')),
    source_doc_id VARCHAR(64) REFERENCES document(doc_id),
    security_level CHAR(1) NOT NULL DEFAULT 'C' CHECK (security_level IN ('B', 'C', 'D')), -- A급 파생 용어 저장 금지 (트리거 이중 차단)
    allowed_depts TEXT[] NOT NULL DEFAULT '{ALL_EMP}',
    status VARCHAR(20) NOT NULL DEFAULT 'approved' CHECK (status IN ('candidate', 'approved', 'revoked')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT chk_ontology_concept_acl_b CHECK (NOT (security_level = 'B' AND ('PUBLIC' = ANY(allowed_depts) OR 'ALL_EMP' = ANY(allowed_depts)))),
    CONSTRAINT chk_ontology_concept_acl_c CHECK (NOT (security_level = 'C' AND allowed_depts <> ARRAY['ALL_EMP']::text[])),
    CONSTRAINT chk_ontology_concept_acl_d CHECK (NOT (security_level = 'D' AND allowed_depts <> ARRAY['PUBLIC']::text[]))
);

CREATE INDEX IF NOT EXISTS idx_ontology_concept_synonyms_gin ON ontology_concept USING gin (synonyms);
CREATE INDEX IF NOT EXISTS idx_ontology_concept_canonical_term ON ontology_concept (canonical_term);
CREATE INDEX IF NOT EXISTS idx_ontology_concept_acl_status ON ontology_concept USING gin (allowed_depts);

-- =============================================================================
-- [2단계 · 5~8주차 확장 +8테이블 선반영] 피드백 · 관계 · 지식 · 법령 · 검수 · 제어
-- =============================================================================

-- 8. answer_feedback — 답변 피드백 (분기 파티션 · PG 4분기 → S3 Parquet 3년 보관)
CREATE TABLE IF NOT EXISTS answer_feedback (
    feedback_id UUID DEFAULT gen_random_uuid(),
    user_id UUID REFERENCES user_account(user_id) ON DELETE SET NULL,
    dept_code VARCHAR(32) REFERENCES department(dept_code),
    knowledge_pack VARCHAR(32) NOT NULL DEFAULT 'it_service',
    query_text TEXT NOT NULL,
    answer_snapshot TEXT,
    cited_chunk_ids TEXT[] NOT NULL DEFAULT '{}',
    cited_version_ids UUID[] NOT NULL DEFAULT '{}',
    feedback_type VARCHAR(32) NOT NULL CHECK (feedback_type IN ('like', 'error_report', 'revision_request')),
    comment TEXT,
    review_status VARCHAR(32) NOT NULL DEFAULT 'open' CHECK (review_status IN ('open', 'in_review', 'resolved', 'dismissed')),
    resolved_by UUID REFERENCES user_account(user_id) ON DELETE SET NULL,
    resolution_note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ,
    PRIMARY KEY (feedback_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE TABLE IF NOT EXISTS answer_feedback_2026_q4 PARTITION OF answer_feedback FOR VALUES FROM ('2026-10-01T00:00:00Z') TO ('2027-01-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS answer_feedback_2027_q1 PARTITION OF answer_feedback FOR VALUES FROM ('2027-01-01T00:00:00Z') TO ('2027-04-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS answer_feedback_2027_q2 PARTITION OF answer_feedback FOR VALUES FROM ('2027-04-01T00:00:00Z') TO ('2027-07-01T00:00:00Z');
CREATE TABLE IF NOT EXISTS answer_feedback_default PARTITION OF answer_feedback DEFAULT;

CREATE INDEX IF NOT EXISTS idx_answer_feedback_status_created ON answer_feedback (review_status, created_at DESC);

-- 9. ontology_relation_type — 온톨로지 관계 유형 스키마 (RBox · 5W 백엔드 등록 로직 대상)
CREATE TABLE IF NOT EXISTS ontology_relation_type (
    relation_type VARCHAR(64) PRIMARY KEY,
    domain_concept_id VARCHAR(64) REFERENCES ontology_concept(concept_id),
    range_concept_id VARCHAR(64) REFERENCES ontology_concept(concept_id),
    description TEXT NOT NULL,
    is_symmetric BOOLEAN NOT NULL DEFAULT FALSE,
    schema_version VARCHAR(32) NOT NULL DEFAULT 'v2.1',
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

-- 10. knowledge_assertion — 개체·관계·근거청크배열·출처 ACL 일체형 지식 테이블 (5W · PG CTE / 조건부 AGE)
CREATE TABLE IF NOT EXISTS knowledge_assertion (
    assertion_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    subject_key VARCHAR(64) NOT NULL,
    subject_name VARCHAR(128) NOT NULL,
    subject_concept_id VARCHAR(64) REFERENCES ontology_concept(concept_id),
    relation_type VARCHAR(64) NOT NULL REFERENCES ontology_relation_type(relation_type),
    object_key VARCHAR(64) NOT NULL,
    object_name VARCHAR(128) NOT NULL,
    object_concept_id VARCHAR(64) REFERENCES ontology_concept(concept_id),
    object_reference_code VARCHAR(64),
    condition_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_doc_id VARCHAR(64) NOT NULL REFERENCES document(doc_id),
    evidence_version_id UUID REFERENCES document_version(version_id),
    evidence_chunk_ids TEXT[] NOT NULL DEFAULT '{}',
    clause_ref VARCHAR(128),
    security_level CHAR(1) NOT NULL DEFAULT 'C' CHECK (security_level IN ('B', 'C', 'D')),
    allowed_depts TEXT[] NOT NULL DEFAULT '{ALL_EMP}',
    source_type VARCHAR(20) NOT NULL DEFAULT 'rule' CHECK (source_type IN ('rule', 'manual', 'llm_approved')),
    status VARCHAR(20) NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate', 'approved', 'revoked')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    approved_by UUID REFERENCES user_account(user_id),
    approved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_knowledge_assertion_acl_b CHECK (NOT (security_level = 'B' AND ('PUBLIC' = ANY(allowed_depts) OR 'ALL_EMP' = ANY(allowed_depts)))),
    CONSTRAINT chk_knowledge_assertion_acl_c CHECK (NOT (security_level = 'C' AND allowed_depts <> ARRAY['ALL_EMP']::text[])),
    CONSTRAINT chk_knowledge_assertion_acl_d CHECK (NOT (security_level = 'D' AND allowed_depts <> ARRAY['PUBLIC']::text[]))
);

CREATE INDEX IF NOT EXISTS idx_knowledge_assertion_walk ON knowledge_assertion (subject_key, status, is_active, relation_type);
CREATE INDEX IF NOT EXISTS idx_knowledge_assertion_acl ON knowledge_assertion USING gin (allowed_depts);
CREATE INDEX IF NOT EXISTS idx_knowledge_assertion_doc ON knowledge_assertion (source_doc_id, status);
CREATE INDEX IF NOT EXISTS idx_knowledge_assertion_reference ON knowledge_assertion (object_reference_code);

-- 11. law_reference — 법령 시간축·시행일 마스터 (판 메타 1 : N law_chunk · 보조 조회 및 사규 빌더 대조 전용)
CREATE TABLE IF NOT EXISTS law_reference (
    law_version_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_code VARCHAR(64) NOT NULL,
    law_version VARCHAR(32) NOT NULL,
    title VARCHAR(255) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT 'labor_law',
    source_org VARCHAR(128),
    promulgated_date DATE,
    effective_from DATE NOT NULL,
    effective_to DATE,
    source_type VARCHAR(16) NOT NULL DEFAULT 'pack' CHECK (source_type IN ('pack', 'api')),
    raw_uri TEXT,
    content_markdown TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'scheduled', 'repealed')),
    collected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (doc_code, law_version)
);

CREATE INDEX IF NOT EXISTS idx_law_reference_effective ON law_reference (doc_code, status, effective_from, effective_to);

-- 11-1. law_chunk — 법령 조 단위 하이브리드 검색 조각 (KURE-v3 1,024토큰 상한 · 사내 chunk BM25 IDF 오염 격리)
CREATE TABLE IF NOT EXISTS law_chunk (
    law_chunk_id VARCHAR(128) PRIMARY KEY,
    law_version_id UUID NOT NULL REFERENCES law_reference(law_version_id) ON DELETE CASCADE,
    doc_code VARCHAR(64) NOT NULL,
    chunk_index INT NOT NULL,
    section_path TEXT NOT NULL,
    content TEXT NOT NULL,
    tsv TSVECTOR NOT NULL,
    embedding HALFVEC(1024) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_law_chunk_version ON law_chunk (law_version_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_law_chunk_doc_code ON law_chunk (doc_code, law_version_id);
CREATE INDEX IF NOT EXISTS idx_law_chunk_embedding_hnsw ON law_chunk USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);
CREATE INDEX IF NOT EXISTS idx_law_chunk_tsv_gin ON law_chunk USING gin (tsv);
CREATE INDEX IF NOT EXISTS idx_law_chunk_bm25 ON law_chunk USING bm25 (tsv_to_text(tsv))
    WITH (text_config = 'simple', k1 = 1.2, b = 0.75);

-- 12. review_task — 통합 검수 작업함 (5W~)
CREATE TABLE IF NOT EXISTS review_task (
    task_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    task_type VARCHAR(32) NOT NULL CHECK (task_type IN (
        'doc_classify', 'quarterly_overdue', 'knowledge_candidate',
        'dict_candidate', 'ontology_candidate', 'law_impact', 'dept_recommend'
    )),
    target_type VARCHAR(32) NOT NULL,
    target_id VARCHAR(128) NOT NULL,
    target_dept_owner VARCHAR(32) REFERENCES department(dept_code),
    reason TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'revoked')),
    decided_by UUID REFERENCES user_account(user_id),
    decision_note TEXT,
    decided_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_task_queue ON review_task (status, task_type, target_dept_owner, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_review_task_pending ON review_task (task_type, target_type, target_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_review_task_llm_pending ON review_task (task_type, created_at)
    WHERE status = 'pending' AND task_type IN ('knowledge_candidate', 'dict_candidate', 'ontology_candidate');

-- 13. data_sync_log — Pack 설치 및 법령 동기화 통합 이력 (Control)
CREATE TABLE IF NOT EXISTS data_sync_log (
    sync_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    sync_kind VARCHAR(20) NOT NULL CHECK (sync_kind IN ('pack_install', 'law_sync')),
    source_key VARCHAR(64) NOT NULL,
    sync_version VARCHAR(32),
    file_hash VARCHAR(64),
    raw_uri TEXT,
    changed_count INT NOT NULL DEFAULT 0,
    status VARCHAR(20) NOT NULL CHECK (status IN ('installed', 'skipped', 'synced', 'failed')),
    executed_by UUID REFERENCES user_account(user_id),
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 14. pipeline_checkpoint — 배치 · 법령 동기화 · S3 대조 워터마크 (Control)
-- [v2.1] 실시간 사내 문서 적재 위치는 document_ingest_queue.process_status가 담당하며,
--        본 테이블은 법령 동기화·야간 LLM·S3-PG 대조·분기 Parquet 이관 워터마크에 사용(last_bronze_commit_version은 하위호환용 기본값 0 유지)
CREATE TABLE IF NOT EXISTS pipeline_checkpoint (
    pipeline_name VARCHAR(64) PRIMARY KEY,
    last_bronze_commit_version BIGINT NOT NULL DEFAULT 0,
    last_processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    failure_count INT NOT NULL DEFAULT 0,
    last_error TEXT
);

-- =============================================================================
-- [SEED DATA 1] 10개 기본 부서 마스터 + OJT 추천 질문 70선 + mission_profile
-- =============================================================================
INSERT INTO department (dept_code, default_name, layer_group, ad_group_name, is_active, mission_profile, ojt_questions_json, pack_labels_json)
VALUES
('COMMON', '전사 공통', 'common', 'AD_GRP_COMMON', TRUE, '전사 정관·위임전결·전자결재·보안 공통 규정',
 '["입사 첫날 그룹웨어·사내 메신저 로그인과 VPN·2단계 인증(2FA)은 어떤 순서로 설정하나요?", "신입사원이 연차·반차·병가·경조사 휴가를 신청하려면 그룹웨어 어느 메뉴에서 며칠 전까지 올려야 하나요?", "월급날은 매월 며칠이고 수습 기간 중에도 급여가 100% 지급되나요? 급여명세서는 어디서 보나요?", "점심·야근 식대 지원 한도는 얼마이고 법인카드나 개인카드 영수증은 매월 언제까지 정산하나요?", "시차출퇴근 코어타임(11:00~15:00)과 재택근무 신청 조건은 어떻게 되나요?", "회사에서 자주 쓰는 ''품의서'', ''지출결의서(지결)'', ''업무협조전''은 각각 언제 작성하고 어떻게 연결되나요?", "전자결재를 올릴 때 금액이나 계약 중요도에 따라 팀장·본부장·대표이사 전결권은 어떻게 나뉘나요?", "타 부서에 공식 업무 요청을 보낼 때 표준 업무협조전에는 어떤 항목을 빠짐없이 적어야 하나요?"]'::jsonb,
 '{"base": "전사 공통", "it_service": "전사 공통", "ecommerce": "전사 공통"}'::jsonb),
('HR', '인사·노무', 'admin', 'AD_GRP_HR', TRUE, '채용·온보딩·근태휴가·급여보상·평가징계·괴롭힘예방',
 '["수습 3개월 기간 중에도 연차·반차·반반차를 사용할 수 있나요? 당일 연차 사용도 가능한가요?", "몸이 아파서 출근이 어려울 때 일반 병가는 연간 며칠까지 쓸 수 있고 유급인지 무급인지 알려주세요.", "병가로 3일 이상 쉬거나 당일 아침 급하게 병가를 쓸 때 진단서 제출 기준과 보고 절차는 어떻게 되나요?", "본인·가족 경조사 유급휴가 일수와 청첩장·부고장 증빙, 경조금 신청 방법은 무엇인가요?", "예비군·민방위 훈련이나 국가 건강검진, 법원 소환 시 공가 신청 방법과 제출 서류는 무엇인가요?", "신입사원 입사 첫 주에 인사팀에 제출해야 하는 필수 서류(건강검진·보안서약 등) 체크리스트를 알려주세요.", "시차출퇴근 신청 방법과 코어타임, 그리고 재택근무 시 근태 체크 및 화상회의 준수 수칙은 무엇인가요?", "직장 내 괴롭힘·성희롱 등 고충이 발생했을 때 익명 신고 경로와 인사팀의 조사·보호 절차는 어떻게 되나요?", "표준 휴가·병가·경조사·재택근무 신청서 작성 시 사유, 대직자 지정, 증빙 첨부 필수 항목은 무엇인가요?", "부서원이 연봉 테이블이나 인사평가 등급 기준을 물어볼 때 인사팀 문서 접근 권한과 안내 원칙은 무엇인가요?"]'::jsonb,
 '{"base": "인사·노무", "it_service": "인사·노무", "ecommerce": "인사·노무"}'::jsonb),
('FIN', '재무·회계·세무', 'admin', 'AD_GRP_FIN', TRUE, '법인카드정산·지출결의·출장여비·세금계산서·대금지급',
 '["야근 식대나 팀 점심·회식비를 사용할 때 1인당 지원 한도와 영수증에 꼭 적어야 할 내용은 무엇인가요?", "법인카드 사용 후 매월 언제까지 정산해야 하고, 주말·심야·유흥업종 등 사용이 금지되는 기준은 무엇인가요?", "외근 교통비나 국내 출장 시 자차 유류비·KTX·숙박비·일비 상한 기준과 출장 후 정산 기한은 언제까지인가요?", "개인 카드로 업무 비용을 먼저 결제했을 때 환급받을 수 있나요? 지출결의서로 처리하는 조건을 알려주세요.", "지출결의서(지결) 작성 시 반드시 첨부해야 하는 적격 증빙 4종과 매주 마감·송금 일정은 어떻게 되나요?", "매주 화요일 마감 이후 거래처 긴급 대금을 바로 지급해야 할 때 긴급 결제 예외 품의 절차는 어떻게 되나요?", "거래처에 전자세금계산서를 발행 요청하거나 수취할 때 마감일과 필수 확인 사업자 정보는 무엇인가요?", "법인카드·여비 지출결의서 표준 양식에서 비용 계정과목 선택 기준과 반려 빈도가 높은 누락 항목은 무엇인가요?"]'::jsonb,
 '{"base": "재무·회계·세무", "it_service": "재무·회계·세무", "ecommerce": "재무·회계·세무"}'::jsonb),
('LGL', '법무·컴플라이언스', 'admin', 'AD_GRP_LGL', TRUE, '계약사전검토·NDA·법인인감·개인정보위탁·오픈소스라이선스',
 '["타 부서에서 계약서 검토를 요청하기 전에 실무자가 법무팀에 반드시 먼저 물어보거나 구두 합의를 피해야 할 원칙은 무엇인가요?", "법무팀 표준 비밀유지계약서(NDA) 양식을 사용할 때와 상대방 NDA를 받았을 때 검토 절차는 어떻게 다른가요?", "계약서 사전 검토 요청 시 법무팀에 반드시 첨부해야 할 필수 5종 서류와 표준·비표준 검토 기간(SLA)은 며칠인가요?", "비밀유지계약서(NDA) 요청서에 꼭 채워야 하는 별첨 7대 필수 기재 항목(비밀정보 범위·유효기간 등)은 무엇인가요?", "계약서 법무 검토 완료 후 법인인감 날인 신청 절차와 전자서명·종이계약서 사용대장 기록 기준은 무엇인가요?", "제휴사·외주사에 고객 개인정보를 제공하거나 위탁할 때 계약서에 꼭 넣어야 하는 개인정보 보호 조항은 무엇인가요?", "개발·기획 부서가 상용 서비스에 오픈소스(OSS)나 외부 SDK를 넣으려 할 때 법무팀 라이선스 검증 기준은 무엇인가요?"]'::jsonb,
 '{"base": "법무·컴플라이언스", "it_service": "법무·컴플라이언스", "ecommerce": "법무·컴플라이언스"}'::jsonb),
('OPS', '경영운영·총무', 'admin', 'AD_GRP_OPS', TRUE, '구매품의·비교견적·비품자산·출입보안·업무협조전',
 '["사내 공용 비품·도서 구매나 사무실 시설물 수리가 필요할 때 신청 절차와 승인 한도는 어떻게 되나요?", "사내 보안 문서 반출 금지, 출입 보안, 윤리강령 위반이나 시설 안전사고 목격 시 즉시 보고 절차는 어떻게 되나요?", "일반 비품이나 외주 용역 구매품의서를 올릴 때 금액 기준별(100만·1,000만 원 등) 비교견적서 첨부 규칙은 무엇인가요?", "구매품의서 표준 양식에 꼭 적어야 하는 필수 항목(품목·예산계정·검수예정일 등)과 작성 요령을 알려주세요.", "외주·소프트웨어 도입 시 법무(LGL) 검토, 총무(OPS) 구매품의, 재무(FIN) 지출결의는 어떤 순서로 연결하나요?", "타 부서에 시설·자산·계약 협조를 공식 요청할 때 쓰는 표준 업무협조전(STD-OPS-021) 필수 항목은 무엇인가요?", "과거 구버전(v0.9) 구매 규정 대비 현행 규정에서 달라진 점은 무엇이며, 업무 중 사규 오기재를 발견하면 어떻게 정정 요청하나요?"]'::jsonb,
 '{"base": "경영운영·총무", "it_service": "경영운영·총무", "ecommerce": "경영운영·총무"}'::jsonb),
('CX', '고객운영·CS', 'admin', 'AD_GRP_CX', TRUE, '고객클레임Tier·개인정보마스킹·환불보상·유관부서이관',
 '["고객 문의와 클레임 등급(Tier 1~3)은 어떤 기준으로 나뉘고, 등급별 1차 응답 및 완료 목표 시간(SLA)은 어떻게 되나요?", "상담 중 고객 개인정보(연락처·결제내역·계정 로그)를 조회할 때 신입이 꼭 지켜야 할 최소 조회와 마스킹 원칙은 무엇인가요?", "CS 단독 처리가 어려운 버그·환불 분쟁·언론/법적 클레임을 개발(ENG)·법무(LGL)·재무(FIN) 팀으로 이관할 때 작성하는 요청서 양식 항목은 무엇인가요?", "고객 단순 변심 환불 vs 서비스 장애 보상금(크레딧·위약금 면제) 산정 기준과 재무팀 환불 정산 연동 절차는 어떻게 되나요?", "폭언·협박·내용증명 등 악성 민원이나 법적 조치 예고 고객이 접수됐을 때 응대 종료 및 법무(LGL)·인사 보고 절차는 무엇인가요?", "신규 기능이나 요금제 변경 배포 전(D-7) 기획팀(PLN)으로부터 CS 팀이 넘겨받아 확인해야 하는 사전 합의 체크리스트는 무엇인가요?"]'::jsonb,
 '{"base": "고객운영·CS", "it_service": "고객운영·CS", "ecommerce": "고객운영·CS"}'::jsonb),
('PLN', '기획·전략', 'business', 'AD_GRP_PLN', TRUE, 'PRD예산·유관부서사전합의·다크패턴검증·정책변경공지',
 '["신규 프로젝트 기획안(Pitch/PRD)을 작성할 때 반드시 포함해야 할 필수 구성 항목과 템플릿 기준은 무엇인가요?", "신규 기획이나 프로모션 예산을 편성할 때 비용 계정 구분과 재무(FIN)·총무(OPS)팀 사전 확인 사항은 무엇인가요?", "새로운 기능이나 요금제·서비스 정책을 변경할 때 법무(D-14)·보안(D-10)·CS(D-7) 팀에 각각 어떤 자료를 넘겨 사전 합의를 받나요?", "무료체험 자동 유료전환, 해지 방해, 숨은 비용 등 다크패턴 방지 체크리스트 중 기획안 확정 전 법무와 확인해야 할 핵심 기준은 무엇인가요?", "확정된 기획 정책 변경이나 일정을 개발(ENG)·CS(CX)·영업(SLS)에 공지할 때 협조전 작성 및 버전 관리 규칙은 무엇인가요?", "프로젝트 진행 중 외주 추가나 예산 초과가 예상될 때 경영운영(OPS)·재무(FIN)팀과 변경 품의를 진행하는 절차는 어떻게 되나요?"]'::jsonb,
 '{"base": "기획·전략", "it_service": "서비스기획·전략", "ecommerce": "상품기획·MD"}'::jsonb),
('ENG', '제작·개발', 'business', 'AD_GRP_ENG', TRUE, 'Git/PR리뷰·시크릿보안·배포롤백·장애회고·OSS도입',
 '["신입 개발자가 입사 첫 주에 세팅해야 할 로컬 개발환경·계정과 우리 팀의 Git 브랜치·PR 코드 리뷰 승인 규칙은 무엇인가요?", "개발 환경에서 시크릿 키·DB 비밀번호를 다룰 때 코드에 하드코딩하지 않고 안전하게 관리하는 보안 규칙은 무엇인가요?", "테스트 서버와 운영 서버에 코드를 배포할 때 필요한 사전 체크리스트와 배포 금지 시간대·롤백 기준은 어떻게 되나요?", "서비스 운영 장애(SEV-1~3)가 발생했을 때 CS(CX)·인프라(INF) 동시 공지 절차와 사후 회고서(Post-mortem) 작성 기한은 언제까지인가요?", "개발·장애 분석 중 운영 DB 조회 권한이나 방화벽 오픈이 필요할 때 인프라(INF)팀에 올리는 협조전 필수 기재 항목은 무엇인가요?", "신규 오픈소스(OSS) 라이브러리나 외부 AI API를 서비스에 도입할 때 법무(LGL) 및 보안(INF)팀 사전 승인 기준은 무엇인가요?"]'::jsonb,
 '{"base": "제작·개발", "it_service": "소프트웨어개발", "ecommerce": "플랫폼개발·소싱"}'::jsonb),
('INF', '인프라·보안', 'business', 'AD_GRP_INF', TRUE, 'VPN·2FA·DB방화벽접근신청·PIPA암호화·권한회수',
 '["사내 내부망·클라우드 콘솔 접속을 위한 VPN과 2단계 인증(2FA) 초기 설정 방법 및 기기 분실 시 초기화 절차는 무엇인가요?", "사내 시스템 이용 중 접근 권한 오류나 에러 코드(ERR-*)가 발생했을 때 화면 캡처를 활용해 해결 및 문의하는 절차는 어떻게 되나요?", "타 부서 개발자나 기획자가 운영 DB 접근 권한 또는 방화벽 오픈 협조전을 올릴 때 신청서에 반드시 기입해야 하는 항목은 무엇인가요?", "개인정보보호법(PIPA) 기준 DB·로그에 저장되는 주민번호·계좌·연락처의 마스킹 및 암호화 보관 기준은 어떻게 되나요?", "클라우드 계정·IAM 권한·운영 API 키 발급 신청 방법과 부서 이동·퇴사 시 권한 회수 체크리스트는 무엇인가요?", "신규 서비스나 외부 제휴 연동 오픈 전(D-10) 기획(PLN)·개발(ENG)팀과 함께 점검하는 보안 사전 합의 체크리스트는 무엇인가요?"]'::jsonb,
 '{"base": "인프라·보안", "it_service": "클라우드인프라·보안", "ecommerce": "물류인프라·SCM"}'::jsonb),
('SLS', '영업·마케팅', 'business', 'AD_GRP_SLS', TRUE, 'B2B거래처등록·할인특례전결·수주정산·접대비·사전공지제한',
 '["신규 B2B 고객사와 첫 계약을 진행할 때 거래처 등록에 꼭 받아야 할 서류와 재무팀(FIN) 전달 절차는 어떻게 되나요?", "고객사에 영업 제안서나 NDA를 발송하기 전 법무팀(LGL) 표준 양식 사용 기준과 영업팀 유의사항은 무엇인가요?", "고객사에 B2B 할인·무상 제공 특례를 제안할 때 전사 전결 규정(IT-COMMON-002)과 영업본부 특례(IT-SLS-025) 중 어느 승인선이 적용되나요?", "B2B 수주 계약부터 매출 세금계산서 발행까지 법무(LGL)·총무(OPS)·재무(FIN) 팀과의 협업 순서와 마감일은 어떻게 되나요?", "영업 활동 중 거래처 접대비나 마케팅 프로모션 비용을 법인카드로 쓸 때 1회·월간 한도와 증빙 요건은 무엇인가요?", "신규 기능 출시나 요금 프로모션을 고객에게 먼저 안내해도 되는지 기획(PLN)·CS(CX)팀과 사전 확인하는 기준은 무엇인가요?"]'::jsonb,
 '{"base": "영업·마케팅", "it_service": "B2B영업·마케팅", "ecommerce": "셀러영업·퍼포먼스마케팅"}'::jsonb)
ON CONFLICT (dept_code) DO UPDATE
SET default_name = EXCLUDED.default_name,
    mission_profile = EXCLUDED.mission_profile,
    ojt_questions_json = EXCLUDED.ojt_questions_json,
    pack_labels_json = EXCLUDED.pack_labels_json;

-- =============================================================================
-- [SEED DATA 2] Demo user accounts and their audit records omitted from this public initialization script.

-- [SEED DATA 3] 통합 Ontology 개념+사전 13선 & 기본 관계 유형 6종
-- =============================================================================
INSERT INTO ontology_concept (
    concept_id, dict_version, schema_version, canonical_term, synonyms, term_type,
    dept_owner, parent_concept_id, related_doc_ids, description, knowledge_pack,
    source_type, security_level, allowed_depts, status, is_active
)
VALUES
('CON-COM-001', 'v2.1', 'v2.1', '위임전결', ARRAY['전결', '전결권자', '결재한도', '결재권자', '전결규정'], 'policy', 'COMMON', NULL, ARRAY['IT-COMMON-002'], '업무 중요도와 금액 규모에 따라 대표이사·본부장·팀장 등 최종 결재 승인 권한을 위임하여 정해둔 전사 기준입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-OPS-001', 'v2.1', 'v2.1', '품의서', ARRAY['품의', '구매품의', '기안서', '사전품의', '집행품의'], 'form', 'OPS', 'CON-COM-001', ARRAY['IT-OPS-013', 'STD-OPS-021'], '비용을 지출하거나 계약을 맺기 전에 사전 승인을 받는 결재 문서입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-FIN-001', 'v2.1', 'v2.1', '지출결의서', ARRAY['지결', '지결서', '비용정산', '경비청구', '대금지급결의'], 'form', 'FIN', 'CON-COM-001', ARRAY['IT-FIN-008', 'STD-FIN-022'], '사전 품의 또는 법인카드 사용 후 적격 증빙을 첨부해 대금 지급·정산을 올리는 회계 결재 문서입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-COM-002', 'v2.1', 'v2.1', '협조전', ARRAY['업무협조전', '열람협조', '타부서협조', '권한협조전'], 'process', 'COMMON', NULL, ARRAY['IT-COMMON-003', 'STD-OPS-021'], '타 부서장의 승인이 필요한 업무를 공식 요청하는 절차입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-LGL-001', 'v2.1', 'v2.1', '비밀유지계약서', ARRAY['NDA', '기밀유지협약', '비밀유지협약서'], 'form', 'LGL', NULL, ARRAY['STD-LGL-004', 'IT-LGL-011'], '영업비밀·기술자료 유출 방지를 위해 사전에 체결하는 법적 계약서입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-LGL-002', 'v2.1', 'v2.1', '계약서 사전검토', ARRAY['법무검토', '계약검토', '인감날인신청'], 'process', 'LGL', NULL, ARRAY['IT-LGL-011', 'IT-LGL-012'], '외주·용역 품의 전 법무팀에 계약 리스크를 확인받는 필수 선행 단계입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-FIN-002', 'v2.1', 'v2.1', '법인카드 정산', ARRAY['법카정산', '법카영수증', '법인카드마감', '야근식대'], 'process', 'FIN', 'CON-FIN-001', ARRAY['IT-FIN-009', 'IT-FIN-010'], '당월 법인카드 내역에 증빙을 첨부해 매월 10일까지 지출결의서로 상신하는 절차입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-HR-001', 'v2.1', 'v2.1', '온보딩 체크리스트', ARRAY['신입OJT', '입사첫주체크리스트', '신입온보딩', '입사제출서류'], 'process', 'HR', NULL, ARRAY['IT-HR-005', 'IT-PUB-002'], '신규 입사자가 입사 첫 주에 완료해야 할 서류·보안·기본 규정 숙지 목록입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-HR-002', 'v2.1', 'v2.1', '급여', ARRAY['급여일', '보수'], 'policy', 'HR', NULL, ARRAY['IT-HR-005'], '정기 급여일(매월 25일)·급여명세서 조회 등 전사 공용 급여 안내 개념입니다. (HR 전용 연봉밴드 B급 용어는 HR 권한 한정 분리)', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-HR-002B', 'v2.1', 'v2.1', '인사팀 연봉·평가 내규', ARRAY['연봉', '연봉밴드', '성과상여', '스톡옵션', '인사평가', '평가등급'], 'policy', 'HR', 'CON-HR-002', ARRAY['IT-HR-007'], '인사팀(HR) 내부 권한자 전용 연봉·평가 기준 개념입니다.', 'base', 'manual', 'B', ARRAY['HR'], 'approved', TRUE),
('CON-HR-003', 'v2.1', 'v2.1', '근태·휴가', ARRAY['연차', '반차', '반반차', '병가', '진단서', '경조사', '공가', '예비군', '유연근무', '코어타임', '재택근무'], 'policy', 'HR', NULL, ARRAY['IT-HR-006', 'STD-HR-023'], '수습 연차·병가·경조사·공가·시차출퇴근 코어타임(11:00~15:00)·재택근무 규정입니다.', 'base', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-ENG-001', 'v2.1', 'v2.1', '운영 배포 승인', ARRAY['릴리즈승인', '핫픽스배포', '배포절차', '코드리뷰승인'], 'process', 'ENG', NULL, ARRAY['IT-ENG-020', 'IT-ENG-021'], '운영 반영 전 PR 리뷰·QA·책임자 승인을 거치는 절차입니다.', 'it_service', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE),
('CON-INF-001', 'v2.1', 'v2.1', '방화벽 오픈 신청', ARRAY['포트오픈', 'DB접근권한', '서버접근신청', 'VPN발급'], 'process', 'INF', 'CON-COM-002', ARRAY['IT-INF-022', 'IT-INF-023'], '인프라·보안팀에 서버/DB/포트 허용을 요청하는 보안 협조 절차입니다.', 'it_service', 'manual', 'C', ARRAY['ALL_EMP'], 'approved', TRUE)
ON CONFLICT (concept_id) DO NOTHING;

INSERT INTO ontology_relation_type (relation_type, description, is_symmetric, schema_version)
VALUES
('belongsTo', '임직원·팀·개념의 조직 소속 관계', FALSE, 'v2.1'),
('responsibleFor', '부서/담당자의 규정 승인·관리 책임 관계', FALSE, 'v2.1'),
('precedes', '업무·결재 선후행 절차 관계 (선행단계 → 후행단계)', FALSE, 'v2.1'),
('requiresForm', '절차 실행 시 필수 제출 서식 관계', FALSE, 'v2.1'),
('conflictsWith', '전사 규정과 부서 특례 간 우선순위/충돌 관계', TRUE, 'v2.1'),
('references', '사내 내규가 외부 법령(law_reference) 조항을 참조하는 관계', FALSE, 'v2.1')
ON CONFLICT (relation_type) DO NOTHING;

-- [6대 리스크 해소] A급 문서 파생 데이터 유입 차단 & 문서 ACL/버전 변경 즉시 전파 트리거
CREATE OR REPLACE FUNCTION fn_block_grade_a_semantic_leak()
RETURNS TRIGGER AS $$
DECLARE
    doc_sec CHAR(1);
BEGIN
    IF NEW.source_doc_id IS NOT NULL AND NEW.is_active = TRUE THEN
        SELECT security_level INTO doc_sec FROM document WHERE doc_id = NEW.source_doc_id;
        IF doc_sec = 'A' THEN
            RAISE EXCEPTION 'A급 기밀 문서(%) 유래 데이터는 ontology_concept/knowledge_assertion 활성 적재를 금지합니다.', NEW.source_doc_id;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_ontology_concept_block_grade_a ON ontology_concept;
CREATE TRIGGER trg_ontology_concept_block_grade_a
BEFORE INSERT OR UPDATE ON ontology_concept FOR EACH ROW EXECUTE FUNCTION fn_block_grade_a_semantic_leak();

DROP TRIGGER IF EXISTS trg_knowledge_assertion_block_grade_a ON knowledge_assertion;
CREATE TRIGGER trg_knowledge_assertion_block_grade_a
BEFORE INSERT OR UPDATE ON knowledge_assertion FOR EACH ROW EXECUTE FUNCTION fn_block_grade_a_semantic_leak();

CREATE OR REPLACE FUNCTION fn_sync_doc_acl_to_semantics()
RETURNS TRIGGER AS $$
BEGIN
    IF NEW.security_level = 'A' OR NEW.current_version_id IS NULL THEN
        UPDATE ontology_concept SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
        UPDATE knowledge_assertion SET is_active = FALSE WHERE source_doc_id = NEW.doc_id AND is_active = TRUE;
    ELSE
        IF NEW.security_level IS DISTINCT FROM OLD.security_level OR NEW.allowed_depts IS DISTINCT FROM OLD.allowed_depts THEN
            UPDATE ontology_concept
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
            UPDATE knowledge_assertion
               SET security_level = NEW.security_level, allowed_depts = NEW.allowed_depts
             WHERE source_doc_id = NEW.doc_id;
        END IF;
        IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
            UPDATE knowledge_assertion
               SET is_active = FALSE
             WHERE source_doc_id = NEW.doc_id
               AND evidence_version_id IS NOT NULL
               AND evidence_version_id <> NEW.current_version_id
               AND is_active = TRUE;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_document_sync_semantics ON document;
CREATE TRIGGER trg_document_sync_semantics
AFTER UPDATE OF security_level, allowed_depts, current_version_id ON document
FOR EACH ROW EXECUTE FUNCTION fn_sync_doc_acl_to_semantics();

-- [회신 10~14차] 앱/파이프라인 계정의 물리 DELETE 전면 회수 ('revoked' 상태 전환만 허용, 정리는 rag_batch 03시 배치 전담)
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_app') THEN
        REVOKE DELETE ON document, document_version, document_ingest_queue, user_account, ontology_concept, knowledge_assertion, review_task, law_reference, law_chunk FROM rag_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_pipeline') THEN
        REVOKE DELETE ON document, document_version, document_ingest_queue, user_account, ontology_concept, knowledge_assertion, review_task FROM rag_pipeline;
    END IF;
END $$;

COMMIT;

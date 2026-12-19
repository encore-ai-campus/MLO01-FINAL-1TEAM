-- Add system_setting, pack_eval_run, initial 3 setting seeds, and least-privilege grants
-- (26th reply / init_v2.5.sql:703-731, 777-783, 1326-1357, boundary contract 1.6).
-- All objects are explicitly qualified in public because migrate_v21.py runs with
-- SET search_path = pg_catalog, pg_temp.

DO $gate$
BEGIN
    IF current_user = 'rag_db_migrator' THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.department')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.department before applying 20261209_03_settings';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.oid = pg_catalog.to_regclass('public.user_account')
              AND c.relowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.user_account before applying 20261209_03_settings';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p
            WHERE p.oid = pg_catalog.to_regprocedure('public.update_updated_at_column()')
              AND p.proowner = 'rag_db_migrator'::regrole
        ) THEN
            RAISE EXCEPTION 'Migration role rag_db_migrator must own public.update_updated_at_column() before applying 20261209_03_settings';
        END IF;
    END IF;
END;
$gate$;

CREATE TABLE IF NOT EXISTS public.system_setting (
    setting_key   VARCHAR(64) PRIMARY KEY,
    setting_value JSONB NOT NULL,
    version       BIGINT NOT NULL DEFAULT 1 CHECK (version >= 1),
    updated_by    UUID REFERENCES public.user_account(user_id) ON DELETE SET NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DROP TRIGGER IF EXISTS trg_system_setting_updated_at ON public.system_setting;
CREATE TRIGGER trg_system_setting_updated_at
BEFORE UPDATE ON public.system_setting FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TABLE IF NOT EXISTS public.pack_eval_run (
    eval_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    knowledge_pack     VARCHAR(32) NOT NULL,
    eval_scope         VARCHAR(32) NOT NULL CHECK (eval_scope IN ('retrieval', 'qa', 'full')),
    recall_at_5        NUMERIC(5,4) CHECK (recall_at_5 IS NULL OR (recall_at_5 >= 0 AND recall_at_5 <= 1)),
    citation_precision NUMERIC(5,4) CHECK (citation_precision IS NULL OR (citation_precision >= 0 AND citation_precision <= 1)),
    acl_leak_count     INT NOT NULL DEFAULT 0 CHECK (acl_leak_count >= 0),
    law_mix_count      INT NOT NULL DEFAULT 0 CHECK (law_mix_count >= 0),
    passed             BOOLEAN NOT NULL,
    detail_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    executed_by        UUID REFERENCES public.user_account(user_id) ON DELETE SET NULL,
    evaluated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_pack_eval_run_pack_time
    ON public.pack_eval_run (knowledge_pack, evaluated_at DESC);

INSERT INTO public.system_setting (setting_key, setting_value)
VALUES
('active_packs', '{"active_pack": "it_service", "active_packs": ["base", "it_service"]}'::jsonb),
('public_ojt_questions', '["우리 회사의 주요 사업과 사내 정보지식플랫폼 이용 안내를 알려주세요.", "신규 입사자 계정 등록 및 회원가입 승인 절차는 어떻게 되나요?", "사내 문서 보안 등급(A~D급) 기준과 공개 문서 열람 범위는 어떻게 되나요?", "입사 전·첫 주 온보딩 기본 준비 사항을 알려주세요."]'::jsonb),
('pack_gate_mode', '{"enforce": false}'::jsonb)
ON CONFLICT (setting_key) DO NOTHING;

REVOKE ALL ON public.system_setting, public.pack_eval_run FROM PUBLIC;

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'rag_app') THEN
        GRANT SELECT, INSERT, UPDATE ON public.system_setting TO rag_app;
        GRANT SELECT ON public.pack_eval_run TO rag_app;
        GRANT UPDATE (ojt_questions_json) ON public.department TO rag_app;
        REVOKE DELETE, TRUNCATE ON public.system_setting, public.pack_eval_run FROM rag_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'rag_pipeline') THEN
        GRANT SELECT ON public.system_setting TO rag_pipeline;
        REVOKE DELETE, TRUNCATE ON public.system_setting, public.pack_eval_run FROM rag_pipeline;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'rag_batch') THEN
        GRANT SELECT ON public.system_setting TO rag_batch;
        GRANT SELECT, INSERT ON public.pack_eval_run TO rag_batch;
        REVOKE DELETE, TRUNCATE ON public.system_setting, public.pack_eval_run FROM rag_batch;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'rag_auth') THEN
        REVOKE ALL ON public.system_setting, public.pack_eval_run FROM rag_auth;
    END IF;
END;
$grants$;

-- Checks for a populated v2.1 database. Seed counts belong to initialization.
DO $verify$
DECLARE
    applied text[] := ARRAY[]::text[];
    v24 boolean;
    reservations boolean;
    archive_pin boolean;
    rate_limit boolean;
    review_update boolean;
    document_review boolean;
    upload_formats boolean;
    intake_read boolean;
    version text;
    broken text;
    audit_guard text;
    reached jsonb;
    expected text[] := ARRAY[]::text[];
    pipeline_update_columns text[] := ARRAY[
        'job_status','locked_at','locked_by','attempt_count','next_run_at','intake_id'];
    reservation_columns constant text[] := ARRAY[
        'reservation_intake_id','reservation_uploaded_by','reservation_source_type','reservation_warnings',
        'reservation_sha256','reservation_bytes','reservation_put_started_at'];
    -- What an increment pins, one entry per increment in release order. Only entries in the committed history count.
    --   audit_guard: sha256 of the v21_guard_audit_action() body; the latest entry replaces the earlier ones.
    --   The others add up. app_update: columns of a table rag_app may update. definers: SECURITY DEFINER functions, and
    --   whether rag_batch may run them. setting_checks and setting_functions: CHECKs of system_setting and what they call.
    increments constant jsonb := $increments$[
        {"version": "20261202_01"},
        {"version": "20261203_01"},
        {"version": "20261208_00"},
        {"version": "20261208_01"},
        {"version": "20261208_02"},
        {"version": "20261208_03"},
        {"version": "20261208_04"},
        {"version": "20261209_01"},
        {"version": "20261209_02"},
        {"version": "20261209_03"},
        {"version": "20261210_01"},
        {"version": "20261220_01"},
        {"version": "20261220_02",
         "audit_guard": "34ebc8ed9dce0f7b8ecdde398b1a6b8f2b8ef63c0dda2237a3b4268869f98c41"},
        {"version": "20261221_01", "app_update": {
            "answer_feedback": ["is_golden_candidate", "golden_candidate_at", "review_status", "resolved_by",
                                "resolved_at", "resolution_note"],
            "ontology_concept": ["status", "allowed_depts", "canonical_term", "synonyms", "description", "term_type",
                                 "dept_owner", "related_doc_ids", "knowledge_pack", "security_level"]}},
        {"version": "20261223_01", "definers": {
            "public.fn_get_retention_setting(text,integer,integer,integer)": false,
            "public.fn_purge_doc_chunks(varchar)": true,
            "public.fn_detach_archived_partition(text,text)": true,
            "public.fn_purge_pipeline_job_results()": true}},
        {"version": "20261223_02",
         "setting_checks": ["active_packs", "public_ojt_questions", "pack_gate_mode", "document_workflow_policy",
                            "admin_features", "feedback_policy", "input_pii_policy", "ontology_policy",
                            "retention_policy"],
         "setting_functions": [
            "public.fn_setting_is_object(jsonb,text[],text[])", "public.fn_setting_is_choice(jsonb,text[])",
            "public.fn_setting_is_trimmed(jsonb,int)", "public.fn_setting_is_int(jsonb,int,int)",
            "public.fn_setting_is_list(jsonb,text[],int)", "public.fn_check_setting_active_packs(jsonb)",
            "public.fn_check_setting_public_ojt_questions(jsonb)",
            "public.fn_check_setting_document_workflow_policy(jsonb)", "public.fn_check_setting_admin_features(jsonb)",
            "public.fn_check_setting_feedback_policy(jsonb)", "public.fn_check_setting_input_pii_policy(jsonb)",
            "public.fn_check_setting_ontology_policy(jsonb)"]},
        {"version": "20261223_04"},
        {"version": "20261223_05"},
        {"version": "20261225_01", "setting_checks": ["request_limits", "qa_history"]},
        {"version": "20261225_02",
         "audit_guard": "1c67be48753ace9cb6fbe14cd955da9df164e829d8792795665e3665272e82b5",
         "setting_checks": ["document_review_cycle", "document_terms"],
         "setting_functions": ["public.fn_check_setting_document_review_cycle(jsonb)"]},
        {"version": "20261225_03", "definers": {"public.fn_purge_law_chunks()": true},
         "setting_checks": ["law_sync"], "setting_functions": ["public.fn_check_setting_law_sync(jsonb)"]},
        {"version": "20261226_01", "setting_checks": ["upload_formats"]},
        {"version": "20261226_02"},
        {"version": "20261226_03"},
        {"version": "20261226_04", "audit_guard": "530646f00a9f9f57ed7176996b25412e075d735fa03439948b764c179fee0e65",
         "definers": {"public.fn_purge_answer_pending()": true, "public.fn_purge_answer_runs()": true},
         "setting_checks": ["answer_record"]},
        {"version": "20261227_01", "setting_checks": ["document_permissions"],
         "setting_functions": ["public.fn_check_setting_document_permissions(jsonb)",
            "public.fn_setting_is_codes(jsonb,int)"]},
        {"version": "20261227_02", "setting_checks": ["upload_review_permissions"],
         "setting_functions": ["public.fn_check_setting_upload_review_permissions(jsonb)",
            "public.fn_setting_is_rule(jsonb,text[])", "public.fn_setting_is_who(jsonb)"]},
        {"version": "20261227_03"},
        {"version": "20261227_04", "setting_checks": ["document_view_permissions"],
         "setting_functions": ["public.fn_check_setting_document_view_permissions(jsonb)"]},
        {"version": "20261227_05", "setting_checks": ["account_permissions", "roles"],
         "setting_functions": ["public.fn_check_setting_account_permissions(jsonb)",
            "public.fn_check_setting_roles(jsonb)", "public.fn_setting_is_roles(jsonb,int)"]},
        {"version": "20261227_06", "audit_guard": "3fe0db8f045b1d739740c7727cddf05bb70403af5598cde03cd31155482a27d6"},
        {"version": "20261227_07", "setting_checks": ["feature_permissions"],
         "setting_functions": ["public.fn_check_setting_feature_permissions(jsonb)"]},
        {"version": "20261227_08", "setting_checks": ["answer_evidence", "answer_texts"],
         "setting_functions": ["public.fn_check_setting_answer_evidence(jsonb)",
            "public.fn_check_setting_answer_texts(jsonb)", "public.fn_setting_is_ratio(jsonb)",
            "public.fn_setting_is_sentence(jsonb,text,text[])"]},
        {"version": "20261227_09", "definers": {"public.fn_detach_doc_lineage_partition(text)": true,
            "public.fn_ensure_doc_lineage_partitions()": true, "public.fn_purge_ops_debug_incidents()": true},
         "setting_checks": ["anomaly_rules"], "setting_functions": ["public.fn_check_setting_anomaly_rules(jsonb)"]},
        {"version": "20261227_10", "setting_checks": ["pack_gate", "search_tuning"],
         "setting_functions": ["public.fn_check_setting_pack_gate(jsonb)",
            "public.fn_check_setting_search_tuning(jsonb)", "public.fn_setting_is_weight(jsonb,boolean)"]},
        {"version": "20261227_11"},
        {"version": "20261228_01"},
        {"version": "20261228_02"},
        {"version": "20261228_03", "setting_checks": ["model_ranking"],
         "setting_functions": ["public.fn_check_setting_model_slot(jsonb)", "public.fn_setting_is_model(jsonb)"]},
        {"version": "20261228_04", "app_update": {"answer_feedback": ["evidence_label", "useful_chunk_ids",
            "labeled_by", "labeled_at"]}},
        {"version": "20261228_05", "setting_checks": ["model_gate"],
         "setting_functions": ["public.fn_check_setting_model_gate(jsonb)"]},
        {"version": "20261228_06", "setting_checks": ["training_data"]},
        {"version": "20261229_01", "audit_guard": "c3d726ef346ae0809f73965655f8e6f198f1532e73597fe4d542046aed9eacca",
         "setting_checks": ["offboarding_purge"],
         "setting_functions": ["public.fn_check_setting_offboarding_purge(jsonb)"]},
        {"version": "20261230_01", "setting_checks": ["candidate_extraction"],
         "setting_functions": ["public.fn_check_setting_candidate_extraction(jsonb)"]},
        {"version": "20261230_02"},
        {"version": "20261231_01"},
        {"version": "20261231_02", "definers": {"public.fn_deactivate_expired_accounts()": true}},
        {"version": "20261231_03"},
        {"version": "20261231_04", "setting_checks": ["dept_grants"],
         "setting_functions": ["public.fn_check_setting_dept_grants(jsonb)"]},
        {"version": "20261231_05", "audit_guard": "1027657628b7dc086d75412cdfee488459992d9b05c472cfc9a83f459b8c5553",
         "setting_checks": ["document_conflicts"],
         "setting_functions": ["public.fn_check_setting_document_conflicts(jsonb)"]},
        {"version": "20261231_06", "audit_guard": "39dda070ca13c9c0752c48316e2ea4d00bcc3a2aa8ce7bc5827e37bf84d9ee3b",
         "setting_checks": ["auto_classify", "builder_limits", "original_reconcile"],
         "setting_functions": ["public.fn_check_setting_auto_classify(jsonb)",
            "public.fn_check_setting_builder_limits(jsonb)", "public.fn_check_setting_original_reconcile(jsonb)"]},
        {"version": "20261231_07"},
        {"version": "20261231_08", "setting_checks": ["capture"],
         "setting_functions": ["public.fn_check_setting_capture(jsonb)"]},
        {"version": "20261231_09", "setting_checks": ["scan"], "setting_functions": ["public.fn_check_setting_scan(jsonb)"]},
        {"version": "20261231_10", "setting_checks": ["question_words"],
         "setting_functions": ["public.fn_check_setting_question_words(jsonb)", "public.fn_setting_is_words(jsonb)"]},
        {"version": "20261231_11", "setting_checks": ["index_profile"],
         "setting_functions": ["public.fn_check_setting_index_profile(jsonb)"]},
        {"version": "20261231_12", "definers": {"public.fn_hide_rejected_text()": false}},
        {"version": "20261231_13", "audit_guard": "a5b07075b7dcfaf62f92d4734b3c060606815ae81077859572e3bc9a85eeea43"}
    ]$increments$;
BEGIN
    IF to_regclass('db_release.migration_history') IS NOT NULL THEN
        SELECT coalesce(array_agg(h.version), ARRAY[]::text[]) INTO applied
        FROM db_release.migration_history h;
        -- Legacy ledgers have no result column. Rows are committed only on success.
    END IF;
    FOR version IN SELECT line->>'version' FROM jsonb_array_elements(increments) WITH ORDINALITY AS i(line, place)
                   ORDER BY place LOOP
        IF version = ANY(applied) AND NOT expected <@ applied THEN
            RAISE EXCEPTION 'Migration history is missing a prerequisite for %', version;
        END IF;
        expected := array_append(expected, version);
    END LOOP;
    SELECT coalesce(jsonb_agg(line ORDER BY place), '[]') INTO reached
    FROM jsonb_array_elements(increments) WITH ORDINALITY AS i(line, place) WHERE line->>'version' = ANY(applied);
    v24 := '20261208_00' = ANY(applied);
    reservations := '20261208_01' = ANY(applied);
    archive_pin := '20261208_02' = ANY(applied);
    rate_limit := '20261208_03' = ANY(applied);
    review_update := '20261209_01' = ANY(applied);
    document_review := '20261210_01' = ANY(applied);
    upload_formats := '20261226_01' = ANY(applied);
    intake_read := '20261231_03' = ANY(applied);
    IF current_database() <> 'rag_v21_teamdev'
       OR current_setting('server_version_num')::int / 10000 <> 17
       OR EXISTS (
           SELECT FROM unnest(ARRAY[
             'department','user_account','auth_audit_log','document','document_version',
             'document_ingest_queue','chunk','ontology_concept','answer_feedback',
             'ontology_relation_type','knowledge_assertion','law_reference','law_chunk',
             'review_task','data_sync_log','pipeline_checkpoint'
           ]) AS expected(name) WHERE to_regclass('public.' || name) IS NULL
       ) OR (SELECT count(*) FROM pg_extension
             WHERE extname IN ('vector','pgcrypto','pg_textsearch','pg_trgm')) <> 4
       OR (SELECT format_type(atttypid,atttypmod) FROM pg_attribute
           WHERE attrelid='public.chunk'::regclass AND attname='embedding') IS DISTINCT FROM 'halfvec(1024)'
       OR EXISTS (
           SELECT FROM pg_constraint WHERE connamespace='public'::regnamespace AND NOT convalidated
       ) OR EXISTS (
           SELECT FROM pg_index WHERE indrelid='public.chunk'::regclass AND NOT indisvalid
       ) OR (SELECT count(DISTINCT am.amname) FROM pg_index i
           JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
           WHERE i.indrelid='public.chunk'::regclass AND am.amname IN ('bm25','hnsw')) <> 2 THEN
        RAISE EXCEPTION 'The v2.1 schema, constraints or search indexes are incomplete';
    END IF;
    -- Check effective rights (including inherited and column grants) only once
    -- the restore-results migration is part of the applied history.
    -- Only enforce a new contract once its migration is in the committed batch.
    SELECT line->>'audit_guard', line->>'version' INTO audit_guard, broken
    FROM jsonb_array_elements(reached) WITH ORDINALITY AS i(line, place)
    WHERE line ? 'audit_guard' ORDER BY place DESC LIMIT 1;
    IF FOUND AND NOT EXISTS (
        SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgrelid='public.auth_audit_log'::regclass AND t.tgenabled IN ('O','A')
          AND t.tgname='trg_v21_guard_audit_action'
          AND t.tgtype=7 AND t.tgqual IS NULL  -- BEFORE INSERT FOR EACH ROW, no WHEN filter
          AND p.proconfig @> ARRAY['search_path=pg_catalog']
          AND p.oid=to_regprocedure('public.v21_guard_audit_action()')
          AND NOT p.prosecdef AND p.proowner='rag_db_migrator'::regrole
          AND encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') = audit_guard
    ) THEN
        RAISE EXCEPTION '% audit guard contract mismatch', broken;
    END IF;
    SELECT max(rules.since) INTO broken
    FROM (SELECT t.name, array_agg(c.col) AS cols, max(line->>'version') AS since
          FROM jsonb_array_elements(reached) AS i(line)
          CROSS JOIN jsonb_each(line->'app_update') AS t(name, cols)
          CROSS JOIN jsonb_array_elements_text(t.cols) AS c(col) GROUP BY t.name) AS rules
    LEFT JOIN pg_class r ON r.oid=to_regclass('public.' || rules.name)
    WHERE r.oid IS NULL OR r.relowner <> 'rag_db_migrator'::regrole
           OR has_table_privilege('rag_app',r.oid,'UPDATE,DELETE,TRUNCATE')
           OR NOT has_table_privilege('rag_app',r.oid,'SELECT')
           OR NOT has_table_privilege('rag_app',r.oid,'INSERT')
           OR has_any_column_privilege('rag_app',r.oid,'UPDATE WITH GRANT OPTION')
           OR ARRAY(SELECT a.attname::text FROM pg_attribute a
                    WHERE a.attrelid=r.oid AND a.attnum>0 AND NOT a.attisdropped
                      AND has_column_privilege('rag_app',r.oid,a.attnum,'UPDATE') ORDER BY 1)
                <> ARRAY(SELECT unnest(rules.cols) ORDER BY 1);
    IF broken IS NOT NULL THEN
        RAISE EXCEPTION '% column grants contract mismatch', broken;
    END IF;
    SELECT min(line->>'version') INTO broken
    FROM jsonb_array_elements(reached) AS i(line)
    CROSS JOIN jsonb_each(line->'definers') AS rules(signature, batch_allowed)
    LEFT JOIN pg_proc p ON p.oid=to_regprocedure(rules.signature)
    WHERE p.oid IS NULL OR NOT p.prosecdef OR p.proowner <> 'rag_db_migrator'::regrole
           OR NOT coalesce(p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp'],false)
           OR has_function_privilege('rag_batch',p.oid,'EXECUTE') <> rules.batch_allowed::boolean
           OR EXISTS (SELECT FROM unnest(ARRAY['rag_app','rag_pipeline','rag_auth','rag_monitor','rag_admin']) r
                      WHERE has_function_privilege(r,p.oid,'EXECUTE'))
           OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                      WHERE a.grantee=0 OR (a.grantee<>p.proowner AND a.is_grantable));
    IF broken IS NOT NULL THEN
        RAISE EXCEPTION '% retention function contract mismatch', broken;
    END IF;
    SELECT min(missing.since) INTO broken FROM (
        SELECT line->>'version' AS since
        FROM jsonb_array_elements(reached) AS i(line)
        CROSS JOIN jsonb_array_elements_text(line->'setting_checks') AS k(name)
        WHERE NOT EXISTS (SELECT FROM pg_constraint c WHERE c.conrelid=to_regclass('public.system_setting')
                            AND c.contype='c' AND c.convalidated AND c.conname='chk_system_setting_' || k.name)
        UNION ALL
        SELECT line->>'version'
        FROM jsonb_array_elements(reached) AS i(line)
        CROSS JOIN jsonb_array_elements_text(line->'setting_functions') AS f(signature)
        WHERE NOT EXISTS (
            SELECT FROM pg_proc p WHERE p.oid=to_regprocedure(f.signature)
              AND p.prorettype='boolean'::regtype
              AND NOT has_function_privilege('rag_app',p.oid,'EXECUTE WITH GRANT OPTION')
              AND p.provolatile='i' AND NOT p.prosecdef AND p.proowner='rag_db_migrator'::regrole
              AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp']
              AND has_function_privilege('rag_app',p.oid,'EXECUTE')
              AND NOT EXISTS (SELECT FROM unnest(ARRAY['rag_pipeline','rag_batch','rag_auth','rag_monitor','rag_admin']) r
                              WHERE has_function_privilege(r,p.oid,'EXECUTE')))
    ) AS missing;
    IF broken IS NOT NULL THEN
        RAISE EXCEPTION '% setting checks contract mismatch', broken;
    END IF;
    IF '20261209_02' = ANY(applied) THEN
        IF NOT EXISTS (
            SELECT FROM pg_class c
            WHERE c.oid = 'public.pipeline_job_result'::regclass
              AND c.relkind = 'r' AND c.relowner = 'rag_db_migrator'::regrole
              AND has_schema_privilege('rag_app','public','USAGE')
              AND has_table_privilege('rag_app',c.oid,'SELECT')
              AND NOT has_table_privilege('rag_app',c.oid,
                  'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,SELECT WITH GRANT OPTION')
              AND NOT has_any_column_privilege('rag_app',c.oid,
                  'INSERT,UPDATE,REFERENCES,SELECT WITH GRANT OPTION')
        ) THEN
            RAISE EXCEPTION 'Expected rag_app read-only access to public.pipeline_job_result';
        END IF;
    END IF;
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN ('rag_app','rag_pipeline','rag_batch')
        AND rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 3
       OR EXISTS (
           SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.member, m.roleid)
           WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch')
       ) OR EXISTS (
           SELECT FROM pg_roles r JOIN pg_class c ON c.relnamespace='public'::regnamespace
           WHERE r.rolname IN ('rag_app','rag_pipeline','rag_batch') AND
             (r.oid = c.relowner OR has_schema_privilege(r.oid,'public','CREATE') OR
              (c.relkind IN ('r','p') AND
                (has_table_privilege(r.oid,c.oid,'TRUNCATE')
                 OR (has_table_privilege(r.oid,c.oid,'DELETE')
                     AND NOT (r.rolname='rag_pipeline' AND
                         (c.relname='pipeline_job' OR (v24 AND c.relname IN ('chunk','chunk_history'))))))))
       )
       OR NOT has_table_privilege('rag_app','public.document','SELECT')
       OR NOT has_table_privilege('rag_pipeline','public.document_ingest_queue','INSERT')
       OR NOT has_table_privilege('rag_batch','public.chunk','MAINTAIN')
       OR has_table_privilege('rag_app','public.document_ingest_queue','INSERT,UPDATE')
       OR has_table_privilege('rag_batch','public.document_ingest_queue','INSERT,UPDATE')
       OR has_column_privilege('rag_pipeline','public.document','dept_owner','UPDATE')
       OR has_column_privilege('rag_app','public.user_account','password_hash','SELECT')
       OR has_column_privilege('rag_pipeline','public.user_account','password_hash','SELECT')
       OR has_column_privilege('rag_batch','public.user_account','password_hash','UPDATE') THEN
        RAISE EXCEPTION 'Unexpected v2.1 service privileges';
    END IF;
    IF to_regclass('public.pipeline_job') IS NOT NULL THEN
        IF to_regclass('public.document_intake') IS NULL
           OR to_regclass('public.pipeline_job_result') IS NULL
           OR NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.user_account'::regclass
                          AND attname='login_id' AND attnotnull AND NOT attisdropped)
           OR NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.pipeline_job'::regclass
                          AND tgname='trg_pipeline_job_guard_insert' AND tgenabled IN ('O','A'))
           OR NOT has_table_privilege('rag_pipeline','public.pipeline_job','DELETE')
           OR NOT has_column_privilege('rag_app','public.pipeline_job','target_version_id','INSERT')
           OR has_any_column_privilege('rag_app','public.pipeline_job','UPDATE')
           OR has_any_column_privilege('rag_app','public.document_intake','INSERT')
           OR (NOT v24 AND has_any_column_privilege('rag_pipeline','public.chunk','UPDATE'))
           OR has_column_privilege('rag_pipeline','public.document_version','raw_markdown','UPDATE')
           OR has_column_privilege('rag_pipeline','public.document_version','content_hash','UPDATE')
           OR has_column_privilege('rag_pipeline','public.document_version','doc_version','UPDATE')
           OR EXISTS (
               SELECT FROM pg_class c
               CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl
               WHERE c.relnamespace='public'::regnamespace
                 AND c.relname IN ('document_intake','pipeline_job','pipeline_job_result') AND acl.grantee=0
           )
           OR (SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace
               AND proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                 'fn_purge_doc_chunks','fn_redact_offboarded_version','fn_redact_offboarded_chunk',
                 'fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
               AND prosecdef AND proowner='rag_db_migrator'::regrole
               AND proconfig @> ARRAY['search_path=pg_catalog, pg_temp']) <> 7
           OR EXISTS (
               SELECT FROM pg_proc p CROSS JOIN pg_roles r
               WHERE p.pronamespace='public'::regnamespace
                 AND p.proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                   'fn_guard_pipeline_job_insert','fn_guard_pipeline_intake_link','fn_purge_doc_chunks','fn_redact_offboarded_version',
                   'fn_redact_offboarded_chunk','fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
                 AND NOT (v24 AND p.oid = ANY(CASE r.rolname
                       WHEN 'rag_pipeline' THEN ARRAY[
                           to_regprocedure('public.fn_redact_offboarded_version(uuid,text,varchar,text)')::oid,
                           to_regprocedure('public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)')::oid]
                       WHEN 'rag_batch' THEN ARRAY[
                           to_regprocedure('public.fn_purge_doc_chunks(varchar)')::oid,
                           to_regprocedure('public.fn_ensure_next_quarter_partitions()')::oid,
                           to_regprocedure('public.fn_detach_archived_partition(text,text)')::oid]
                       ELSE ARRAY[]::oid[] END))
                 AND r.rolname IN ('rag_app','rag_pipeline','rag_batch','rag_auth','rag_teamdev_ro')
                 AND has_function_privilege(r.oid,p.oid,'EXECUTE')
           )
           OR EXISTS (
               SELECT FROM pg_proc p
               CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f',p.proowner))) acl
               WHERE p.pronamespace='public'::regnamespace
                 AND p.proname IN ('fn_block_grade_a_semantic_leak','fn_sync_doc_acl_to_semantics',
                   'fn_guard_pipeline_job_insert','fn_guard_pipeline_intake_link','fn_purge_doc_chunks','fn_redact_offboarded_version',
                   'fn_redact_offboarded_chunk','fn_ensure_next_quarter_partitions','fn_detach_archived_partition')
                 AND acl.grantee=0 AND acl.privilege_type='EXECUTE'
           ) THEN
            RAISE EXCEPTION 'The v2.2 schema or its privilege contract is incomplete';
        END IF;
    END IF;
    IF v24 THEN
        -- Check exact effective UPDATE columns and deny broader table grants.
        IF EXISTS (
            SELECT FROM (VALUES ('chunk', ARRAY['tsv','concept_ids','applied_dict_version']),
                                ('chunk_history', ARRAY['tsv','concept_ids','applied_dict_version']),
                                ('law_chunk', ARRAY['tsv'])) AS target(name, columns)
            LEFT JOIN pg_class c ON c.oid=to_regclass('public.' || target.name)
            WHERE c.relkind IS DISTINCT FROM 'r'
               OR has_table_privilege('rag_pipeline',c.oid,'UPDATE')
               OR has_any_column_privilege('rag_app',c.oid,'UPDATE')
               OR has_any_column_privilege('rag_pipeline',c.oid,'UPDATE WITH GRANT OPTION')
               OR NOT target.columns <@ ARRAY(SELECT a.attname::text FROM pg_attribute a
                                              WHERE a.attrelid=c.oid AND a.attnum > 0 AND NOT a.attisdropped)
               OR EXISTS (SELECT FROM pg_attribute a
                          WHERE a.attrelid=c.oid AND a.attnum > 0 AND NOT a.attisdropped
                            AND has_column_privilege('rag_pipeline',c.oid,a.attnum,'UPDATE')
                                IS DISTINCT FROM (a.attname = ANY(target.columns)))
        ) OR NOT has_table_privilege('rag_pipeline','public.chunk','DELETE') THEN
            RAISE EXCEPTION 'v2.4 chunk or law_chunk privileges differ from the approved contract';
        END IF;
        -- Include column grants in the comparison as they can bypass table ACLs.
        IF EXISTS (
            SELECT FROM pg_class c CROSS JOIN LATERAL (
                SELECT acl.grantee, acl.privilege_type, acl.is_grantable
                FROM aclexplode(c.relacl) acl WHERE acl.grantee <> c.relowner
                UNION ALL
                SELECT acl.grantee, 'COLUMN', acl.is_grantable
                FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) acl
                WHERE a.attrelid=c.oid AND a.attnum > 0 AND NOT a.attisdropped
            ) acl
            WHERE c.oid='public.chunk_history'::regclass AND (
                acl.is_grantable OR NOT (acl.grantee, acl.privilege_type) IN (
                    ('rag_app'::regrole,'SELECT'), ('rag_pipeline'::regrole,'SELECT'),
                    ('rag_pipeline'::regrole,'INSERT'), ('rag_pipeline'::regrole,'DELETE'),
                    ('rag_batch'::regrole,'SELECT'), ('rag_batch'::regrole,'MAINTAIN'))
                AND NOT (acl.grantee='rag_pipeline'::regrole AND acl.privilege_type='COLUMN')
            )
        ) OR EXISTS (
            SELECT FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) acl
            WHERE a.attrelid='public.chunk_history'::regclass AND a.attnum > 0 AND NOT a.attisdropped
              AND acl.privilege_type <> 'UPDATE'
        ) OR NOT (has_table_privilege('rag_app','public.chunk_history','SELECT')
            AND has_table_privilege('rag_pipeline','public.chunk_history','SELECT')
            AND has_table_privilege('rag_pipeline','public.chunk_history','INSERT')
            AND has_table_privilege('rag_pipeline','public.chunk_history','DELETE')
            AND has_table_privilege('rag_batch','public.chunk_history','SELECT')
            AND has_table_privilege('rag_batch','public.chunk_history','MAINTAIN')) THEN
            RAISE EXCEPTION 'v2.4 chunk_history grants differ from the approved contract';
        END IF;
        IF EXISTS (
            SELECT FROM (VALUES
                ('public.update_updated_at_column()', ARRAY[]::text[]),
                ('public.fn_block_grade_a_semantic_leak()', ARRAY[]::text[]),
                ('public.fn_sync_doc_acl_to_semantics()', ARRAY[]::text[]),
                ('public.fn_guard_pipeline_job_insert()', ARRAY[]::text[]),
                ('public.fn_guard_pipeline_intake_link()', ARRAY[]::text[]),
                ('public.v21_guard_audit_action()', ARRAY[]::text[]),
                ('public.fn_parse_doc_version_key(text)', ARRAY['rag_app','rag_pipeline','rag_batch']),
                ('public.tsv_to_text(tsvector)', ARRAY['rag_app','rag_pipeline','rag_batch']),
                ('public.fn_redact_offboarded_version(uuid,text,varchar,text)', ARRAY['rag_pipeline']),
                ('public.fn_redact_offboarded_chunk(varchar,text,tsvector,public.halfvec)', ARRAY['rag_pipeline']),
                ('public.fn_purge_doc_chunks(varchar)', ARRAY['rag_batch']),
                ('public.fn_ensure_next_quarter_partitions()', ARRAY['rag_batch']),
                ('public.fn_detach_archived_partition(text,text)', ARRAY['rag_batch'])
            ) AS contract(signature, roles)
            LEFT JOIN pg_proc p ON p.oid=to_regprocedure(contract.signature)
            WHERE p.oid IS NULL OR EXISTS (
                SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
                LEFT JOIN pg_roles r ON r.oid=acl.grantee
                WHERE acl.grantee <> p.proowner
                  AND (acl.is_grantable OR NOT coalesce(r.rolname = ANY(contract.roles),false))
            ) OR EXISTS (
                SELECT FROM unnest(contract.roles) AS allowed(role_name)
                WHERE NOT has_function_privilege(allowed.role_name,p.oid,'EXECUTE')
            )
        ) THEN
            RAISE EXCEPTION 'v2.4 function EXECUTE grants differ from the approved contract';
        END IF;

        -- The existing table grants cover all columns. Only UPDATE is column-scoped.
        IF reservations THEN
            pipeline_update_columns := pipeline_update_columns || reservation_columns;
        END IF;
        IF document_review THEN
            pipeline_update_columns := array_append(pipeline_update_columns, 'reservation_requires_review');
        END IF;
        IF upload_formats THEN
            pipeline_update_columns := array_append(pipeline_update_columns, 'reservation_source_format');
        END IF;
        IF NOT (
            has_table_privilege('rag_pipeline','public.pipeline_job','SELECT')
            AND has_table_privilege('rag_pipeline','public.pipeline_job','INSERT')
            AND has_table_privilege('rag_pipeline','public.pipeline_job','DELETE')
        ) OR has_table_privilege('rag_pipeline','public.pipeline_job','UPDATE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
          OR has_table_privilege('rag_pipeline','public.pipeline_job',
                                 'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,DELETE WITH GRANT OPTION')
          OR NOT pipeline_update_columns <@ ARRAY(
              SELECT a.attname::text FROM pg_attribute a
              WHERE a.attrelid='public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped
          ) OR EXISTS (
              SELECT FROM pg_attribute a
              WHERE a.attrelid='public.pipeline_job'::regclass AND a.attnum > 0 AND NOT a.attisdropped
                AND (has_column_privilege('rag_pipeline',a.attrelid,a.attnum,'UPDATE')
                         IS DISTINCT FROM (a.attname = ANY(pipeline_update_columns))
                    OR has_column_privilege('rag_pipeline',a.attrelid,a.attnum,'UPDATE WITH GRANT OPTION')
                    OR (a.attname = ANY(reservation_columns) AND
                        (NOT reservations OR has_column_privilege('rag_app',a.attrelid,a.attnum,'SELECT,INSERT,UPDATE')))
                    OR (a.attname = 'reservation_requires_review' AND
                        (NOT document_review OR has_column_privilege('rag_app',a.attrelid,a.attnum,'SELECT,INSERT,UPDATE')))
                    OR (a.attname = 'reservation_source_format' AND
                        (NOT upload_formats OR has_column_privilege('rag_app',a.attrelid,a.attnum,'SELECT,INSERT,UPDATE'))))
          ) THEN
            RAISE EXCEPTION 'v2.4 pipeline_job ACLs differ from the expected staged privileges';
        END IF;
        IF (
            SELECT count(*) FROM pg_attribute a
            WHERE a.attrelid='public.document_version'::regclass AND a.attnum > 0 AND NOT a.attisdropped
              AND a.attname IN ('chunk_archive_version_id','chunk_archive_sha256')
              AND has_column_privilege('rag_pipeline',a.attrelid,a.attnum,'UPDATE') = archive_pin
              AND NOT EXISTS (
                  SELECT FROM unnest(ARRAY['rag_app','rag_batch']) AS r(role_name)
                  WHERE has_column_privilege(r.role_name,a.attrelid,a.attnum,'UPDATE')
              )
        ) <> 2 THEN
            RAISE EXCEPTION 'v2.4 archive pin UPDATE grants do not match the migration history';
        END IF;
        IF has_table_privilege('rag_app','public.review_task','UPDATE') OR EXISTS (
            SELECT FROM pg_attribute a
            WHERE a.attrelid='public.review_task'::regclass AND a.attnum > 0 AND NOT a.attisdropped
              AND has_column_privilege('rag_app',a.attrelid,a.attnum,'UPDATE') IS DISTINCT FROM
                  (review_update AND a.attname IN ('status','decided_by','decision_note','decided_at'))
        ) OR (review_update AND (SELECT relowner FROM pg_class WHERE oid='public.review_task'::regclass)
                              <> 'rag_db_migrator'::regrole) THEN
            RAISE EXCEPTION 'review_task UPDATE grants do not match the migration history';
        END IF;
        IF has_table_privilege('rag_app','public.document_intake','SELECT') OR EXISTS (
            SELECT FROM pg_attribute a
            WHERE a.attrelid='public.document_intake'::regclass AND a.attnum > 0 AND NOT a.attisdropped
              AND has_column_privilege('rag_app',a.attrelid,a.attnum,'SELECT') IS DISTINCT FROM
                  (intake_read AND a.attname IN ('intake_id','kind','via','source_type','source_format','trace_id','created_at'))
        ) THEN
            RAISE EXCEPTION 'document_intake read grants do not match the migration history';
        END IF;
    END IF;

    IF rate_limit THEN
        IF NOT EXISTS (SELECT FROM pg_namespace n WHERE n.nspname='api_rate'
                       AND n.nspowner='rag_db_migrator'::regrole)
           OR EXISTS (
               SELECT FROM pg_namespace n
               CROSS JOIN LATERAL aclexplode(n.nspacl) acl
               WHERE n.nspname='api_rate' AND acl.grantee <> n.nspowner
                 AND (acl.privilege_type <> 'USAGE' OR acl.is_grantable OR acl.grantee NOT IN
                      ('rag_app'::regrole,'rag_pipeline'::regrole,'rag_batch'::regrole))
           ) OR EXISTS (
               SELECT FROM unnest(ARRAY['rag_app','rag_pipeline','rag_batch']) r
               WHERE NOT has_schema_privilege(r,'api_rate','USAGE')
           ) THEN
            RAISE EXCEPTION 'api_rate schema grants differ from the approved contract';
        END IF;

        IF EXISTS (
            SELECT FROM (VALUES ('counter'),('policy')) AS expected_table(name)
            LEFT JOIN pg_class c ON c.oid=to_regclass('api_rate.' || expected_table.name)
            WHERE c.relowner IS DISTINCT FROM 'rag_db_migrator'::regrole
               OR c.relkind IS DISTINCT FROM 'r'
               OR EXISTS (
                   SELECT FROM aclexplode(c.relacl) acl
                   WHERE acl.grantee <> c.relowner AND (acl.is_grantable OR NOT (
                       (acl.grantee='rag_app'::regrole AND acl.privilege_type IN ('SELECT','INSERT','UPDATE'))
                       OR (acl.grantee='rag_pipeline'::regrole AND (acl.privilege_type='SELECT'
                           OR (expected_table.name='counter' AND acl.privilege_type IN ('INSERT','UPDATE'))))
                   ))
               ) OR EXISTS (
                   SELECT FROM pg_attribute a WHERE a.attrelid=c.oid AND a.attacl IS NOT NULL
               ) OR EXISTS (
                   SELECT FROM (VALUES ('rag_app','SELECT'),('rag_app','INSERT'),('rag_app','UPDATE'),
                                       ('rag_pipeline','SELECT'),('rag_pipeline','INSERT'),('rag_pipeline','UPDATE')
                   ) AS required(role_name, permission)
                   WHERE (required.role_name='rag_app' OR expected_table.name='counter' OR required.permission='SELECT')
                     AND NOT has_table_privilege(required.role_name,c.oid,required.permission)
               )
        ) OR NOT EXISTS (
            SELECT FROM pg_proc p WHERE p.oid=to_regprocedure('api_rate.purge_expired_counters()')
              AND p.proowner='rag_db_migrator'::regrole AND p.prosecdef
              AND p.proconfig @> ARRAY['search_path=pg_catalog']
              AND has_function_privilege('rag_batch',p.oid,'EXECUTE')
              AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
                              WHERE acl.grantee <> p.proowner
                                AND (acl.grantee <> 'rag_batch'::regrole OR acl.is_grantable))
        ) THEN
            RAISE EXCEPTION 'api_rate table or purge grants differ from the approved contract';
        END IF;
    END IF;
    -- Report staged pipeline ACL failures before the supplemental scope checks.
    IF '20261220_01' = ANY(applied) AND (
        NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=to_regclass('public.pipeline_job')
            AND conname='chk_pipeline_job_accepted_scope' AND contype='c' AND convalidated)
        OR (SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass('public.pipeline_job')
            AND NOT attisdropped AND NOT attnotnull AND attacl IS NULL
            AND (attname,format_type(atttypid,atttypmod)) IN
                (('accepted_security_level','character(1)'),('accepted_allowed_depts','text[]'))) <> 2
    ) THEN
        RAISE EXCEPTION '20261220_01 intake scope contract mismatch';
    END IF;
    IF '20261227_06' = ANY(applied) AND (
        NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=to_regclass('public.pipeline_job')
            AND conname='chk_pipeline_job_accepted_basis' AND contype='c' AND convalidated)
        OR (SELECT count(*) FROM pg_attribute WHERE attrelid=to_regclass('public.pipeline_job')
            AND NOT attisdropped AND NOT attnotnull AND attacl IS NULL
            AND (attname,format_type(atttypid,atttypmod)) IN
                (('accepted_role','character varying(32)'),('accepted_doc_type','character varying(32)'))) <> 2
    ) THEN
        RAISE EXCEPTION '20261227_06 intake basis contract mismatch';
    END IF;
    IF '20261231_12' = ANY(applied) THEN
        IF NOT EXISTS (
            SELECT FROM pg_trigger t
            WHERE t.tgrelid = 'public.document_version'::regclass
              AND t.tgname = 'trg_hide_rejected_text' AND NOT t.tgisinternal
              AND t.tgenabled = 'O'
              AND t.tgfoid = to_regprocedure('public.fn_hide_rejected_text()')
        ) OR NOT EXISTS (
            SELECT FROM pg_class c
            WHERE c.oid = to_regclass('public.document_pii_finding')
              AND c.relkind = 'r' AND c.relowner = 'rag_db_migrator'::regrole
              AND has_table_privilege('rag_app', c.oid, 'SELECT')
              AND NOT has_table_privilege('rag_app', c.oid,
                  'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,SELECT WITH GRANT OPTION')
              AND has_table_privilege('rag_pipeline', c.oid, 'INSERT')
              AND NOT has_table_privilege('rag_pipeline', c.oid,
                  'SELECT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN,INSERT WITH GRANT OPTION')
              AND NOT has_table_privilege('rag_batch', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
              AND NOT has_table_privilege('rag_auth', c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
              AND NOT EXISTS (
                  SELECT FROM aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl
                  WHERE acl.grantee <> c.relowner
                    AND (acl.grantee = 0 OR acl.is_grantable OR NOT (
                        (acl.grantee = 'rag_app'::regrole AND acl.privilege_type = 'SELECT')
                        OR (acl.grantee = 'rag_pipeline'::regrole AND acl.privilege_type = 'INSERT')))
              )
              AND NOT EXISTS (
                  SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attacl IS NOT NULL
              )
        ) THEN
            RAISE EXCEPTION '20261231_12 pii review trigger or table privilege contract mismatch';
        END IF;
    END IF;
END;
$verify$;

-- Validate LOCAL only after the reviewed rag-v2.4.5 increment.
-- Old ledgers (including version-only fixtures) have no filename.
DO $local_auth$
DECLARE
    prior_path text := current_setting('search_path');
    expected_trigger constant text :=
        'CREATE TRIGGER revoke_inactive_session AFTER UPDATE OF status, password_hash, auth_provider '
        'ON public.user_account FOR EACH ROW WHEN (((((old.status)::text IS DISTINCT FROM (new.status)::text) '
        'AND ((new.status)::text <> ''active''::text)) OR (old.password_hash IS DISTINCT FROM new.password_hash) '
        'OR ((old.auth_provider)::text IS DISTINCT FROM (new.auth_provider)::text))) '
        'EXECUTE FUNCTION upmutok_auth.revoke_inactive_session()';
BEGIN
    IF to_regclass('db_release.migration_history') IS NULL THEN
        RETURN;
    END IF;
    IF NOT EXISTS (
        SELECT FROM db_release.migration_history h
        WHERE h.version='20261223_04'
    ) THEN
        RETURN;
    END IF;
    -- LOCAL may be reviewed separately from A/B. Check its full predecessor
    -- even when the generic prefix loop ends at an earlier release.
    IF NOT ARRAY['20261202_01','20261203_01','20261208_00','20261208_01',
                 '20261208_02','20261208_03','20261208_04','20261209_01',
                 '20261209_02','20261209_03','20261210_01','20261220_01',
                 '20261220_02','20261221_01','20261223_01','20261223_02'] <@
           ARRAY(SELECT h.version::text FROM db_release.migration_history h) THEN
        RAISE EXCEPTION 'Migration history is missing a prerequisite for 20261223_04';
    END IF;
    IF NOT EXISTS (
        SELECT FROM db_release.migration_history h
        WHERE h.version='20261223_04' AND to_jsonb(h)->>'filename'='20261223_04_local_auth.sql'
    ) THEN
        RAISE EXCEPTION 'Unexpected LOCAL migration filename';
    END IF;

    IF has_any_column_privilege('rag_auth','public.auth_audit_log','INSERT,UPDATE,REFERENCES')
       OR has_table_privilege('rag_auth','public.auth_audit_log','DELETE,TRUNCATE,TRIGGER,MAINTAIN') THEN
        RAISE EXCEPTION 'Unexpected LOCAL audit write privilege';
    END IF;

    -- PostgreSQL 17 deparses the WHEN expression and qualifying schema names
    -- against search_path. Pin it for comparison, including the update columns.
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF NOT EXISTS (
        SELECT FROM pg_trigger t
        JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgrelid='public.user_account'::regclass
          AND t.tgname='revoke_inactive_session' AND NOT t.tgisinternal
          AND t.tgenabled='O' AND pg_get_triggerdef(t.oid)=expected_trigger
          AND p.oid=to_regprocedure('upmutok_auth.revoke_inactive_session()')
          AND p.proowner='rag_db_migrator'::regrole AND p.prosecdef
          AND p.prolang=(SELECT oid FROM pg_language WHERE lanname='plpgsql')
          AND p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']
          -- Hash only the approved function body, independent of the migration filename.
          AND encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') =
              'eab8b88fd5a8631f33d199a396335fa6d533f1e8e21f9f52b22dc93e8584596c'
          AND NOT EXISTS (
              SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
              WHERE a.grantee<>p.proowner
          )
    ) OR has_schema_privilege('rag_auth','upmutok_auth','CREATE')
      OR has_schema_privilege('rag_db_migrator','upmutok_auth','CREATE')
      OR NOT has_function_privilege('rag_auth','upmutok_auth.record_login(uuid,text,text)','EXECUTE')
    THEN
        RAISE EXCEPTION 'LOCAL session revocation contract mismatch';
    END IF;
    PERFORM set_config('search_path', prior_path, true);
END;
$local_auth$;

DO $definers$
BEGIN
    IF EXISTS (
        SELECT FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_roles owner ON owner.oid = p.proowner
        WHERE p.prosecdef AND n.nspname IN ('public', 'upmutok_auth', 'api_rate')
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                          AND d.objid = p.oid AND d.deptype = 'e')
          AND (owner.rolcanlogin OR owner.rolsuper OR owner.rolbypassrls OR owner.rolcreaterole
               OR NOT coalesce((CASE WHEN p.oid=to_regprocedure('api_rate.purge_expired_counters()')
                                     THEN 'search_path=pg_catalog' ELSE 'search_path=pg_catalog, pg_temp' END)
                               = ANY(p.proconfig), false)
               OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                          WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION 'Unsafe application SECURITY DEFINER owner, search_path or PUBLIC grant';
    END IF;
END;
$definers$;

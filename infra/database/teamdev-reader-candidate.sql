\set ON_ERROR_STOP on
BEGIN;
DO $guard$
BEGIN
    IF current_database() <> 'rag_v21_ro_ci' THEN
        RAISE EXCEPTION 'This candidate runs only in the disposable reader fixture';
    END IF;
END
$guard$;

CREATE ROLE rag_teamdev_view_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE ROLE rag_teamdev_read NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOINHERIT NOREPLICATION NOBYPASSRLS;

GRANT CONNECT ON DATABASE rag_v21_ro_ci TO rag_teamdev_read;
GRANT USAGE ON SCHEMA public TO rag_teamdev_view_owner;
GRANT SELECT (dept_code, is_active) ON public.department TO rag_teamdev_view_owner;
GRANT SELECT (doc_type, security_level, allowed_depts, current_version_id,
              is_discoverable, is_admin_review_needed) ON public.document TO rag_teamdev_view_owner;

CREATE SCHEMA teamdev_read AUTHORIZATION rag_teamdev_view_owner;
REVOKE ALL ON SCHEMA teamdev_read FROM PUBLIC;
GRANT USAGE ON SCHEMA teamdev_read TO rag_teamdev_read;

SET LOCAL ROLE rag_teamdev_view_owner;
CREATE VIEW teamdev_read.active_department_codes
WITH (security_barrier = true) AS
    SELECT dept_code FROM public.department WHERE is_active;

CREATE VIEW teamdev_read.public_document_counts
WITH (security_barrier = true) AS
    SELECT doc_type, count(*) AS document_count
    FROM public.document
    WHERE security_level = 'D' AND allowed_depts = ARRAY['PUBLIC']::text[]
      AND current_version_id IS NOT NULL
      AND is_discoverable AND NOT is_admin_review_needed
    GROUP BY doc_type;

REVOKE ALL ON teamdev_read.active_department_codes, teamdev_read.public_document_counts FROM PUBLIC;
GRANT SELECT ON teamdev_read.active_department_codes, teamdev_read.public_document_counts TO rag_teamdev_read;
RESET ROLE;
COMMIT;

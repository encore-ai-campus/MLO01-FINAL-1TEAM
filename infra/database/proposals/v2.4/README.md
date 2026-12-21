# v2.4 접수·감사 권한 계약 후보

초기 검토 SQL은 이 디렉터리에 보존한다. DBA가 확정한 순번 20261208_04의 공식 SQL은 [20261208_04_pipeline_intake_audit.sql](../../migrations/v2.1/20261208_04_pipeline_intake_audit.sql)이다. 같은 마이그레이션 역할로 기존 함수를 교체하고 소유권과 ACL을 유지한다. 기본 rag-v2.4 릴리스는 20261208_00~03이고, 보정 증분은 이후 별도 릴리스 검토에서 다룬다.

APP와 PIPE의 v2.4 이미지는 각각 `APP_IMAGE_DB_CONTRACT`, `PIPE_IMAGE_DB_CONTRACT`를 `v2.4`로 선언한다. 대상의 `RAG_DB_CONTRACT` 및 `RAG_DB_NAME`은 배포 설정에서 확인한다. 이미지에 포함된 후속 기능은 각 이미지의 `APP_IMAGE_DB_FEATURES` 또는 `PIPE_IMAGE_DB_FEATURES`에 쉼표로 구분해 기록한다. APP은 `review-tasks`(20261209_01), `restore-results`(20261209_02), `settings`(20261209_03), `document-review`(20261210_01)를 사용할 수 있고 PIPE 대상은 `settings`, `document-review`, `ingest_accepted_scope`(20261220_01)다. Intake와 Worker는 같은 PIPE 이미지와 검증 코드를 사용한다.

기본 v2.4 스키마와 선택 기능은 서비스 역할의 실제 SELECT, 함수 EXECUTE, 쓰기 권한과 예약·보관 제약으로 검증한다. 요청한 후속 증분이 빠진 이미지는 시작 전에 차단한다.

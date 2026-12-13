# v2.4 접수·감사 권한 계약 후보

`pipeline-intake-audit.sql`은 기존 함수 소유자로 실행하는 검토용 SQL이다. DBA가 공식 증분 순서와 함수 소유권의 처리 방법을 확정한다. 계약 시험은 같은 격리 DB에서 원래 정책과 교체 후보를 각각 실행하고 두 트랜잭션을 되돌린다.

APP와 PIPE의 v2.4 이미지는 각각 `APP_IMAGE_DB_CONTRACT`, `PIPE_IMAGE_DB_CONTRACT`를 `v2.4`로 선언한다. 대상의 `RAG_DB_CONTRACT` 및 `RAG_DB_NAME`은 배포 설정에서 확인한다. 이미지에 포함된 후속 기능은 각 이미지의 `APP_IMAGE_DB_FEATURES` 또는 `PIPE_IMAGE_DB_FEATURES`에 쉼표로 구분해 기록한다. APP은 `review-tasks`(20261209_01), `restore-results`(20261209_02), `settings`(20261209_03), `document-review`(20261210_01)를 사용할 수 있고 PIPE 대상은 `settings`와 `document-review`다. Intake와 Worker는 같은 PIPE 이미지와 검증 코드를 사용한다.

기본 v2.4 스키마와 선택 기능은 서비스 역할의 실제 SELECT, 함수 EXECUTE, 쓰기 권한과 예약·보관 제약으로 검증한다. 요청한 후속 증분이 빠진 이미지는 시작 전에 차단한다.

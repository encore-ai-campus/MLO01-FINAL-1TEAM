# 최초 관리자 격리 시험

Database CI의 `changes`가 체크아웃된 파일과 변경 경로를 함께 확인한다. 분류와 실제 시험 결과는 실행 요약에서 구별한다. 기존 `Verify versioned DB migrations`가 마이그레이션 작업의 실패를 수집한다. 새 필수 상태나 운영용 실행 경로는 추가하지 않는다.

| 체크아웃과 변경 | 처리 |
|---|---|
| 최초 관리자 시험 디렉터리가 없고 해당 Python 파일 변경도 없음 | absent. 기존 DB 판정 유지 |
| 관련 입력 변경 없음 | unrelated. 문서만 바꿔도 시험을 새로 실행하지 않는다. |
| 관련 시험을 선택했으나 LOCAL SQL이 없음 | waiting-for-local 또는 분류 오류로 필수 검사가 실패한다. |
| 양쪽이 있고 시험 Python, DB 입력, 인증·감사 계약 또는 의존성 변경 | required. PR에서 최초 관리자 단독 변경은 versioned, 전체 검사가 필요한 변경을 섞으면 full |
| 대상 파일 일부 누락, 선택된 시험 미실행 또는 실패 | 해당 분류 또는 마이그레이션 작업 실패 |

`infra/database/tests/classify_database_changes.py`의 `database_input`, `first_admin_scope`와 단위 시험이 전체 경로 기준이다. PR의 시험 파일은 `infra/rehearsal/first_admin/` 아래 candidate, lifecycle, exercise, exercise_lifecycle, exercise_demo, personnel, exercise_personnel, exercise_reviewed 여덟 Python 모듈이다. 미등록 exercise_*.py 파일이 있으면 검사가 실패한다. 새 시험 파일을 도입하면 분류기와 실행 목록, 관련 테스트를 함께 갱신한다.

## 실행 경계

버전별 업그레이드에서 LOCAL 20261223_04 적용 직후 PostgreSQL 17의 성공 이력 17건을 기준으로 기존 시나리오 9개를 실행한다. 20261227_02 적용 후 이력 27건인 별도 복제본에서 reviewed 시나리오를 실행한다. 내부 단일 공급·단일 사용·활성화 감사·마지막 관리자 보호 확인과 외부 실행기의 reviewed 성공 표시를 모두 요구한다. 리허설 출력을 즉시 전달하고 종료 후 성공 표시의 누락과 중복을 검사한다. 의존성 설치는 DB에 연결하지 않는 별도 컨테이너에서 수행하며 requirements.txt의 버전 제약을 사용한다. 각 시험은 외부 네트워크와 포트 공개가 없는 전용 DB의 루프백만 사용한다. 임의 DB 주소나 서비스 자격을 입력받지 않는다.

공급 성공, 전달 실패, 만료, 롤백, 기존 계정, 잠금, 수명 주기, 합성 계정 5종, 인사정보 기반 발급·재발급을 각각 새 복제 DB에서 시험한다. 기존 계정 정리는 해당 복제본 안에서만 수행한다. 성공 시 복제본을 폐기하고 오류 시 상위 작업이 일회용 클러스터와 임시 경로를 정리한다. 시험 성공은 운영 계정 발급, 승인 또는 서비스 전환의 근거를 대신하지 않는다.

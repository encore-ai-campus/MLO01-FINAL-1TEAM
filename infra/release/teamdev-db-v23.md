# DB01 팀 개발 v2.3 단독 실행

대상은 기존 `rag-postgres/rag_v21_teamdev`다. 이 실행은 `20261202_01`의 기존 파일과 체크섬이 이력에 들어 있는 경우 `20261203_01_rag_v23.sql` 한 건을 적용한다.

1. `release-receipts.yml`의 초기 보호 dev 실행은 실제 DB01에서 관측한 v2.2 결과 JSON을 읽는다. 독립 리뷰어는 실행 요약에 표시된 결과와 비공개 현장 감사 기록을 대조한 뒤 기존 `teamdev-db-v22-execution` Environment에서 승인한다. 재사용할 때는 검증한 DB01 결과 JSON, 대응하는 매니페스트 실행 ID, 아티팩트 이름을 수동 입력한다. DB 덤프, 고객 데이터, 자격증명은 입력에 넣지 않는다.
2. root 전용 DB01 패키지에서 `register-db-receipt.py <manifest> <receipt>`로 저널을 종결한다. 이 명령에 GitHub 읽기 자격과 GitHub CLI를 제공한다. 실제 DB 식별자와 이력, 두 서명, 동일 매니페스트·시퀀스·SQL을 대조한다.
3. 보호 dev에서 `Publish DB01 v2.3 manifest`를 수동 실행하고 서명된 v2.2 영수증 발행 실행 ID를 `receipt_run`에 넣는다. 해당 SHA의 Database CI와 재검증이 통과하면 v2.3 매니페스트가 발행된다. 같은 값을 `Approve DB01 v2.3 execution`에 사용해 그 매니페스트에 대한 별도 독립 승인을 얻는다.
4. 검토된 동일 SHA의 실행기·`service-checks-v23.py`와 세 릴리스 문서를 root 전용 경로에 설치한다. DB01의 기존 중지된 타이머를 유지한다. 이전 훅을 백업한 뒤 검토된 v2.3 훅을 `bin/service-checks`에 설치한다. 훅이 사용하는 `/opt/database/db-cd/releases/<sha>/bin`에는 해당 SHA의 실행기 모듈과 검증 SQL을 배치한다.
5. 승인된 유지보수 창에서 `apply-db-v23.py <sha> <manifest> <evidence> <approval> <v22-manifest> <v22-receipt>`를 실행한다. 기존 DB01 저널에서 v2.2의 선행 릴리스가 종결되어야 한다. 기존 실행기가 쓰기 제한, 최종 백업·격리 복원, 트랜잭션, 데이터 지문, 사후 검증을 수행한다. 성공 후 실제 DB01 결과를 감사하고 새 매니페스트로 서명 영수증을 발행·등록한다.

실패하거나 커밋 여부가 불분명하면 기존 복구 표식과 로그를 대조한다. 검증된 결과 증빙을 얻기 전에는 성공으로 종결하지 않는다. 이 절차는 기존 `rag_dev` 및 다른 DB와 타이머에 적용하지 않는다.

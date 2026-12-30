# 팀 개발 릴리스 계약

`contract.py`는 설치된 GitHub CLI의 Sigstore 검증기로 정확한 JSON 바이트를 인증한다. 매니페스트는 `teamdev`, 순번, 직전 매니페스트 SHA-256, 소스 SHA, 위험 등급과 대상 서비스의 아티팩트·제공 계약·선행 계약을 포함한다. 이미지 대상은 서비스별 GHCR 경로와 고정 다이제스트를 사용한다. DB는 버전·경로·체크섬이 있는 SQL 목록을 순서대로 담고 고위험 승인을 요구한다.

승인과 실제 검증 영수증도 각각 독립된 workflow의 증명을 요구한다. 일반 승인은 보호된 `dev`의 검토·필수 CI를 확인한 발행자에 한해 발급한다. 고위험 승인, 보류와 취소는 별도 승인 workflow에서 발급한다. 발행자가 승인 정책과 해당 환경을 검증한 다음에만 증명해야 한다. 이 모듈은 승인 근거의 발행 및 호스트 영수증 수집 방법을 정의하지 않는다.

`Journal`은 검증된 매니페스트와 승인 기록을 빠짐없이 순서대로 추가하고 대상별 마지막 승인을 사용한다. 가져오는 쪽은 신뢰된 최신 참조와 전체 순서를 검증한 시각을 `observed_at`으로 전달한다. 서비스 간 의존성은 현재 배포에 대한 검증된 영수증으로 확인한다. 새 상태는 SQLite 트랜잭션 안에서 예약한다. 재부팅이나 실행 중단 후에는 실제 실행 상태를 대조해 기존 시도를 완료 또는 복구 처리할 때까지 새 시도를 보류한다.

DB01의 실패 또는 취소를 정리하려면 DB 배치와 체크섬이 일치하는 서명된 현재 이력과, 이력 해시에 묶인 독립 승인 증빙을 함께 확인한다. 적용된 배치는 성공으로 기록할 수 있다. 미적용 배치는 직후의 대기 릴리스가 동일한 SQL과 순서를 이어받는 경우에만 대체한다. 일부만 일치하거나 이력이 오래된 경우에는 복구 상태를 유지한다. 이 절차는 DB에 SQL을 실행하거나 후속 릴리스를 승인하지 않는다.

로컬 검증은 저장소 루트의 `python -m unittest infra.release.test_release`로 실행한다. 현재 CI는 합성 문서와 임시 SQLite만 사용한다. GitHub 발행, 승인 workflow, 호스트별 설치와 실행은 별도 변경에서 연결한다.

## DB01 증분 릴리스

`infra/database/releases/<계약>.json`에 이번 릴리스의 마이그레이션 ID를 실행 순서대로 기록한다. 적용 이력은 직전 `DEPLOYED` 매니페스트의 마지막 증분까지 이어져야 하고, 이번 목록은 그 뒤의 연속된 증분이어야 한다. 발행자가 보호된 `dev`의 원본 SQL에서 경로와 SHA-256을 계산한다. 필요한 관리자 준비 SQL은 같은 계약의 `.prepare.sql`에 두고 SQL 및 권한 변경과 함께 독립 검토한다. 실행기는 서명된 소스 SHA의 준비 SQL을 백업 복원본과 실제 적용 트랜잭션에서 같은 방식으로 실행한다.

1. 기본 브랜치 `main`에 `release.yml`과 `release-approval.yml`의 수동 실행 입력을 등록한다. 작업 실행에서는 `dev`를 선택한다. 아래 변경 범위 규칙에 따라 실제 DB 검증 커밋에서 `Verify versioned DB migrations`와 `Verify development migration release`가 성공해야 한다.
2. `Publish DB01 migration manifest`에 계약 이름, 직전 매니페스트의 실행 ID와 아티팩트 이름, 직전 서명 성공 영수증의 실행 ID를 넣는다. 최초 전환의 계약은 `rag-v2.4`이며 직전 v2.3 매니페스트는 아티팩트 `db01-v23-manifest`를 사용한다. 이후 새 매니페스트의 아티팩트 이름은 `db01-manifest`다.
3. `Approve DB01 migration execution`에 매니페스트 발행 실행 ID를 넣는다. 기존 `teamdev-db-v22-execution` Environment의 독립 리뷰어가 매니페스트와 관리자 준비 SQL을 확인한다. 직전 보류·해제 등으로 승인 순번이 릴리스 순번과 다르면 저널에서 확인한 다음 승인 순번을 입력한다.
4. 유지보수 창에서 검토된 GitHub SHA의 `infra/database` 실행기와 검증 파일, `infra/release` 모듈을 DB01의 root 전용 릴리스 경로에 설치한다. 기존 `target.json`, 배포 저널, 보류 표식과 중지된 타이머를 유지한다. DB01에서 읽기 권한의 GitHub CLI 자격으로 아래 명령을 실행한다. 작업 디렉터리는 검토된 릴리스의 루트다.

   ```sh
   PYTHONPATH=. python3 infra/database/apply-db-release.py \
     manifest.json authorization.json previous-manifest.json previous-receipt.json
   PYTHONPATH=. python3 infra/database/register-db-receipt.py manifest.json --observe > receipt.json
   ```

   승인 실행 SHA가 매니페스트 SHA와 다르면 위 적용 명령에 `--authorization-sha <승인 실행의 전체 40자 SHA>`를 추가한다. 승인 실행 요약의 값을 사용한다. 매니페스트와 승인서의 서명은 각각 해당 커밋을 지정해 검증하고 SQL, 준비 파일, 적용 이력은 항상 매니페스트 SHA를 사용한다.

   설치 전에 기존 실행기 묶음을 백업한다. 매니페스트의 소스 SHA에서 가져온 `infra/database`와 `infra/release`를 별도 경로에 함께 준비한다. `apply-db-release.py`, `migrate_v21.py`, `db_receipt.py`, `register-db-receipt.py`와 두 검증 SQL을 같은 버전으로 교체하고 관찰·등록까지 유지한다. 실행기는 설치된 `migration-verify.sql`과 `v23-cutover-readiness.sql`의 바이트를 해당 SHA와 대조한다. 불일치 시 중단하고 설치본을 다시 확인한다.

   실행기는 시작 시점과 백업·격리 복원 후 예약 직전에 변경 범위와 최신 검사 결과를 다시 확인한다. 확인 중 dev가 바뀌거나 필요한 검사가 진행 중·실패·생략 상태이면 보류한다.

5. 위 결과 JSON을 기존 `Sign reviewed DB01 result receipt`에서 독립 검토 및 서명한 뒤, DB01의 `register-db-receipt.py manifest.json <signed-receipt.json>`으로 등록한다. 실제 이력과 서명을 대조한다. 마지막 증분이 `20261209_02` 이상인 성공 영수증은 등록 직전에도 공통 카탈로그 검사를 실행한다. `rag_app`의 복구 결과 조회 권한이 없거나 쓰기·위임 권한이 있으면 등록을 중단하고 원인을 검토한다. 검증을 통과하면 저널이 `DEPLOYED`로 종결된다. 커밋 여부가 불분명하거나 복구 표식이 있으면 기존 복구 절차로 증빙부터 대조한다.

DB 커밋 뒤 저널이 DEPLOYING에 남으면 적용 명령과 일반 성공 영수증 발행을 보류한다. 복구 표식과 쓰기 제한 상태를 보존하고, 등록 대상의 실제 적용 순서·SQL 체크섬·커밋 SHA를 매니페스트 및 저널과 대조한다. 독립 검토된 RECOVERY_REQUIRED 결과를 기록한 뒤 기존 Journal.reconcile_db에서 서명된 DB 이력과 그 이력 해시에 묶인 독립 복구 승인을 사용한다. 미확인 또는 부분 적용은 복구 상태를 유지한다.

`rag-v2.4`에는 `20261208_00`~`20261208_03`의 기본 스키마와 해당 소유권·`api_rate` 준비만 포함한다. 접수 `reconcile` 가드, 문서 관리 증분, 데이터 이관 및 파이프라인 기동은 각 승인 범위에서 처리한다. 실제 결과 JSON 생성은 DB01에서 자동으로 수행하고, GitHub로의 전달과 서명은 기존 수동 실행 및 독립 승인 경계를 재사용한다.


### DB01 증분 릴리스 중 독립 변경

- 보호된 dev의 첫 번째 부모를 따라 각 병합 전후를 비교한다. `db_revision.py`에 명시된 Discord 파일, 루트 `README.md`, `doc/` 및 `docs/` 아래의 `.md` 파일만 허용한다. 이름 변경 양쪽, 삭제, 파일 형식을 검사한다. 혼합 변경, 변경 후 되돌리기, 서명 순서 역전, 불완전한 이력 또는 256단계 안에 기준을 찾지 못한 경우 이전 승인을 사용하지 않는다.
- 마지막 DB 입력 변경부터 매니페스트 커밋까지 첫 부모 이력을 시간순으로 살펴보고 최초로 보호 dev에 push된 SHA에서 DB CI와 실제 마이그레이션 리허설 성공을 요구한다. 여러 커밋을 한 번에 push했다면 중간 커밋에는 실행 이력이 없다. DB CI와 CD 조회가 둘 다 완전하고 비어 있을 때만 다음 후보를 확인한다. 실행이 하나라도 확인되면 해당 SHA의 최신 검사를 요구하며, 누락·실패·진행 중·생략을 이후 커밋의 성공으로 대체하지 않는다. 이후의 매니페스트·승인·현재 dev 커밋에서도 해당 SHA의 DB CI 및 CD 변경 분류 성공을 확인한다. Database CD도 같은 첫 부모 이력을 검사한다. 한 번의 push에 허용 범위 밖의 변경이 하나라도 있으면 새 리허설을 실행한다. DB 적용 직전에는 서명 검증에 사용한 승인서 SHA까지 다시 검사하며 검사 실패 또는 진행 중에는 저널을 예약하지 않는다. 기존 v2.2/v2.3 고정 릴리스의 검증 방식은 유지한다.
- 이 정책 자체는 DB 입력 변경이다. 반영 시 진행 중인 이전 승인서를 그대로 사용하지 않는다. 배포 저널과 실제 적용 상태를 확인하고, 미적용이면 새 dev의 검사 성공 후 매니페스트와 독립 승인을 새로 발행한다. 이전 실행을 재실행하지 않는다. DB01의 설치본도 검토된 버전으로 교체한 후 사용한다.
- GitHub 검사 조회의 시간 초과만 남은 시간 내 1회 재시도한다. 서명·승인·업로드·DB 실행은 자동 재시도하지 않는다.

## APP·PIPE 이미지의 DB 계약

보호 `dev`의 동일 SHA에서 각 서비스의 소스로 필수 기능을 계산한다. 수동 격리 빌드도 저장소 루트에서 같은 명령을 사용한다.

```bash
set -euo pipefail
app=$(python3 -I apps/rag_shared/image_db.py APP)
pipe=$(python3 -I apps/rag_shared/image_db.py PIPE)
docker build -f infra/app/Dockerfile --build-arg "DB_FEATURES=$app" -t rag-api:ci .
docker build -f infra/pipeline/Dockerfile --build-arg "DB_FEATURES=$pipe" -t upmutok-pipe:db-ci .
APP_REHEARSAL_V24_IMAGE=rag-api:ci PIPE_REHEARSAL_V24_IMAGE=upmutok-pipe:db-ci \
  bash infra/database/tests/rehearse-versioned.sh --worker upgrade
```

| 필수 DB 증분 | APP | PIPE |
| --- | --- | --- |
| `20261208_00~03` | 기본 v2.4 | 기본 v2.4 |
| `20261208_04` | — | 거부 감사·접수 복구 코드가 요구하는 `pipe-guards` |
| `20261209_01` | `review-tasks` | — |
| `20261209_02` | `restore-results` | — |
| `20261209_03` | `settings` | `settings` |
| `20261210_01` | `document-review` | `document-review` |
| `20261220_01` | — | 접수 열람 범위를 남기는 접수 코드가 요구하는 `ingest_accepted_scope` |
| `20261226_01` | `upload-formats` | `upload-formats` |
| `20261227_06` | — | 접수 때의 역할과 문서 종류를 남기는 접수 코드가 요구하는 `ingest_accepted_basis` |

이미지의 `APP_IMAGE_DB_*`와 `PIPE_IMAGE_DB_*`는 배포 환경에서 덮어쓰지 않는다.
대상은 `RAG_DB_CONTRACT=v2.4`, `RAG_DB_NAME=rag_v21_teamdev`로 설정한다.
격리 CI는 이미지 메타데이터와 서비스 역할로 조회한 DB 객체·권한을 함께 검사한다.
PIPE 가드 교체 시 검토한 두 함수 본문과 활성 트리거를 대조한다. 함수가 변경되면 새 본문 검토가 필요하다.

릴리스 시 보호 커밋, 컨테이너 레지스트리 digest, 해당 발행 워크플로의 서명 증명과 실제 이미지의 선언을 대조한다.
DB 증분마다 서명 성공 영수증을 확인한다. 호출 한도에는 공용 HMAC 키가 필요하다.
문서 복구 워커와 청크 이관 기능은 이관 dry-run과 실제 이관 결과를 확인한 뒤 Intake·Worker에 같은 PIPE digest로 배포한다.
롤백도 고정된 이미지 ID와 현재 DB를 같은 기준으로 검사한다. 구형 v2.2 소비자의 v2.3 호환 시험은 유지하되 v2.4 복귀 대상으로 사용하지 않는다.

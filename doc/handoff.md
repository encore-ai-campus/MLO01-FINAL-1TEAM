# 서버 재기동 후 점검과 배포 인계

[팀 배포 가이드](README.md) · [서버별 복구](deployment.md) · [DB01 승인과 저널](database.md)

## 서버 PC가 꺼져 있거나 상태가 불명확할 때

GitHub에서 PR, 변경 범위, 격리 검증과 이미지 발행 기록은 확인할 수 있습니다. 호스팅 러너의 성공 기록은 사내 서버 전원 상태를 알려주지 않습니다. MON01에서 실행되는 자체 호스팅 배포 작업은 해당 러너가 연결돼야 시작합니다. 서버가 응답하지 않으면 마지막으로 관측한 시각과 미확인 항목을 구분해 적습니다.

## 인수인계 참고

[GitHub PR #108 — docs: 서버·네트워크·시스템 보안 인수인계 (MLO01FINAL-99~101)](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/108)의 게스트·네트워크·PKI와 타이머 관측은 당시 기록으로 사용합니다. 이후 타이머와 실제 배포는 승인된 위치에서 읽기 전용으로 다시 확인합니다. 관리 계정 접속 실패 또는 sudo 복구는 [GitHub PR #169 — [Docs] Linux 서버 관리 계정의 sudo 적용·복구 절차](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/169)의 독립 관리 경로·백업 검증을 따릅니다. 복구 후 [종단 시험표](integration-tests.md)와 [격리 장애 절차](failure-recovery.md)로 확인 범위를 명시합니다.

## 검증 결과를 인계할 때

[격리 시험 기록](isolated-checks.md)의 실제 구성과 대역, [장애 기록](failure-recovery.md)의 중단·탐지·정상화 시각을 분리합니다. DB 승인은 실행 번호와 시도, 승인자, 승인 문서 유효기간, 서명 매니페스트, 적용 이력과 등록 영수증을 따로 적습니다. 실패하거나 생략된 시도를 현장 적용으로 집계하지 않습니다. 이미지 발행 기록에는 원본 SHA·Digest·증명을, 서버에는 설치 Digest·스모크·복구 가능 여부를 남깁니다.

## 운영 담당자가 연결 복구 후 확인할 순서

1. **관리 경로와 관측**을 확인합니다. 가상 머신 콘솔에서 전원과 시각을 확인하고, FW01의 관리 경로와 DC01의 이름 해석을 점검합니다. MON01의 마지막 정상 수집 시각을 확인합니다.
2. **대기 중인 변경**을 먼저 대조합니다. APP01·DB01에서 타이머의 시작 설정과 현재 실행 상태, 직전 서비스 결과를 따로 확인합니다. 기존 승인·복구 표식·진행 중 작업을 점검하기 전에는 타이머를 일괄 활성화하지 않습니다.
3. **DB01의 적용 상태**를 확인합니다. 등록된 대상 DB와 마이그레이션 이력, 백업 검증, 복구 표식, 해당 릴리스의 서명 결과와 저널 상태가 일치해야 합니다. 결과 불일치나 미완료 시 의존 서비스 전환을 보류합니다.
4. **APP01·PIPE01·WEB01**에서 실제 이미지와 승인 이미지가 일치하는지 확인합니다. 승인된 시험 계정과 문서를 사용해 로그인, 문서 접수, 워커 처리, 게시 후 검색, 인용문 열람과 로그아웃을 확인합니다. 권한이 없는 자료의 접근 거부도 확인합니다.
5. **MON01**에서 대상별 수집과 서비스 응답이 정상적으로 이어지는지 확인합니다. 장애 후에는 연속 두 번의 정상 수집과 관련 경보 해제를 기록합니다.

### 설치된 서비스의 상태만 읽는 명령

해당 서버에서 권한이 있는 운영 담당자가 실행합니다. 아래 명령은 서비스를 시작하거나 설정을 변경하지 않습니다.

**APP01**

```bash
systemctl show app01-rag-deploy.timer -p UnitFileState -p ActiveState -p NextElapseUSecRealtime
systemctl show app01-rag-deploy.service -p ActiveState -p Result -p ExecMainStatus
journalctl -u app01-rag-deploy.service -n 30 --no-pager
```

**DB01**

```bash
systemctl show db-migrations.timer -p UnitFileState -p ActiveState -p NextElapseUSecRealtime
systemctl show db-migrations.service -p ActiveState -p Result -p ExecMainStatus
journalctl -u db-migrations.service -n 30 --no-pager
```

`UnitFileState`는 시작 설정이고 `ActiveState`는 현재 동작 상태입니다. 일회성 서비스는 성공 후에도 비활성으로 보일 수 있습니다. 직전 실행 결과와 로그를 함께 대조합니다. 서비스가 설치되지 않았거나 조회 권한이 부족하면 확인할 수 없었던 항목을 기록합니다.

### DB01의 이력 확인

기존에 승인된 읽기 권한과 팀 개발 DB 연결을 사용합니다. 먼저 `current_database()`가 `rag_v21_teamdev`이고 이력 테이블이 존재하는지 확인합니다. 대상 또는 이력이 다르면 다음 조회를 중지합니다.

```sql
SELECT current_database(), to_regclass('db_release.migration_history');
```

```sql
BEGIN READ ONLY;
SELECT version, filename, checksum, commit_sha, result, applied_at, duration_ms
FROM db_release.migration_history
ORDER BY version DESC
LIMIT 10;
ROLLBACK;
```

`duration_ms`는 개별 마이그레이션의 이력 값입니다. 전체 배포에는 승인 대기, 백업·복원, 사전·사후 검사와 인계 시간도 포함됩니다. 예상한 이력이 안 보이면 재실행 전에 담당자에게 대상·권한·이력 형식 확인을 요청합니다.

## 팀 공유용 인계 양식

아래 표를 업무 기록에 복사해 사용합니다. 공개 PR에는 공개해도 되는 요약과 실행 링크만 남기고, 실제 서버 로그·내부 주소·사용자 정보·인증 값·백업 원본은 올리지 않습니다.

| 항목 | 작성 내용 |
| --- | --- |
| 변경 | PR 번호·제목·링크, 병합 커밋, 환경, 대상 서비스 |
| 검사 | Actions 실행 링크, 실제 수행한 시험, 생략한 검사와 이유 |
| 산출물 | 승인한 이미지 Digest 또는 SQL 버전·체크섬, 이전 복구점 |
| 승인 | 요청·검토 단계, 승인 기록 참조, 유효기간과 적용 가능 시간 |
| 적용 | 서버에서 확인한 실제 버전, 시작·종료 시각과 시간대, DB 이력·저널 확인 여부 |
| 기능 확인 | 시험 경로, 기대 결과, 관측 결과와 모니터링 확인 시각 |
| 현재 상태 | 검증 완료 / 승인 대기 / 현장 확인 대기 / 적용 확인 / 복구 보류 중 하나 |
| 다음 조치 | 남은 확인 사항, 중단 조건, 인계받을 담당 역할 |

**기록 예시** — 12월 14일 팀 개발 DB 기본 v2.4의 `20261208_00~03` 적용 이력과 [서명 영수증](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/49198899434)을 대조했고 DB01 저널 릴리스 3이 `DEPLOYED`임을 확인했습니다. 가드 보정·후속 증분, APP·PIPE 실서비스 전환과 종단 시험은 각 환경의 별도 증빙을 확인합니다. [DB01 이력](database.md).

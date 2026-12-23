# DC01 OU 설명 변경 전후 비교

2026-12-13 22:55~23:01 KST에 승인된 DC01 관리자 콘솔에서 `Description`을 조회했다. 15개 중 13개가 비어 있어 값을 넣었다. 기존 설명이 공식명과 다른 두 OU는 변경 전에 보고하고 현재 값을 유지했다. 변경 후 AD 콘솔에서 루트, 관리 OU, 부서 OU와 부서별 그룹 목록을 각각 새로 고쳐 표시값을 확인했다.

| OU 경로 | 변경 전 | 변경 후 | 기대 설명과 비교 |
| --- | --- | --- | --- |
| `UpmuTok` | 공란 | 업무톡 통합 사용자 및 권한 관리 | 일치 |
| `UpmuTok/Users` | 공란 | 업무톡 부서별 사용자 계정 관리 | 일치 |
| `UpmuTok/Users/HR` | 인사팀 | 인사팀 | 불일치 유지 · 인사·노무 |
| `UpmuTok/Users/FIN` | 공란 | 재무·회계·세무 | 일치 |
| `UpmuTok/Users/LGL` | 공란 | 법무·컴플라이언스 | 일치 |
| `UpmuTok/Users/OPS` | 공란 | 경영운영·총무 | 일치 |
| `UpmuTok/Users/CX` | 공란 | 고객운영·CS | 일치 |
| `UpmuTok/Users/PLN` | 공란 | 기획·전략 | 일치 |
| `UpmuTok/Users/ENG` | 공란 | 제작·개발 | 일치 |
| `UpmuTok/Users/INF` | 공란 | 인프라·보안 | 일치 |
| `UpmuTok/Users/SLS` | 영업팀 | 영업팀 | 불일치 유지 · 영업·마케팅 |
| `UpmuTok/DepartmentGroups` | 공란 | 부서별 보안 그룹 관리 | 일치 |
| `UpmuTok/RoleGroups` | 공란 | 업무톡 역할별 보안 그룹 관리 | 일치 |
| `UpmuTok/ServiceAccounts` | 공란 | 업무톡 서비스 계정 관리 | 일치 |
| `UpmuTok/Retired` | 공란 | 퇴직자 및 비활성 사용자 계정 관리 | 일치 |

DB01의 현재 부서 마스터에서 활성 실부서의 코드·공식명·AD 그룹 매핑을 읽기 전용으로 조회했다. AD 부서 그룹 9개 모두 같은 코드와 `공식명 — 업무톡 부서 관리용 보안 그룹` 설명을 유지했다. 대상 OU의 이름과 경로, 객체 식별자 및 ACL, 그룹 멤버십은 이 설명 작업에서 수정하지 않았다.

Windows PowerShell 5.1의 모의 인벤토리에서 UTF-8 BOM, 설명 13개 추가, 남은 설명 충돌 2개, 재실행 쓰기 0개, 충돌 시 엄격 검증 실패를 확인했다. 실제 DC에서 수행한 적용 및 재조회는 관리자 콘솔을 사용했다. 실제 DC의 PowerShell 재실행과 루트 보호 검증은 아직 남아 있다.

[GitHub Draft PR #174 — feat(infra): 업무톡 AD 전용 OU 및 부서 보안 그룹 구축](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/174) · [Plane 업무 MLO01FINAL-143 — 업무톡 AD 기본 인프라 구축 — 전용 OU와 부서 보안 그룹](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-143/)

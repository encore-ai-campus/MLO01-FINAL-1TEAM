# DC01 LDAPS·DNS 후속 실행 계획

2026-12-13의 DC01 내부 ADWS 조회는 성공했다. APP01의 기본 리졸버는 DC01 FQDN을 해석하지 못했고, 주소를 지정한 시험에서는 636·3269 TLS가 인증서를 받기 전에 실패했다. DC01 내부 LDP에서도 두 TLS 포트가 실패했고 Local Computer와 NTDS의 개인 인증서 저장소는 비어 있었다. 아래는 별도 승인 후 실행할 계획이다. [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) · [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/)

| 순서 | 담당과 승인 범위 | 실행 및 완료 기준 |
| --- | --- | --- |
| 1. 기준선과 DNS | DC·DNS 운영자, APP01 운영자. 레코드 및 리졸버 변경 승인. | AD DNS 직접 질의로 DC01의 A/AAAA와 관련 SRV를 확인하고, APP01 호스트와 대상 컨테이너에서 시스템 리졸버로 같은 FQDN을 비교한다. 누락 레코드와 잘못된 포워딩·검색 경로·컨테이너 DNS를 구분한다. 원인이 확인된 항목만 고치고 FQDN이 승인된 주소로 해석되는지 재검증한다. 롤백은 변경 전 레코드·TTL·리졸버 설정을 사용한다. |
| 2. OfficeManLab Root CA 재사용 | CA 운영자와 DC 관리자. 리프 발급·설치 승인. | 승인된 CA의 공개 인증서 지문, 만료, CRL 상태를 대조한다. DC에서 내보낼 수 없는 RSA 3072 키와 SHA-256 CSR을 만들고 DC FQDN을 DNS SAN에 넣는다. CA에서 별도 DC 리프를 서명하고 Server Authentication EKU, 체인·CRL, 만료와 이름을 검증한다. CA 개인키와 DC 개인키는 원래 보관 경계를 유지한다. [기존 OfficeManLab PKI](../pki/README.md) |
| 3. 설치와 DC 내부 점검 | DC 관리자. 인증서 저장소 변경 및 선택 갱신 승인. | 변경 전 적격 인증서와 서비스 상태를 기록한다. 기존 업무에 따라 Local Computer Personal에서 키를 연결하고 승인된 방식으로 AD DS의 인증서 선택을 갱신한다. NTDS Personal에 적격 인증서가 추가돼 있다면 해당 저장소의 선택 우선순위를 확인한다. LDP로 FQDN의 636, GC를 사용할 경우 3269를 확인한다. 오류 시 이번 리프와 변경 내역을 식별해 이전 인증서 선택을 복구하고 LDP로 재검증한다. [Microsoft LDAPS 인증서와 검증](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates) |
| 4. APP01 컨테이너 신뢰·bind | APP01 운영자. 컨테이너 신뢰 경로와 적용 방식 승인. | 지문 검증을 마친 공개 Root CA와 필요한 체인·CRL 구성만 적용한다. 컨테이너의 실제 LDAP 클라이언트가 사용하는 신뢰 저장소를 확인한다. 같은 컨테이너에서 FQDN·SNI·서버 이름·체인을 검증한 TLS 연결을 확인한 뒤, 승인된 기존 읽기 주체로 RootDSE와 승인된 업무톡 검색 범위의 인증된 bind·조회 결과를 점검한다. 승인된 bind 주체가 없으면 결과를 미검증으로 기록한다. 롤백은 기존 신뢰 번들 및 배포 설정으로 복구한다. |
| 5. MON01 모니터링 | MON01 운영자. 대상 활성화와 알림 변경 승인. | 기존 Blackbox·PKI 모니터링에 DC01 FQDN의 인증서 검증을 사용하는 LDAPS TLS 점검과 리프 만료 알림을 추가하는 변경을 검토한다. 기본은 636이며 GC를 실제 사용하면 3269를 추가한다. DNS, TCP, 인증서 검증, 만료 경보를 별도 신호로 점검하고 알림 전달을 확인한다. bind는 승인된 별도 검증 경로에 맡긴다. 롤백 때 이번 대상·규칙만 되돌린다. [MON01의 기존 모니터링 구성](../monitoring/README.md) · [Plane 업무 MLO01FINAL-104 — \[DOC\] 모니터링 및 장애 감지](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-104/) |

각 단계의 대상, 승인자, 변경 전후 시각, 결과와 롤백 근거는 기존 LDAPS 업무에 내부 기록으로 남긴다. AD Worker 착수는 별도 승인에서 결정한다. [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)

# DC01 LDAPS·DNS 후속 실행 계획

2026-12-13의 DC01 내부 ADWS 조회는 성공했다. APP01의 시스템 리졸버는 공용 DNS를 사용했고 AD 도메인을 내부 DNS로 보내는 라우팅 규칙이 없었다. APP01의 기존 컨테이너에서도 시스템 주소 조회가 이름을 해석하지 못했다. 동일한 DC FQDN은 AD DNS에 직접 질의하면 예상 주소로 응답했다. APP01과 MON01의 636·3269 시험은 서버 인증서를 받기 전에 실패했다. DC01 내부 LDP에서도 두 TLS 포트가 실패했고 Local Computer와 NTDS의 개인 인증서 저장소는 비어 있었다. 다음 구성 변경은 별도 승인 범위에 있다. [Plane 업무 MLO01FINAL-115 — Phase 2 — DC01 LDAPS 읽기 전용 사전 진단](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-115/) · [Plane 업무 MLO01FINAL-118 — Phase 2 — DC01 LDAPS 인증서 발급·설치 및 정상화](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-118/)

| 순서 | 담당과 승인 범위 | 실행 및 완료 기준 |
| --- | --- | --- |
| 1. 기준선과 DNS | DC·DNS 운영자, APP01 운영자. 레코드 및 리졸버 변경 승인. | AD DNS 직접 질의로 DC01의 A/AAAA와 관련 SRV를 확인하고, APP01 호스트와 대상 컨테이너에서 시스템 리졸버로 같은 FQDN을 비교한다. 누락 레코드와 잘못된 포워딩·검색 경로·컨테이너 DNS를 구분한다. 원인이 확인된 항목만 고치고 FQDN이 승인된 주소로 해석되는지 재검증한다. 롤백은 변경 전 레코드·TTL·리졸버 설정을 사용한다. |
| 2. AD 전용 Root CA | CA 운영자와 DC 관리자. 복구 보관 체계 및 리프 발급·설치 승인. | [AD 전용 CA 절차](ad-root-recovery.md)에 따라 진행한다. 기존 DC CSR의 체크섬, 서명, 키와 이름을 재검증한다. 발급 후 Server Authentication EKU, 체인·CRL, 만료와 이름을 검증한다. |
| 3. 설치와 DC 내부 점검 | DC 관리자. 인증서 저장소 변경 및 선택 갱신 승인. | 변경 전 적격 인증서와 서비스 상태를 기록한다. 기존 업무에 따라 Local Computer Personal에서 키를 연결하고 승인된 방식으로 AD DS의 인증서 선택을 갱신한다. NTDS Personal에 적격 인증서가 추가돼 있다면 해당 저장소의 선택 우선순위를 확인한다. LDP로 FQDN의 636, GC를 사용할 경우 3269를 확인한다. 오류 시 이번 리프와 변경 내역을 식별해 이전 인증서 선택을 복구하고 LDP로 재검증한다. [Microsoft LDAPS 인증서와 검증](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/configure-ldap-signing-certificates) |
| 4. APP01 컨테이너 신뢰·bind | APP01 운영자. 컨테이너 신뢰 경로와 적용 방식 승인. | 지문 검증을 마친 공개 Root CA와 필요한 체인·CRL 구성만 적용한다. 컨테이너의 실제 LDAP 클라이언트가 사용하는 신뢰 저장소를 확인한다. 같은 컨테이너에서 FQDN·SNI·서버 이름·체인을 검증한 TLS 연결을 확인한 뒤, 승인된 기존 읽기 주체로 RootDSE와 승인된 업무톡 검색 범위의 인증된 bind·조회 결과를 점검한다. 승인된 bind 주체가 없으면 결과를 미검증으로 기록한다. 롤백은 기존 신뢰 번들 및 배포 설정으로 복구한다. |
| 5. MON01 모니터링 | MON01 운영자. 대상 활성화와 알림 변경 승인. | 기존 Blackbox·PKI 모니터링에 DC01 FQDN의 인증서 검증을 사용하는 LDAPS TLS 점검과 리프 만료 알림을 추가하는 변경을 검토한다. 기본은 636이며 GC를 실제 사용하면 3269를 추가한다. DNS, TCP, 인증서 검증, 만료 경보를 별도 신호로 점검하고 알림 전달을 확인한다. bind는 승인된 별도 검증 경로에 맡긴다. 롤백 때 이번 대상·규칙만 되돌린다. [MON01의 기존 모니터링 구성](../monitoring/README.md) · [Plane 업무 MLO01FINAL-104 — \[DOC\] 모니터링 및 장애 감지](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-104/) |

각 단계의 대상, 승인자, 변경 전후 시각, 결과와 롤백 근거는 기존 LDAPS 업무에 내부 기록으로 남긴다. AD Worker 착수는 별도 승인에서 결정한다. [Plane 업무 MLO01FINAL-117 — Phase 2 이후 — AD 프로비저닝 구현 착수 승인 검토](https://explore-york-mask-involve.trycloudflare.com/team2/browse/MLO01FINAL-117/)

## MON01 모니터링 구성안

Blackbox Exporter에 인증서 검증이 켜진 별도 TCP TLS 모듈을 두고, 승인된 DC FQDN과 636 포트를 대상으로 지정한다. GC 사용이 확인되면 3269에도 같은 검증을 적용한다. `tls_config.ca_file`은 읽기 전용으로 마운트한 AD 전용 공개 루트 파일을 참조한다. 기존 WEB 신뢰 설정은 기존 모듈에서 관리한다.

`probe_success`는 TLS 검증 실패 감지에 사용한다. `probe_ssl_earliest_cert_expiry`는 TLS 검증이 성공한 경로에서 만료까지 남은 기간을 관찰한다. 운영 시작 전에 정상 연결과 실패 알림, 만료 임계값 및 알림 전달을 확인한다. 인증된 LDAP bind 결과는 별도의 승인된 읽기 전용 경로에서 기록한다. AD 전용 신뢰 체인이 준비되면 배포와 대상 활성화를 검토한다. [Prometheus Blackbox Exporter 설정](https://github.com/prometheus/blackbox_exporter/blob/master/CONFIGURATION.md)

## 2026-12-13 APP01 적용 및 후속 조건

기존 `systemd-resolved`에 AD 도메인 전용 라우팅과 기존 업링크의 기본 DNS 경로를 추가했다. 적용 후 호스트에서 DC A 레코드, AD LDAP SRV 레코드와 기존 공개 DNS 응답을 확인했다. 실행 중인 애플리케이션 컨테이너에서도 기본 주소 조회로 DC와 공개 도메인 해석이 성공했다. 호스트 DNS 두 드롭인만 추가하고 리졸버 설정을 다시 불러왔다. 애플리케이션 서비스와 컨테이너는 기존 상태로 유지됐다.

AD 전용 루트 인증서가 발급되면 앱 클라이언트가 실제로 읽는 신뢰 경로에 공개 루트만 넣고, 이미 정상화된 DNS 경로에서 TLS와 인증된 bind를 검증한다. MON01에서는 모니터링 컨테이너와 DC FQDN 해석을 확인했다. TLS 점검 대상의 실제 활성화는 신뢰 체인과 TLS 636·3269의 서버 응답을 확보한 뒤에 한다. [systemd-resolved DNS 라우팅](https://www.freedesktop.org/software/systemd/man/259/systemd-resolved.service.html)

## 2026-12-14 모니터링 적용 범위

새 AD 전용 CRL 이름만 내부 DNS로 라우팅하고 기존 AD 경로, 외부 조회와 앱 시작 시각을 대조했다. 공개 인증서와 배포된 CRL로 오프라인 파일 검증을 수행했다. 실제 서버가 제시한 인증서는 별도 검증 대상이다.

렌더링을 다시 할 때는 활성화 전 `python3 configure_ldaps_probes.py <렌더링폴더> <승인된DC이름> <공개루트PEM> <공개루트DER의SHA256>`을 실행한다. 기존 WEB용 모듈은 유지한다. 추가된 AD 루트는 기존 읽기 전용 모니터링 경로에만 둔다. Blackbox 설정 검사와 promtool 검사를 거쳐 설정을 다시 읽고 636과 3269의 probe_success, 인증서 만료값과 활성 경보를 확인한다. 3분 지속 실패·누락과 30일 미만 만료를 구분한다. 수집 성공만으로 TLS 성공을 판정하지 않는다. 이 점검은 인증된 LDAP 조회 및 별도 CRL 검증을 대체하지 않는다. 복구 시 이전 Blackbox와 Prometheus 설정을 복원하고 추가한 두 파일만 철회한다.

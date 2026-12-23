# DC01 중심 DNS 운영 기준

2026-12-14 KST 현장 검증. 내부 DNS는 DC01 `192.168.0.161`로 통일한다. Linux는 systemd-resolved의 로컬 스텁을 사용할 수 있으므로 `/etc/resolv.conf`와 함께 `resolvectl dns`에서 실제 상위 DNS를 확인한다.

| 서버 | 상태와 검증 | 변경 전 백업 |
| --- | --- | --- |
| WEB01 | 기존 Netplan과 실효 DNS 모두 DC01 단독. APP01 내부 HTTPS OpenAPI 200 | `/root/upmutok-dns-MLO01FINAL-149-web` |
| PIPE01 | Netplan 영구 전환. APP01 내부 TLS 인증서 검증 통과. 테스트 경로 `/api/v1/auth/me`는 전환 전후 동일하게 404 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| DB01 | Netplan 영구 전환. 실행 중인 PostgreSQL 컨테이너의 내부·외부 조회 및 `pg_isready` 통과. DB Pull 타이머 정지 유지 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| APP01 | Netplan 영구 전환. 기존 AD·PKI 라우팅 도메인 유지. 로컬 OpenAPI 및 실행 중인 RAG 컨테이너의 내부·외부 조회 통과. APP Pull 타이머 정지 유지 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| MON01 | 내부 A·외부 재귀·AD SRV 프로브 3개 성공. OS 호스트명을 유지하고 DNS는 표준 이름을 사용 | Netplan 영구 설정 원본은 별도 확인 필요 |
| DC01 | WinRM HTTPS 관리 경로 검증 완료. A 4건, PTR 6건 및 보안 동적 업데이트 전용 역방향 영역 추가 | 서버 내부의 제한된 디렉터리에 영역·설정 백업 28개와 해시 목록 보관 |
| FW01 | 주소와 고정 여부가 확인될 때까지 등록 보류. 방화벽 정책 변경 없음 | 별도 검토 전 구성 변경 금지 |

최초 조회에서 2개 서버의 A만 확인했다. 이후 원격 관리 경로를 검증하고 실제 주소를 대조한 6개 서버의 정방향과 역방향 등록을 완료했다. FW01은 확인된 주소가 없으므로 제외했다.

## 영구 설정과 검증

PIPE01 → DB01 → APP01 순서로 적용했다. `/etc/netplan/99-upmutok-dc01-dns.yaml`은 `ens33`의 DNS 주소를 `[192.168.0.161]`로 지정하고 DHCPv4/v6의 `use-dns`를 비활성화한다. 기존 주소와 경로는 유지한다. 백업 파일은 root 전용으로 보관한다. 권한 제한은 백업 경로에 적용하고 Netplan 실행 전 기본 umask를 `022`로 되돌린다. 지나치게 제한된 umask는 systemd-networkd의 생성된 프로필 읽기를 막을 수 있다.

각 변경 서버에서 연결 단절에 대비한 210초 자동 롤백을 예약하고 새 SSH 연결, DNS, 기존 서비스 응답을 확인 후 해제했다. 새 Netplan 원본과 생성된 networkd 프로필을 확인했다. 실제 재부팅 검증은 승인된 점검 창에 수행한다.

```bash
resolvectl dns ens33
resolvectl query app01.ad.officemanlab.com
resolvectl query --type=SRV _ldap._tcp.dc._msdcs.ad.officemanlab.com
getent ahostsv4 github.com
```

변경한 서버 한 대를 복구하려면 해당 서버에서 아래 명령을 사용한 다음 SSH, DNS, 기존 서비스와 배포 타이머 상태를 다시 점검한다. WEB01, MON01, DC01, FW01에는 적용한 DNS 변경이 없다.

```bash
sudo /root/upmutok-dns-MLO01FINAL-149-v3/rollback.sh
```

## DC01 반영 결과와 FW01 검토 사항

관리 PC에서 TLS 서버 이름·체인·폐기 상태·지문을 대조하고 인증된 원격 명령, 파일 양방향 해시, 세션 재연결을 검증했다. DC01의 전달자 2개가 기존 기록과 일치했고 재귀와 루트 힌트는 활성 상태였다. 전달자, DNS 서버 정책과 기존 영역 설정은 유지했다. 명시적인 53번 포트 허용 규칙에는 원본 주소 제한이 없어 외부 노출 여부는 FW01 경계 정책과 함께 확인해야 한다.

적용 전 4개 영역의 레코드와 서버 설정을 백업하고 파일 해시를 다시 읽어 확인했다. TrustAnchors는 영역 범위 조회가 지원되지 않아 레코드와 저장소 정보를 읽기 전용으로 내보냈다. 기존 이름 또는 PTR 대상이 다르면 자동 교체를 중단한다. 역방향 영역은 AD 통합과 보안 동적 업데이트를 사용한다. 처리 전후 비교 대상 36건이 유지됐고 재계산된 추가 작업은 0건이었다.

Linux 5대의 시스템 리졸버와 DC 직접 질의에서 각 6개 이름의 A와 PTR을 모두 확인했다. APP·DB·MON 컨테이너에서도 6개씩 정방향·역방향 응답과 외부 조회가 통과했다. 기존 AD SRV와 PKI 및 공식 서비스 이름, 앱 응답, DB 준비 상태를 확인했다. APP과 DB의 Pull 타이머는 변경하지 않았다.

복구 검토 시 실제 추가 목록을 보호된 작업 로그와 대조한다. 후속 변경과 새 의존성을 확인하고 별도 승인으로 신규 레코드만 역순으로 복구한다. 기존 레코드와 영역을 일괄 삭제하지 않는다. 주소가 동적으로 바뀌는 호스트는 예약 여부와 PTR 불일치를 점검한다.

FW01의 OPNsense에서는 Unbound 또는 Dnsmasq, DHCP가 배포하는 DNS 주소, 실제 UDP/TCP 53 정책을 먼저 확인한다. FW01 자체의 이름 해석과 클라이언트가 받는 DNS 정책은 별도 확인한다. FW01이 내부 이름을 알아야 할 경우 내부 영역만 DC01로 전달하는 구성을 검토하고, DC01의 외부 Forwarder와 순환 경로를 만들지 않는다. 정책 변경 전에 설정 XML을 보호된 경로에 백업한다.

## MON01 모니터링과 장애 복구

기존 `dc-dns` SRV 검사와 `dc-dns-internal` 내부 A, `dc-dns-external` 외부 재귀 검사가 모두 성공했다. 현장 설정을 바꾸기 전 운영 렌더링과 규칙을 백업하고, 변경 후에도 세 프로브와 기존 LDAP TLS·인증서 폐기 목록 감시가 함께 유지되는지 확인한다.

장애 시 MON01에서 내부 A·AD SRV·외부 A 검사를 비교하고 DC01의 DNS 서비스와 포트, AD 통합 영역, 외부 전달 경로를 순서대로 확인한다. 승인된 DC01 DNS 백업에서 설정을 복구한 뒤 동일 질의를 반복한다. DC01 단독 장애 대응은 보조 AD DNS의 영역 복제, 신뢰 및 장애 전환을 검증한 뒤 구성한다. 공용 DNS를 Linux 클라이언트의 대체 DNS로 등록하면 AD 영역 질의가 실패할 수 있다.

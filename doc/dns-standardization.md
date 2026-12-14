# DC01 중심 DNS 운영 기준

2026-12-14 KST 현장 검증. 내부 DNS는 DC01 `192.168.0.161`로 통일한다. Linux는 systemd-resolved의 로컬 스텁을 사용할 수 있으므로 `/etc/resolv.conf`와 함께 `resolvectl dns`에서 실제 상위 DNS를 확인한다.

| 서버 | 상태와 검증 | 변경 전 백업 |
| --- | --- | --- |
| WEB01 | 기존 Netplan과 실효 DNS 모두 DC01 단독. APP01 내부 HTTPS OpenAPI 200 | `/root/upmutok-dns-MLO01FINAL-149-web` |
| PIPE01 | Netplan 영구 전환. APP01 내부 TLS 인증서 검증 통과. 테스트 경로 `/api/v1/auth/me`는 전환 전후 동일하게 404 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| DB01 | Netplan 영구 전환. 실행 중인 PostgreSQL 컨테이너의 내부·외부 조회 및 `pg_isready` 통과. DB Pull 타이머 정지 유지 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| APP01 | Netplan 영구 전환. 기존 AD·PKI 라우팅 도메인 유지. 로컬 OpenAPI 및 실행 중인 RAG 컨테이너의 내부·외부 조회 통과. APP Pull 타이머 정지 유지 | `/root/upmutok-dns-MLO01FINAL-149-v3` |
| MON01 | 실효 DNS는 DC01 단독. 실행 중인 Prometheus 컨테이너의 내부·외부 조회 및 기존 DNS SRV 프로브 통과. 영구 설정 원본은 관리자 권한으로 확인 필요 | 관리자 권한으로 Netplan 원본 백업 필요 |
| DC01 | AD 영역 SOA·A·LDAP SRV 및 외부 재귀 응답 확인. 역방향 SOA와 점검 대상 PTR 두 건은 NXDOMAIN | DNS 관리 경로에서 영역·Forwarder·NIC 설정 백업 필요 |
| FW01 | OPNsense 관리 경로에서 Resolver·DHCP·DNS 정책 확인 필요 | 설정 XML 보호 백업 필요 |

`ad.officemanlab.com` 영역에서 서버명 7개를 직접 A 질의했다. `app01`과 `dc01`은 응답했고, `web01`, `pipe01`, `db01`, `mon01`, `fw01`은 NXDOMAIN이었다. 기존 서비스 이름과 의도한 주소를 확인한 뒤 필요한 레코드를 DC01에서 등록한다.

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

## DC01과 FW01 승인 전 점검

DC01 관리 경로에서 `Get-DnsServerZone`, `Get-DnsServerResourceRecord`, `Get-DnsServerForwarder`, `Get-DnsClientServerAddress`로 영역·A/PTR/SRV·전달자·NIC 설정을 확보한다. 실제 전달자 목록은 외부 재귀 질의 성공만으로 확인할 수 없다. 외부 질의는 DC01의 승인된 Forwarder로 보내는 구성을 목표로 하며 목록 변경이나 역방향 영역 추가는 현 설정과 영향 확인 뒤 검토한다.

FW01의 OPNsense에서는 Unbound 또는 Dnsmasq, DHCP가 배포하는 DNS 주소, 실제 UDP/TCP 53 정책을 먼저 확인한다. FW01 자체의 이름 해석과 클라이언트가 받는 DNS 정책은 별도 확인한다. FW01이 내부 이름을 알아야 할 경우 내부 영역만 DC01로 전달하는 구성을 검토하고, DC01의 외부 Forwarder와 순환 경로를 만들지 않는다. 정책 변경 전에 설정 XML을 보호된 경로에 백업한다.

## MON01 모니터링과 장애 복구

기존 `dc-dns` SRV 검사를 유지한다. 추가 모니터링은 `infra/monitoring/site.json`의 targets에 `dc-dns-internal`과 `dc-dns-external`을 각각 `192.168.0.161:53`으로 지정하면 사용할 수 있다. 내부 프로브는 APP01 A 응답을, 외부 프로브는 재귀 조회로 반환된 A 응답을 확인한다. Grafana 및 DNS 경보는 두 검사를 개별 표시한다. 이번 변경은 검토용이다. 실제 설정 반영 전 현재 site 설정과 렌더링 결과를 백업하고, 적용 후 세 프로브의 상태와 경보를 확인한다. 복구 시 이전 site 설정과 렌더링 결과를 복원한 뒤 기존 MON01 운영 절차로 반영한다.

장애 시 MON01에서 내부 A·AD SRV·외부 A 검사를 비교하고 DC01의 DNS 서비스와 포트, AD 통합 영역, 외부 전달 경로를 순서대로 확인한다. 승인된 DC01 DNS 백업에서 설정을 복구한 뒤 동일 질의를 반복한다. DC01 단독 장애 대응은 보조 AD DNS의 영역 복제, 신뢰 및 장애 전환을 검증한 뒤 구성한다. 공용 DNS를 Linux 클라이언트의 대체 DNS로 등록하면 AD 영역 질의가 실패할 수 있다.

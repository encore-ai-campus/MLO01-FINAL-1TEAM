# Reverse Proxy Infrastructure

## Architecture

Client -> WEB01:443 -> APP01:8001 -> RAG API:8000

## WEB01

- IP: 192.168.0.151
- FQDN: upmutok.officemanlab.com
- HTTPS: TCP 443
- TLS: 1.2 and 1.3
- HTTP port 80: Disabled
- Server tokens: Off
- Certificate authority: OfficeManLab Root CA
- API route: /api/v1/search/documents
- Default response: HTTP 404

## APP01

- IP: 192.168.0.158
- Reverse proxy port: 8001
- Allowed source: WEB01 (192.168.0.151)
- Backend: 127.0.0.1:8000
- Direct client access: Denied

## PKI Distribution

- Hostname: pki.officemanlab.com
- Port: TCP 8081
- Protocol: HTTP
- CRL path: /root-ca.crl
- Other paths: HTTP 404

## Configuration Files

- nginx.conf: WEB01 global Nginx configuration
- web01.conf: HTTPS reverse proxy
- app01.conf: Internal API reverse proxy
- pki.conf: CRL distribution endpoint

## Verification

- Nginx configuration test: Passed
- HTTPS certificate validation: Passed
- Certificate revocation check: Passed
- HTTPS document search API: Passed
- TCP 80 connectivity: Failed as expected
- TCP 443 connectivity: Passed
- CRL distribution: HTTP 200

## Operational Limitations

- Frontend integration is pending.
- Legacy demo service remains on port 8080.
- WEB01-to-APP01 traffic uses HTTP.
- Network-level firewall policies are pending.
- Configuration deployment is currently manual.

## Related Documentation

- ../dns/README.md
- ../pki/README.md


## WEB02 LOCAL 로그인

공식 HTTPS vhost의 기존 `/login`, `/ui/` 설정과 정적 자산 경로를 사용한다.
`web02-local-auth.conf.example`은 공개 인증 API를 로그인·로그아웃·세션 조회로 제한한다.
`app01-web02-local-auth.conf.example`은 WEB02 전용 TLS 리스너에서만 이 API와 화면용 조회를
APP 컨테이너에 전달한다. 리스너 포트와 인증서 SAN, WEB02 피어와 컨테이너 프록시 주소는
반영 전에 해당 호스트에서 확인한다.

`infra/app/compose.web02-local.yml`은 APP 기본 Compose와 함께 별도 프로젝트로 렌더링한다.
검토된 APP 이미지와 별도 자격증명을 사용하고 `rag_v21_teamdev`의 DB 권한·LOCAL 증분·
APP 이미지가 선언한 DB 기능을 기존 사전 검사로 확인한다. 승인된 LOCAL 시험 계정은
가입·승인 기능을 열지 않고 기존 계정 관리 절차로 제공받는다.

WEB02의 `APP_API_ORIGIN`을 검증한 APP01 리스너로 지정하고 `WEB_PUBLIC_ORIGIN`을
`https://officemanlab.com`으로 유지한다. 대상 호스트의 기존 환경 파일과 이미지 다이제스트를
백업한 뒤 새 APP과 프록시의 상태를 확인하고, 공식 vhost에서만
`WEB_LOCAL_LOGIN_ENABLED=true`를 적용한다. 전환 확인에 실패하면 공식 WEB02의 환경 파일,
이미지 다이제스트, 프록시 설정을 복구한 후 기존 그룹웨어 응답을 확인한다.

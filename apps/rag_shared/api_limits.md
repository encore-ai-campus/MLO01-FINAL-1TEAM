# 호출 한도를 켜고 끄기

`api_limits.yaml` 이 기본값이고 **한도는 켜져 있습니다.** 회사의 값은 이 파일을 복사해 고치고 `RAG_API_LIMITS_FILE` 로 가리킵니다. 파일은 앱이 1초마다 다시 읽어 재시작이 필요 없습니다. 이 변수를 새로 넣거나 가리키는 자리를 바꿀 때만 다시 띄웁니다.

지금 듣는 정책은 파일이 아니라 **DB 에 게시된 것**입니다. APP(`rag_api`)이 파일을 게시하고 PIPE(`rag_pipeline`)는 읽기만 합니다. DB 의 판보다 낮은 `version` 이나, 판은 같은데 내용이 다른 파일은 받지 않으므로 고칠 때마다 `version` 을 올립니다.

## 켜기 전에 확인할 셋

하나라도 아니면 끈 채로 둡니다.

1. **APP 의 모든 프로세스와 PIPE 에 같은 열쇠 `RAG_RATE_LIMIT_KEY` 가 있고 다시 띄웠습니다.** `openssl rand -hex 32` 로 만들고 비밀 저장소에 둡니다. 열쇠 없이 돌던 앱은 켜지는 순간부터 한도를 세는 요청이 모두 `503` 입니다.
2. **로그인하지 않은 사람의 주소가 사람마다 다르게 보입니다.** 웹 서버를 거친 요청이 모두 웹 서버의 주소로 보이면 로그인 전의 전 직원이 검색 분당 60번 · 하루 300번을 나눠 씁니다. PC 두 대에서 로그인하지 않고 전체 공개 문서 하나를 골라 화면으로 원문을 한 번씩 연 뒤, 그 문서의 감사 두 줄에 각 PC 의 주소가 따로 적혔는지 봅니다: `SELECT ip_address, created_at FROM auth_audit_log WHERE action = 'doc_view' AND actor_user_id IS NULL AND detail_json ->> 'doc_id' = '연 문서 번호' ORDER BY created_at DESC LIMIT 2`. 두 줄이 같은 주소면 까닭은 둘 가운데 하나입니다. ① 앱의 `FORWARDED_ALLOW_IPS` 에 앞의 웹 서버가 빠졌습니다. ② 화면 서버가 방문자의 주소를 앱에 넘기지 않습니다. 지금 화면 서버는 신고 같은 쓰기 요청에만 넘기고 원문 열기와 검색에는 넘기지 않으므로, ①이 맞아도 그것을 고치기 전에는 같은 주소로 나옵니다.
3. **점검 · 배치 · 자동 채점용 전용 계정을 `exemptions` 에 적었습니다.** 개인 계정은 적지 않습니다.

DB 에 이미 게시된 판도 봅니다: `SELECT version, settings::json ->> 'enabled', key_fingerprint IS NOT NULL FROM api_rate.policy`. 파일의 `version` 이 이보다 높아야 켜집니다.

차례는 ① 표(증분 `20261208_03`) ② 열쇠를 모든 앱에 넣고 다시 띄움 ③ 켜진 파일이 든 판을 배포, 입니다.

## 끄기

파일을 복사해 두 줄을 고칩니다. `version` 은 DB 의 판보다 높으면 됩니다.

```yaml
version: 9
rate:
  enabled: false
```

나머지 줄은 그대로 둡니다. `RAG_API_LIMITS_FILE` 이 이미 이 파일을 가리키면 1초쯤 뒤 모든 앱에서 꺼지고, 아니면 변수를 넣고 APP 을 다시 띄웁니다. 끈 채로는 열쇠가 없거나 틀려도 앱이 뜹니다.

**이미지를 되돌리는 것으로는 꺼지지 않습니다.** 켜진 정책이 DB 에 남아, 열쇠가 없는 옛 이미지는 APP 도 PIPE 도 뜨지 않습니다. 먼저 끄고 되돌리거나 열쇠를 그대로 둡니다.

## 앱이 뜨지 않을 때

켜져 있는데 셀 수 없으면 한도 없이 뜨지 않고 멈춥니다. 마지막 줄의 `PolicyUnavailable:` 뒤가 할 일입니다.

| 까닭 | 할 일 |
|---|---|
| 표가 없음 | 증분 `20261208_03` 을 넣거나, 그 앱의 파일을 끔 |
| `api_rate.counter` 표가 없거나 구조·권한이 맞지 않음 | 증분 `20261208_03` 과 `SELECT, INSERT, UPDATE` 권한을 확인하거나 끔 |
| 열쇠가 없거나 꼴이 틀림(16진수 64자가 아님) | 같은 열쇠를 넣거나 끔 |
| 열쇠가 DB 에 등록된 것과 다름 | 두 앱의 값을 맞춤. 바꾼 것이면 아래 |
| 게시된 정책이 없음(PIPE) | APP 을 먼저 띄움 |

뜨긴 했는데 로그에 `rate_limit.not_applied` 가 있으면 파일과 DB 의 켜짐이 다른 것입니다. `version` 을 DB 의 판보다 높입니다.

## 열쇠 바꾸기

DB 는 처음 켤 때 등록한 열쇠의 지문을 끈 뒤에도 갖고 있어 다른 열쇠를 받지 않습니다. 새 열쇠를 모든 앱의 환경에 넣고, 지문을 지운 바로 뒤에 APP, PIPE 차례로 다시 띄웁니다. 다시 뜰 때까지 한도를 세는 요청은 `503` 이고, 그때까지 쓴 횟수는 처음부터 다시 셉니다.

```sql
UPDATE api_rate.policy SET key_fingerprint = NULL;
```

## 로컬 개발

`RAG_RATE_LIMIT_KEY` 에 아무 64자 16진수나 넣거나, 끈 파일을 `RAG_API_LIMITS_FILE` 로 줍니다. 시험은 `tests/conftest.py` 가 끈 파일을 넘깁니다.

## 경보

`rag_rate_limit_alerts_total{kind}`: `repeated`(한 주체가 5분에 다섯 번 막힘), `document_daily`(원문 보기의 하루 한도에 닿음). 두 앱의 `/metrics` 에 나옵니다. 누구인지는 지표에 없고, 같은 때의 로그(`rate_limit.repeated` · `rate_limit.document_daily`)에 `trace_id` 가 있습니다.

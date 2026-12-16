# 성능 검증 준비와 격리 측정

[실행 조건](isolated-checks.md) · [기능 시험](integration-tests.md) · [복구 시간](failure-recovery.md)

## 직접 측정한 짧은 부하

**목적은 고정 입력의 재현과 측정 경로 확인이다.** WSL Linux 16 논리 CPU, 메모리 약 15.4 GiB, Python 3.14, PostgreSQL 17.12 단일 호스트에서 측정했다. 실제 APP ASGI 라우트·OpenAPI 응답 검사와 PostgreSQL을 사용했다. 네트워크 왕복과 브라우저는 제외했다. 계정은 시험 요청자로 대체했고 임베딩·LLM·S3는 대역이다. 이 값으로 실제 모델 속도나 서비스 수용 인원을 산정할 수 없다.

각 실행은 새로운 합성 DB에서 시작했다. FIN 요청자로 검색·원문·QA를 1회씩 예열한 뒤 동시 사용자 1 → 5 → 10 → 20 순서로 각각 검색 6회, 원문 2회, QA 2회를 대기 없이 수행했다. 3회 반복해 **측정 1,080건**(검색 648, 원문 216, QA 216)에서 모두 200과 본문 검사를 통과했다. 예열 9건은 제외했다.

| 동시 사용자 | 1회당 요청 | 성공 요청/초 1차·2차·3차 | 검색 p95 ms | 원문 p95 ms | QA p95 ms |
| --- | ---: | --- | ---: | ---: | ---: |
| 1 | 10 | 126.42 · 140.01 · 151.82 | 11.95 | 5.15 | 10.51 |
| 5 | 50 | 221.00 · 217.58 · 240.90 | 30.97 | 20.56 | 32.46 |
| 10 | 100 | 238.83 · 237.86 · 217.56 | 54.50 | 35.78 | 59.62 |
| 20 | 200 | 245.81 · 223.49 · 252.29 | 120.52 | 109.35 | 126.28 |

지연은 각 실행에서 오름차순 `ceil(0.95 × n)`번째 값의 **3회 중앙값**이다. 작은 표본에서는 최댓값과 같을 수 있다. 20명 구간은 10명 구간보다 검색·QA 지연이 커졌다. 지속 부하와 실모델을 포함한 별도 시험에서 다시 비교한다.

| 항목 | 1차 | 2차 | 3차 | 측정 범위 |
| --- | ---: | ---: | ---: | --- |
| DB p95 (ms) | 0.08 | 0.16 | 0.16 | 실행당 100회 현행 판 키 조회, Unix 소켓 포함. 계획은 Index Scan. 고정물에서 순차 스캔을 끈 조건 |
| PIPE p95 (ms) | 36.46 | 38.02 | 37.11 | 실행당 10건 직렬, PgIntake 예약부터 Worker 처리와 `published` 확인까지. S3·임베딩 대역, HTTP 접수와 검수 대기 제외 |
| 20명 구간 CPU (초) | 0.817 | 0.899 | 0.796 | 부하 발생기와 APP을 포함한 Python 프로세스 CPU 시간 |
| 최대 RSS (KiB) | 637772 | 633264 | 633372 | 실행별 Python 프로세스 최대 상주 메모리. DB 프로세스 제외 |
| DB 크기 증가 (바이트) | 385024 | 376832 | 376832 | 예열 전부터 PIPE 완료 후까지 `pg_database_size` 차이. 물리 디스크 지연은 미측정 |

장애 복구는 [F01·F02·F04](failure-recovery.md)의 중지 요청부터 재검사까지 한 번 측정했다. 2대 VM 장시간 시험, 실모델, 실버킷, 서버 전체 CPU·메모리·디스크 I/O 및 네트워크 표본은 아직 없다.

<details>
<summary>짧은 부하를 재현하는 pytest 코드</summary>

[격리 DB 준비](isolated-checks.md)를 마친 셸에서 아래 Python 블록만 `$D/profile04.py`로 저장한다. 저장소 루트에서 다음을 실행한다. 전용 Unix 소켓과 덤프 파일을 확인하고 새 임시 DB에만 부하를 준다. 오류가 나면 해당 회차를 중단한다.

```bash
export PYTHONPATH="$PWD/apps:$PWD/tests:$PWD/tests/integration:$PWD/scripts"
for n in 1 2 3; do
  python -B -m pytest -c pytest.ini -p no:cacheprovider -p conftest -qs --tb=short "$D/profile04.py" > "$D/perf$n.log" 2>&1 || exit 1
  grep -E '^\{"users"|^db_|pipe_ms|^peak_| passed|Node Type|Execution Time' "$D/perf$n.log"
done
```

출력의 `S/D/Q`는 검색·원문·질의응답이고 배열은 건수와 p50·p95·p99(ms) 순서다. `cpu_s` 단위는 초다. 로그에서 요청별 본문과 비밀값을 공유하지 않는다.

```python
import asyncio, json, math, os, resource, time
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import asyncpg
from integration_accounts import LOGIN
from requester import headers, install
import test_pipeline_worker as pipe

# 전용 Unix 소켓만 허용한다. conftest가 DB를 만들기 전에 확인한다.
url = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])
sock = Path(os.environ["QA_SOCKET"]).resolve()
assert url.hostname is None and url.path == "/postgres" and url.username == "postgres"
assert parse_qs(url.query) == {"host": [str(sock)]}
assert (sock / ".s.PGSQL.5432").is_socket() and sock.parent.name.startswith("qa04-db17-")
assert Path(os.environ["RAG_INIT_SQL"]).resolve() == sock.parent / "fixture.sql"

def profile(rows):
    samples = sorted(rows)
    return [len(samples)] + [round(samples[math.ceil(p*len(samples))-1], 2)
                             for p in (0.5, 0.95, 0.99)]

def test_measure(api, test_dsn, monkeypatch):
    install(monkeypatch)
    tok = pipe.load_tokenizer(pipe.real_tokenizer_path())
    async def run(client, conn):
        async def request(op):
            h = headers(LOGIN["fin"])
            start = time.perf_counter()
            if op == "S":
                r = await client.post("/api/v1/search/documents",
                    json={"query":"출장비 정산", "limit":30}, headers=h)
            elif op == "D":
                r = await client.get("/api/v1/documents/T-FIN", headers=h)
            else:
                r = await client.post("/api/v1/qa/answers",
                    json={"question":"출장비 정산 기준을 알려 주세요"}, headers=h)
            elapsed = 1000 * (time.perf_counter() - start)
            assert r.status_code == 200, (op, r.status_code)
            body = r.json()
            if op == "S":
                ids = {d["doc_id"] for d in body["documents"]}
                assert "T-FIN" in ids and not ids.intersection({"T-HR","T-HR-SAL"})
            elif op == "D":
                assert body["doc_id"] == "T-FIN" and body["is_current"]
            else:
                assert body["result"] == "answered" and body["evidence"]
                assert {c for a in body["answer"] for c in a["citations"]} == {
                    e["chunk_id"] for e in body["evidence"]}
                assert not any(e["doc_id"] in {"T-HR","T-HR-SAL"} for e in body["evidence"])
            return elapsed

        size = "SELECT pg_database_size(current_database())"
        start_bytes = await conn.fetchval(size)
        for op in "SDQ":
            await request(op)
        for n in (1,5,10,20):
            times = defaultdict(list)
            async def user():
                for op in "SSSSSSDDQQ":
                    times[op].append(await request(op))
            start, cpu = time.perf_counter(), time.process_time()
            await asyncio.gather(*(user() for _ in range(n)))
            seconds = time.perf_counter()-start
            print(json.dumps(dict(users=n, rps=round(10*n/seconds,2),
                cpu_s=round(time.process_time()-cpu,3),
                ms={op: profile(t) for op,t in times.items()})))
        sql = "SELECT current_version_id FROM document WHERE doc_id=$1"
        vid = await conn.fetchval(sql, "T-FIN")
        assert vid
        samples = []
        for _ in range(100):
            start = time.perf_counter()
            assert await conn.fetchval(sql, "T-FIN") == vid
            samples.append(1000*(time.perf_counter()-start))
        print("db_ms",profile(samples))
        print(await conn.fetchval("EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS) "+sql,"T-FIN"))
        s3 = pipe.FakeS3()
        async with asyncpg.create_pool(test_dsn, min_size=2, max_size=4) as pool:
            worker = pipe.make(pool,s3,tok)
            intake = pipe.PgIntake(pool)
            elapsed = []
            for i in range(10):
                key = f"IT-FIN-{870+i}"
                content = pipe.doc(key)
                start = time.perf_counter()
                job = await pipe.upload(pool,s3,content,key)
                assert await pipe.run_all(pool,worker) == 1
                assert (await intake.get(job.job_id)).status == "published"
                elapsed.append(1000*(time.perf_counter()-start))
            print("pipe_ms",profile(elapsed))
        print("db_delta_bytes", await conn.fetchval(size)-start_bytes)
        stat = resource.getrusage(resource.RUSAGE_SELF)
        print("peak_KiB,io_in_blocks,io_out_blocks",stat.ru_maxrss,stat.ru_inblock,stat.ru_oublock)
    api(run)
```

</details>

## 다음 단계의 지속 부하 계획

운영망과 분리된 Linux VM 두 대를 사용한다. 서버 VM에는 WEB·APP·PIPE·PostgreSQL 17·RustFS를 설치하고, 부하 VM은 클라이언트와 수집기를 실행한다. 최초 비교의 제안은 서버 4 vCPU·8 GiB, 클라이언트 2 vCPU·4 GiB다. 호스트·VM 및 컨테이너 CPU·메모리 한도, 디스크 종류와 네트워크 대역을 기록하고 기준판과 후보판을 동일하게 맞춘다.

1. [WEB 후보 실행](../infra/web/README.md), [PIPE 후보 실행](../infra/pipeline/README.md), [DB 격리 리허설](../infra/database/db-cicd.md)의 기존 진입점을 재사용한다. 클라이언트·서비스·모델이 시험 환경만 참조하는지 확인한다. 배포용 로컬 승인 파일과 운영 자격증명은 사용하지 않는다.
2. SHA와 이미지 Digest 또는 로컬 빌드 ID, 스키마 이력, 기능 플래그, 임베딩·LLM 모델과 서버, Worker 슬롯, 전처리 설정, CPU·RAM·디스크 제한을 고정한다. 별도 시험 DB의 스냅샷을 매 반복 전 복원한다.
3. 동일한 합성 데이터나 승인된 익명 평가 표본을 사용한다. 검색·QA는 [검색 표본](../tests/fixtures/retrieval_docs.json), [검색 평가](../scripts/eval_retrieval.py), [QA 평가](../scripts/eval_qa.py)의 입력 계약과 기대 인용을 사용한다. 적재 시험은 10 KiB·100 KiB·1 MiB 세 크기의 합성 파일 각 20개를 사용한다. 파일별 원천 키·허용 부서·입력 체크섬을 보존하고 매 반복에서 같은 순서를 사용한다.
4. 예열 2분 후 사용자 1·5·10·20 수준에서 각 5분씩 측정하고 마지막에 2분 관찰한다. 각 가상 사용자는 검색 6회, 원문 2회, QA 2회의 순서를 반복하고 응답 수신 뒤 1초를 기다린다. 적재는 별도 1·4 동시 접수 시험으로 실행한다. 캐시를 비운 직후의 1분과 예열 뒤 5분을 별도로 집계하고 각 시나리오를 세 번 반복한다. 부하 도구 버전·고정 시드·상태 코드별 횟수를 기록한다. 기능 실패나 데이터 불일치가 보이면 부하를 중지한다.
5. 반복마다 요청 원시 시간·상태, 서버 지표, 작업 접수·완료·실패 시점 및 큐 깊이를 하나의 실행 ID와 UTC 타임스탬프로 대조한다. 결과 보고 시 KST 기준일과 환경을 병기한다. RAG는 가짜 모델로 앱 경로를 먼저 측정하고 같은 질문·토큰 제한에서 격리 실모델을 별도 측정한다.

### 측정표

아래 수치는 최초 격리 비교를 위한 제안 기준이다. 실측 또는 팀 승인 SLO는 전용 결과 표에 남긴다. 절대 수치 강제 전 동일 리소스에서 기준판을 3회 측정한다.

| 영역 | 수집 방법 | 비교 기준 |
| --- | --- | --- |
| API 응답 시간 | 단순 생존, 검색, 원문, 접수 API의 응답 완료 시간을 요청별로 저장. 정상 요청 p50·p95·p99와 오류율을 경로별 분리 | p95가 기준판 대비 20% 이내 증가, 예상 밖 5xx 1% 미만. 부정 시험의 기대 4xx는 별도 분모 |
| RAG 질의응답 시간 | 전체 응답과 첫 응답 시간(스트리밍인 경우), 모델 생성 시간과 토큰 수, 검색·인용 품질을 따로 기록 | 동일 모델·질문·토큰에서 p95 20% 이내 증가. 인용·접근 통과 필수 |
| 동시 사용자 처리량 | 각 부하 수준의 성공 RPS, 대기 시간, 시간 초과율, 상태 코드와 자원 포화 시점 기록 | 예상 밖 오류 1% 미만과 시간 기준을 충족하는 최대 안정 수준 보고 |
| 문서 적재 처리량 | 접수 시각→완료 시각의 p50/p95, 분당 접수·게시, 큐 최고 깊이와 배수 시간, 중복/실패 수 | 기준 처리량의 90% 이상을 제안. 중복 게시 0, 테스트 종료 후 계획한 시간 안에 큐가 기준 깊이로 복귀 |
| CPU·RAM·디스크·네트워크 | Linux·컨테이너와 MON 시험 타깃의 CPU, RSS, 디스크 여유·I/O 지연, 송수신 바이트를 5초 간격으로 수집 | OOM·디스크 초과 0. CPU 포화와 네트워크 오류·재전송 시점을 요청 지연과 대조 |
| DB 쿼리 | 합성과 고정 검색 조건에서 통계·읽기 전용 쿼리 계획을 수집. 버퍼, 잠금 대기, 연결 수, p95를 기록 | 행 결과 동일, p95 기준판 대비 20% 이내 증가. 실행 계획과 잠금 증가 원인을 기록 |
| 복구 시간 | [장애 시험](failure-recovery.md)의 발생→탐지, 탐지→복구, 사용자 종단 재검증까지의 시간을 측정 | 장애별 기준판 대비 악화 여부와 실제 복구 시각. RPO는 의도치 않은 데이터 손실·중복이 없음을 별도 확인 |

결과 기록 항목은 환경 ID, 소스·이미지·DB 버전, 데이터 시드와 모델, 요청·작업 건수, p50/p95/p99, 오류율, 최대 리소스, 시험 반복 수, 차이와 보고 링크다. 자원·지연·인용/권한 결과를 함께 보고한다. 이 문서의 수치로 운영 성능을 판정하려면 실제 기준판과 환경 측정이 필요하다.

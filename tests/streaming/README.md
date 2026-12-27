# 스트리밍을 끝까지 돌려 보는 도구

`e2e.py` 는 실제 앱 코드(업로드 API · 워커 · 관리 API)로 문서를 움직이고, 참고 설치본(`apps/rag_stream/compose.yml`)이 만든 이력 · 상태 · 이상 기록을 DB 와 견줍니다. CI 에서는 돌지 않습니다. 필요한 환경 변수는 `stack.py` 맨 위에 있고, `lost` 는 `psql` · `curl` 을 부릅니다.

```
PYTHONPATH=apps:scripts:tests:tests/integration python tests/streaming/e2e.py              # 모두
PYTHONPATH=apps:scripts:tests:tests/integration python tests/streaming/e2e.py story rules  # 고른 것만
```

레이크는 일회용 RustFS 의 버킷입니다. `E2E_LAKE=folder` 면 S3 열쇠 없이 폴더(볼륨 `lake`)에 쌓고, `E2E_COMPOSE=<파일>` 로 그 볼륨을 NFS 로 바꿀 수 있습니다.

`long_snapshot` 은 감사 150만 줄을 넣어 디스크 4GB 와 5분을 더 쓰므로 이름을 적을 때만 돕니다.

컨테이너는 `rag-stream-e2e` 라는 이름으로 뜨고 끝나면 볼륨까지 지워집니다. 메모리는 5GB 까지 씁니다.

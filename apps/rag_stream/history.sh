#!/bin/bash
# 문서 하나의 이력을 레이크에서 읽어 때 순서로 냄(한국 시각 · 일 · 판 · 결과 · trace_id). 도는 작업과 따로 읽음.
# 쓰는 법: docker compose run --rm --no-deps -T jobmanager /opt/rag/rag_stream/history.sh <문서 번호>
set -o pipefail
. /opt/rag/rag_stream/lake.sh
flink run -t local -pym rag_stream.history -- "$1" 2>/dev/null | grep $'\t'  # 나머지는 Flink 의 알림

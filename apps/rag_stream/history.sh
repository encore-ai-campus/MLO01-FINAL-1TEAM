#!/bin/bash
# 문서 하나의 이력을 레이크에서 읽어 때 순서로 냄(한국 시각 · 일 · 판 · 결과 · trace_id). 도는 작업과 따로 읽음.
# 쓰는 법: docker compose run --rm --no-deps -T jobmanager /opt/rag/rag_stream/history.sh <문서 번호>
# 0 읽음(줄이 없으면 이력이 없는 문서이거나 빈 레이크) / 1 읽지 못함
. /opt/rag/rag_stream/lake.sh
read_lake() { found=$(flink run -t local -pym rag_stream.history -- "$1" 2>/dev/null); }

# 새벽에 파일을 합치는 동안(compact_lineage_lake) 읽던 파일이 없어질 수 있어 한 번 더
if ! read_lake "$1" && ! read_lake "$1"; then
    echo "이력을 읽지 못했습니다(이력이 없다는 뜻이 아님). 레이크의 자리와 열쇠, 깨진 파일을 확인하고 다시 돌립니다(README 5절)" >&2
    exit 1
fi
if grep -qx empty-lake <<< "$found"; then
    echo "레이크에 아직 아무것도 쌓이지 않았습니다. 켠 지 오래됐으면 README 4절을 봅니다" >&2
    exit 0
fi
grep $'\t' <<< "$found" || echo "이 문서의 이력이 없습니다" >&2  # 탭이 없는 줄은 Flink 의 알림

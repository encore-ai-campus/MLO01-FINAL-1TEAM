#!/bin/bash
# 슬롯을 지우고 첫 스냅샷부터 다시 읽게 함. 환경 변수: CONNECT_URL, ADMIN_DATABASE_URL(DBA 연결). 중간에 멈추면 까닭을 고치고 그대로 다시 돌림.
# 인자 없음: 버려진 슬롯(wal_status = lost)만. any: 살아 있는 슬롯도(lineage 의 체크포인트를 잃었을 때)
# 끊긴 사이에 들어와 멈춘 접수는 알려지지 않으므로, 끝난 뒤 README 의 조회문으로 한 번 봄.
set -euo pipefail
connector="$CONNECT_URL/connectors/rag-cdc"
slot() { psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 -Atc "SELECT $1 FROM pg_replication_slots WHERE slot_name = 'rag_cdc'"; }
status=$(slot wal_status)
if [[ "${1:-lost}" != any && -n "$status" && "$status" != lost ]]; then
    echo "슬롯이 살아 있음($status). 그래도 처음부터 읽으려면: $0 any" >&2
    exit 1
fi
curl -sf -X PUT "$connector/stop"
until curl -sf "$connector/status" | grep -q '"tasks":\[\]' && [[ "$(slot active)" != t ]]; do sleep 1; done
slot 'pg_drop_replication_slot(slot_name)'
curl -sf -X DELETE "$connector/offsets" && echo
curl -sf -X PUT "$connector/resume"

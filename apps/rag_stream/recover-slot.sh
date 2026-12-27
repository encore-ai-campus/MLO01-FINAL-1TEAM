#!/bin/bash
# 버려진 슬롯(wal_status = lost)을 지우고 첫 스냅샷부터 다시 읽게 함. 환경 변수: CONNECT_URL, ADMIN_DATABASE_URL(DBA 연결)
# 끊긴 사이에 들어와 멈춘 접수는 알려지지 않으므로, 끝난 뒤 README 의 조회문으로 한 번 봄.
set -euo pipefail
connector="$CONNECT_URL/connectors/rag-cdc"
curl -sf -X PUT "$connector/stop"
until curl -sf "$connector/status" | grep -q '"tasks":\[\]'; do sleep 1; done
psql "$ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 -Atc \
    "SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE slot_name = 'rag_cdc' AND wal_status = 'lost'"
curl -sf -X DELETE "$connector/offsets" && echo
curl -sf -X PUT "$connector/resume"

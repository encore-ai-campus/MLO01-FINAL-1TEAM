#!/bin/bash
# 돌고 있지 않은 작업을 마지막 체크포인트에서 이어 올림. 관리(jobmanager)가 뜰 때마다 돌고, 손으로 다시 돌려도 됨.
# 체크포인트가 없으면 이상 찾기는 올린 때부터, 계보 합치기는 토픽의 처음부터 읽음. 둘 다 돌 때까지 되풀이함(DB 나 Kafka 가 늦게 뜰 수 있음).
set -uo pipefail
export JVM_ARGS=-Xmx256m  # 올리는 명령은 관리와 같은 컨테이너에서 돎

submit() {
    # _metadata 가 있는 것만 끝까지 쓴 체크포인트. 이어받은 것은 새 체크포인트가 생기면 Flink 가 지움(-claimMode CLAIM)
    local last
    last=$(ls -t /checkpoints/"$1"/*/chk-*/_metadata 2>/dev/null | head -1)
    # shellcheck disable=SC2086
    flink run -d ${last:+-s file://${last%/_metadata} -claimMode CLAIM} \
        -Dexecution.checkpointing.dir=file:///checkpoints/"$1" -pym "rag_stream.$1" 2>&1 | { grep -vE 'add-exports|apache_beam|^\s+at ' || true; }
}

until curl -sf localhost:8081/overview | grep -q '"taskmanagers":[1-9]'; do sleep 2; done
while true; do
    waiting=0
    for job in anomalies lineage; do
        jobs=$(curl -sf localhost:8081/jobs/overview) || { waiting=1; continue; }
        # 끝난 작업(FAILED · CANCELED · FINISHED)만 다시 올림
        echo "$jobs" | grep -qE "\"name\":\"rag-$job\"[^{}]*\"state\":\"(INITIALIZING|CREATED|RUNNING|RESTARTING)\"" || submit "$job" || waiting=1
    done
    ((waiting)) || break
    echo "작업을 올리지 못해 30초 뒤에 다시 함"
    sleep 30
done

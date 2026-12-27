#!/bin/bash
# 돌고 있지 않은 작업을 마지막 체크포인트에서 이어 올림. 관리(jobmanager)가 뜰 때마다 돌고, 손으로 다시 돌려도 됨.
# 체크포인트가 없으면 이상 찾기는 지금부터, 계보 합치기는 토픽의 처음부터 읽음.
set -u
export JVM_ARGS=-Xmx256m  # 올리는 명령은 관리와 같은 컨테이너에서 돎
until curl -sf http://localhost:8081/overview | grep -q '"taskmanagers":[1-9]'; do sleep 2; done
for job in anomalies lineage; do
    if flink list -r 2>/dev/null | grep -q ": rag-$job "; then
        continue
    fi
    # _metadata 가 있는 것만 끝까지 쓴 체크포인트. 이어받은 것은 새 체크포인트가 생기면 Flink 가 지움(-claimMode CLAIM)
    last=$(ls -t /checkpoints/"$job"/*/chk-*/_metadata 2>/dev/null | head -1)
    # shellcheck disable=SC2086
    flink run -d ${last:+-s file://${last%/_metadata} -claimMode CLAIM} \
        -Dexecution.checkpointing.dir=file:///checkpoints/"$job" -pym "rag_stream.$job" 2>&1 | grep -vE 'add-exports|apache_beam'
done

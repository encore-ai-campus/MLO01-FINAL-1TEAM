#!/usr/bin/env bash
# Test the apply/revoke sequence against an expendable clone.
set -euo pipefail
r=/tmp/upmutok-phase2
export DOCKER_HOST="unix://$r/docker.sock"
export PATH="$r/bin:$PATH"
unset DOCKER_CONTEXT
[[ $(docker info --format '{{.DockerRootDir}}') == "$r/data" ]]
database=${1:?name of a new fixture database}
[[ $database =~ ^rag_v22_phase3_pipe(_[a-z0-9]+)?$ ]]
docker exec --user postgres upmutok-p2-db psql -XwqAt -p 25432 -U postgres -v ON_ERROR_STOP=1 \
    -d postgres -c "CREATE DATABASE $database TEMPLATE phase2_pipe_scope"

run() {
    docker exec -i --user postgres upmutok-p2-db psql -XwqAt -p 25432 -U postgres -v ON_ERROR_STOP=1 \
        --single-transaction -d "$database" <"infra/database/proposals/v2.2/$1"
}

run pipeline-privileges.rollback.sql
before=$(run pipeline-privileges.verify.sql)
run pipeline-privileges.sql
after=$(run pipeline-privileges.verify.sql)
run pipeline-privileges.rollback.sql
restored=$(run pipeline-privileges.verify.sql)
printf '%s\n' "$before" "$after" "$restored"
test "$before" = "$database|f|f|f|f|f"
test "$after" = "$database|t|t|t|f|f"
test "$restored" = "$before"
echo 'PASS: grant and rollback preserve DELETE/ACL denial'

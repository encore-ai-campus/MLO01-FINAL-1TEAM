#!/usr/bin/env bash
# Only called by the disposable migration worker. Never accept a DB URL or a source DB name.
set -euo pipefail
pg=${1:?missing fixture}
work=${2:?missing fixture scratch directory}
[[ $pg =~ ^db-cd-fixture-upgrade-[0-9]+-[0-9]+$ ]]
[[ $(docker inspect --format '{{.HostConfig.NetworkMode}}' "$pg") == none ]]
psql_lab() {
    docker exec -i --user postgres "$pg" psql -XwqAt -U postgres -v ON_ERROR_STOP=1 -d "$1" -c "$2"
}
[[ $(psql_lab postgres 'SHOW cluster_name') == local-init-disposable ]]
[[ $(psql_lab rag_v21_teamdev "SELECT count(*)=17 AND max(version)='20261223_04'
    AND bool_and(result='success') FROM db_release.migration_history") == t ]]

# Resolve only the dependencies imported by the lab. No project source or DB network during install.
deps=$(mktemp -d "$work/admin-deps.XXXXXX")
image=python:3.14-slim
user="$(id -u):$(id -g)"
docker run --rm --user "$user" --cap-drop ALL --security-opt no-new-privileges \
    -v "$deps:/deps" -v "$PWD/requirements.txt:/constraints.txt:ro" "$image" \
    python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --target /deps -c /constraints.txt asyncpg fastapi

# Both roles belong only to the newly created network-none fixture. No service secrets.
psql_lab postgres "ALTER ROLE rag_auth PASSWORD 'isolated-fixture'"
for scenario in full delivery expired rollback existing locked lifecycle demo personnel; do
    db="local_init_lab_$(python3 -c 'import uuid;print(uuid.uuid4().hex)')"
    [[ $db =~ ^local_init_lab_[0-9a-f]{32}$ ]]
    docker exec --user postgres "$pg" createdb -U postgres -T rag_v21_teamdev "$db"
    # The migration suite seeds old accounts. Clear only this scenario's disposable clone.
    psql_lab "$db" 'TRUNCATE public.user_account CASCADE' >/dev/null
    args=(exercise.py "$db" "$scenario")
    case "$scenario" in
        lifecycle|demo|personnel) args=("exercise_${scenario}.py" "$db") ;;
    esac
    docker run --rm --network "container:$pg" --read-only --user "$user" \
        --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec \
        -v "$deps:/deps:ro" -v "$PWD/apps:/apps:ro" \
        -v "$PWD/infra/rehearsal/first_admin:/lab:ro" -w /lab \
        -e PYTHONPATH=/apps:/deps -e PGPASSWORD=isolated-fixture \
        "$image" python -B "${args[@]}"
    docker exec --user postgres "$pg" dropdb -U postgres "$db"
    echo "PASS first administrator: $scenario"
done
psql_lab postgres 'ALTER ROLE rag_auth PASSWORD NULL'
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
    echo 'First administrator: 6 bootstrap cases, lifecycle, demo and personnel passed on isolated LOCAL clones.' >>"$GITHUB_STEP_SUMMARY"
fi

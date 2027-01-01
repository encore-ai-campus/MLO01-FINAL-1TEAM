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
COMPAT_AUTH_COMMIT=257555c73453c74019590e2f441c7271697a0bde
apps_mount="$PWD/apps"
case "${3:-local}" in
    local)
        [[ $(psql_lab rag_v21_teamdev "SELECT count(*)=17 AND max(version)='20261223_04'
            AND bool_and(result='success') FROM db_release.migration_history") == t ]]
        scenarios=(full delivery expired rollback existing locked lifecycle demo personnel)
        compat_apps=$(mktemp -d "$work/compat-apps.XXXXXX")
        cp -R "$PWD/apps/." "$compat_apps/"
        git show "$COMPAT_AUTH_COMMIT:apps/rag_api/auth/login.py" >"$compat_apps/rag_api/auth/login.py"
        git show "$COMPAT_AUTH_COMMIT:apps/rag_api/auth/managed_accounts.py" >"$compat_apps/rag_api/auth/managed_accounts.py"
        apps_mount="$compat_apps"
        ;;
    reviewed)
        [[ $(psql_lab rag_v21_teamdev "SELECT count(*)=27 AND max(version)='20261227_02'
            AND bool_and(result='success') FROM db_release.migration_history") == t ]]
        scenarios=(reviewed)
        compat_apps=$(mktemp -d "$work/compat-apps.XXXXXX")
        cp -R "$PWD/apps/." "$compat_apps/"
        git show "$COMPAT_AUTH_COMMIT:apps/rag_api/auth/login.py" >"$compat_apps/rag_api/auth/login.py"
        git show "$COMPAT_AUTH_COMMIT:apps/rag_api/auth/managed_accounts.py" >"$compat_apps/rag_api/auth/managed_accounts.py"
        apps_mount="$compat_apps"
        ;;
    end_date)
        [[ $(psql_lab rag_v21_teamdev "SELECT EXISTS (SELECT FROM db_release.migration_history
            WHERE version='20261231_02' AND result='success')
            AND bool_and(result='success') FROM db_release.migration_history") == t ]]
        scenarios=(end_date)
        ;;
    *) exit 2 ;;
esac

# Resolve only the dependencies imported by the lab. No project source or DB network during install.
deps=$(mktemp -d "$work/admin-deps.XXXXXX")
image=python:3.14-slim
user="$(id -u):$(id -g)"
docker run --rm --user "$user" --cap-drop ALL --security-opt no-new-privileges \
    -v "$deps:/deps" -v "$PWD/requirements.txt:/constraints.txt:ro" "$image" \
    python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    --target /deps -c /constraints.txt asyncpg fastapi bcrypt prometheus-client pyyaml

# Both roles belong only to the newly created network-none fixture. No service secrets.
psql_lab postgres "ALTER ROLE rag_auth PASSWORD 'isolated-fixture'"
for scenario in "${scenarios[@]}"; do
    db="local_init_lab_$(python3 -c 'import uuid;print(uuid.uuid4().hex)')"
    [[ $db =~ ^local_init_lab_[0-9a-f]{32}$ ]]
    docker exec --user postgres "$pg" createdb -U postgres -T rag_v21_teamdev "$db"
    # The migration suite seeds old accounts. Clear only this scenario's disposable clone.
    psql_lab "$db" 'TRUNCATE public.user_account CASCADE' >/dev/null
    args=(exercise.py "$db" "$scenario")
    case "$scenario" in
        lifecycle|demo|personnel|reviewed|end_date) args=("exercise_${scenario}.py" "$db") ;;
    esac
    docker run --rm --network "container:$pg" --read-only --user "$user" \
        --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,noexec \
        -v "$deps:/deps:ro" -v "$apps_mount:/apps:ro" \
        -v "$PWD/infra/rehearsal/first_admin:/repo/infra/rehearsal/first_admin:ro" -w /repo/infra/rehearsal/first_admin \
        -v "$PWD/infra/database:/repo/infra/database:ro" -e PYTHONPATH=/apps:/deps:/repo/infra/database -e PGPASSWORD=isolated-fixture \
        "$image" python -B "${args[@]}"
    docker exec --user postgres "$pg" dropdb -U postgres "$db"
    echo "PASS first administrator: $scenario"
done
psql_lab postgres 'ALTER ROLE rag_auth PASSWORD NULL'
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
    echo "First administrator scenarios on isolated clones passed: ${scenarios[*]}" >>"$GITHUB_STEP_SUMMARY"
fi

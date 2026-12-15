#!/usr/bin/env bash
# Use a disposable GitHub-hosted runner or the Phase 2 private WSL daemon.
set -euo pipefail
if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ]]; then
    [[ ${DOCKER_HOST:-} == unix:///tmp/upmutok-phase2/docker.sock ]]
    [[ $(docker info --format '{{.DockerRootDir}}') == /tmp/upmutok-phase2/data ]]
fi
contract=${1:?expected v1.12 or v2.2}
case "$contract" in
    v1.12) database=rag_dev; revision=3f52cf4fca82dd832d0b1628d1298ed5c4e322e6 ;;
    v2.2) database=rag_v21_teamdev ;;
    *) exit 2 ;;
esac
work=$(mktemp -d)
chmod 700 "$work"
compose=(docker compose -p app --project-directory "$work" -f "$work/compose.yml")
cleanup() {
    local result=$?
    if (( result != 0 )); then
        docker logs rag-api 2>&1 |
            grep -oE 'asyncpg\.exceptions\.[[:alpha:]]+Error:' | sort -u >&2 || true
    fi
    "${compose[@]}" down >/dev/null 2>&1 || true
    docker rm -f rag-cd-db >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT
cp infra/app/compose.yml "$work/compose.yml"
app_password=$(openssl rand -hex 24)
image=${APP_REHEARSAL_IMAGE:-rag-api:ci}
if [[ "$contract" == v1.12 ]]; then
    image=rag-api:ci-legacy
    legacy=${APP_REHEARSAL_LEGACY_SOURCE:-"$work/legacy"}
    if [[ ! -d "$legacy" ]]; then
        mkdir "$legacy"
        git archive "$revision" | tar -x -C "$legacy"
    fi
    docker build --network host -f "$legacy/infra/app/Dockerfile" -t "$image" "$legacy"
fi
cat > "$work/.env" <<ENV
RAG_IMAGE=$image
DATABASE_URL=postgresql://rag_app:$app_password@rag-cd-db:5432/$database
RAG_DB_CONTRACT=$contract
RAG_DB_NAME=$database
ACTIVE_PACKS=base,it_service
DB_POOL_SIZE=2
VECTOR_CHANNEL_ENABLED=false
ENV
if [[ "$contract" == v2.2 ]]; then
    auth_password=$(openssl rand -hex 24)
    cat >>"$work/.env" <<ENV
AUTH_MODE=local
AUTH_REQUIRED=true
AUTH_PUBLIC_ORIGIN=https://app-ci.example.invalid
AUTH_HMAC_KEY=$(openssl rand -hex 32)
AUTH_DATABASE_URL=postgresql://rag_auth:$auth_password@rag-cd-db:5432/$database
ENV
fi
"${compose[@]}" create rag-api
db_image=$(tr -d '\r' <infra/database/compose.yml | awk '$1 == "image:" {print $2; exit}')
docker run -d --name rag-cd-db --network app_default --shm-size 512m \
    -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" -e POSTGRES_DB="$database" "$db_image" \
    -c shared_preload_libraries=timescaledb,pg_textsearch
for attempt in $(seq 1 60); do
    if docker exec rag-cd-db pg_isready -h 127.0.0.1 -U postgres; then break; fi
    test "$attempt" != 60
    sleep 2
done
if [[ ${DOCKER_HOST:-} == unix:///tmp/upmutok-phase2/docker.sock ]]; then
    # The private WSL daemon runs without iptables. Docker's embedded DNS
    # uses network namespace NAT, so use the disposable container address.
    address=$(docker inspect -f '{{(index .NetworkSettings.Networks "app_default").IPAddress}}' rag-cd-db)
    [[ $address =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
    sed -i "s/@rag-cd-db:/@$address:/g" "$work/.env"
fi
db() { docker exec -i --user postgres rag-cd-db psql -X -U postgres -d "$database" -v ON_ERROR_STOP=1 "$@"; }
db -v password="$app_password" <<'SQL'
CREATE ROLE rag_app LOGIN PASSWORD :'password';
SQL
if [[ "$contract" == v1.12 ]]; then
    db < db/legacy/init-v1.12.sql
    db -c 'GRANT SELECT ON departments, ontology_concepts, documents, document_versions, chunks TO rag_app'
else
    db -v password="$auth_password" <<'SQL'
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_monitor LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_auth LOGIN PASSWORD :'password';
CREATE ROLE rag_db_migrator NOLOGIN;
SQL
    cat db/init.sql infra/database/schema-v2.1-roles.sql | db
    db -c "GRANT CONNECT ON DATABASE $database TO rag_auth"
    db -c 'GRANT SELECT ON ALL TABLES IN SCHEMA public TO rag_db_migrator' \
       -c 'ALTER TABLE public.document OWNER TO rag_db_migrator' \
       -c 'ALTER TABLE public.department OWNER TO rag_db_migrator'
    db <infra/rehearsal/fixtures/prepare-rag-v22-owners.sql
    db <infra/rehearsal/fixtures/prepare-local-auth.sql
    for schema in local-auth-v22 rag-v22; do
        { printf 'BEGIN; SET LOCAL ROLE rag_db_migrator;\n'; cat "infra/rehearsal/fixtures/$schema.sql"; printf '\nCOMMIT;\n'; } | db
    done
    (umask 077; openssl rand -hex 24 >"$work/login-password")
    db -v password="$(cat "$work/login-password")" <<'SQL'
INSERT INTO public.user_account
    (login_id, name, password_hash, requested_dept_code, dept_code, status, role, approved_at)
VALUES ('app-ci', 'Isolated smoke account', public.crypt(:'password', public.gen_salt('bf', 4)),
        'HR', 'HR', 'active', 'employee', now());
SQL
fi
"${compose[@]}" up -d --no-build --pull never rag-api
docker build -t rag-api:cd-good - <<DOCKER
FROM $image
LABEL org.opencontainers.image.revision="isolated-good"
DOCKER
docker build -t rag-api:cd-broken - <<DOCKER
FROM $image
CMD ["python", "-c", "import time; time.sleep(180)"]
DOCKER
python3 infra/app/tests/rehearse_pull_deploy.py "$work" "$contract" "$database"

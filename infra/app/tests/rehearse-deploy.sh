#!/usr/bin/env bash
# Runs on an isolated GitHub-hosted runner only.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
case ${1:?DB contract required} in
    v1.12) database=rag_dev; schema=db/legacy/init-v1.12.sql ;;
    v2.1) database=rag_v21_app_ci; schema=db/init.sql ;;
    v2.2) database=rag_v22_app_ci; schema=db/init.sql ;;
    *) echo "Unknown rehearsal DB contract" >&2; exit 2 ;;
esac
contract=$1
work=$(mktemp -d)
chmod 700 "$work"
cp infra/app/compose.yml "$work/compose.yml"
app_password=$(openssl rand -hex 24)
cat > "$work/.env" <<ENV
RAG_IMAGE=rag-api:ci
DATABASE_URL=postgresql://rag_app:$app_password@rag-cd-db:5432/$database
RAG_DB_CONTRACT=$contract
RAG_DB_NAME=$database
ACTIVE_PACKS=base,it_service
DB_POOL_SIZE=2
VECTOR_CHANNEL_ENABLED=false
ENV
if [[ $contract == v2.2 ]]; then
    auth_password=$(openssl rand -hex 24)
    openssl rand -hex 24 > "$work/login-password"
    cat >> "$work/.env" <<ENV
AUTH_DATABASE_URL=postgresql://rag_auth:$auth_password@rag-cd-db:5432/$database
AUTH_PUBLIC_ORIGIN=https://app-ci.example.invalid
AUTH_HMAC_KEY=$(openssl rand -hex 32)
ENV
fi
compose=(docker compose -p app --project-directory "$work" -f "$work/compose.yml")
cleanup() {
    local result=$?
    if (( result != 0 )); then
        # Report only exception types, since application log messages can contain secrets.
        docker logs rag-api 2>&1 |
            grep -oE 'asyncpg\.exceptions\.[[:alpha:]]+Error:' | sort -u >&2 || true
    fi
    "${compose[@]}" down >/dev/null 2>&1 || true
    docker rm -f rag-cd-db >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT
"${compose[@]}" create rag-api
db_image=$(awk '$1 == "image:" {print $2}' infra/database/compose.yml)
docker run -d --name rag-cd-db --network app_default --shm-size 512m \
    -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" -e POSTGRES_DB="$database" "$db_image" \
    -c shared_preload_libraries=timescaledb,pg_textsearch
for attempt in $(seq 1 60); do
    if docker exec rag-cd-db pg_isready -h 127.0.0.1 -U postgres; then break; fi
    test "$attempt" != 60
    sleep 2
done
db() { docker exec -i --user postgres rag-cd-db psql -X -U postgres -d "$database" -v ON_ERROR_STOP=1 "$@"; }
echo "Initializing isolated DB contract $contract"
db < "$schema"
db <<SQL
CREATE ROLE rag_app LOGIN PASSWORD '$app_password';
SQL
if [[ $contract == v1.12 ]]; then
    db -c 'GRANT SELECT ON departments, ontology_concepts, documents, document_versions, chunks TO rag_app'
else
    db <<'SQL'
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
SQL
    db < infra/database/schema-v2.1-roles.sql
fi
if [[ $contract == v2.2 ]]; then
    db <<SQL
CREATE ROLE rag_auth LOGIN PASSWORD '$auth_password';
GRANT CONNECT ON DATABASE $database TO rag_auth;
GRANT USAGE ON SCHEMA public TO rag_auth;
SQL
    db < infra/database/v2.2/login.sql
    db <<SQL
INSERT INTO public.user_account (login_id, name, status, dept_code, password_hash)
VALUES ('app-ci', 'APP CI', 'active', 'HR', public.crypt('$(< "$work/login-password")', public.gen_salt('bf')));
SQL
fi
"${compose[@]}" up -d --no-build --pull never rag-api
docker build -t rag-api:cd-good - <<'DOCKER'
FROM rag-api:ci
LABEL org.opencontainers.image.revision="isolated-good"
DOCKER
docker build -t rag-api:cd-broken - <<'DOCKER'
FROM rag-api:ci
CMD ["python", "-c", "import time; time.sleep(180)"]
DOCKER
python3 infra/app/tests/rehearse_pull_deploy.py "$work" "$contract" "$database"

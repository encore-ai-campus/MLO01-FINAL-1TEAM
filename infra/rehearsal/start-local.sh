#!/usr/bin/env bash
# Requires bootstrap-v22.sh and the reviewed images in the private WSL daemon.
set -euo pipefail
r=/tmp/upmutok-phase2
export DOCKER_HOST="unix://$r/docker.sock"
export PATH="$r/bin:$PATH"
unset DOCKER_CONTEXT
[[ $(docker info --format '{{.DockerRootDir}}') == "$r/data" ]]
database=${PHASE2_DATABASE:-rag_v21_teamdev}
[[ $database =~ ^(rag_v21_teamdev|rag_v22_[a-z0-9_]+)$ ]]
mkdir -p "$r/tls"
openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj '/CN=127.0.0.1' \
  -addext 'subjectAltName=IP:127.0.0.1,DNS:localhost' -keyout "$r/tls/tls.key" -out "$r/tls/tls.crt" 2>/dev/null
proxy=infra/reverse-proxy
sed -e 's/APP01_TLS_FQDN/localhost/g' -e 's/APP01_TLS_PORT/28444/g' \
    -e 's|/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt|/fixture/tls.crt|' \
    -e 's|/etc/nginx/snippets/upmutok-web-ui-proxy.conf|/fixture/web-ui-proxy.conf|' \
    "$proxy/web01-local-auth.conf.example" >"$r/tls/web-local-auth.conf"
sed 's/:8010/:28010/' "$proxy/upmutok-web-ui-proxy.conf" >"$r/tls/web-ui-proxy.conf"
sed -e 's/192\.168\.0\.[0-9]\+/127.0.0.1/g' -e 's/APP01_TLS_FQDN/localhost/g' \
    -e 's/APP01_TLS_PORT/28444/g' -e 's/:8000;/:28000;/' \
    -e 's|/etc/nginx/ssl/APP01_INTERNAL_CERT\.|/fixture/tls.|' \
    "$proxy/app01-internal-tls.conf.example" >"$r/tls/app-internal-tls.conf"
sed -e 's/PIPE01_TLS_FQDN/localhost/g' -e 's/PIPE01_TLS_PORT/28445/g' \
    -e 's|/usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt|/fixture/tls.crt|' \
    "$proxy/web01-pipe-intake.conf.example" >"$r/tls/web-pipe-intake.conf"
sed -e 's/192\.168\.0\.[0-9]\+/127.0.0.1/g' -e 's/PIPE01_TLS_FQDN/localhost/g' \
    -e 's/PIPE01_TLS_PORT/28445/g' -e 's/:8021;/:28021;/' \
    -e 's|/etc/nginx/ssl/PIPE01_INTERNAL_CERT\.|/fixture/tls.|' \
    "$proxy/pipe01-internal-tls.conf.example" >"$r/tls/pipe-internal-tls.conf"
docker exec -i --user postgres upmutok-p2-db psql -XwqAt -p 25432 -U postgres \
  -v ON_ERROR_STOP=1 -d "$database" <<'SQL'
INSERT INTO user_account(login_id,name,password_hash,requested_dept_code,dept_code,status,role,approved_at)
VALUES ('phase2employee','Fixture employee',crypt('phase2-only-password',gen_salt('bf',4)),
        'HR','HR','active','employee',now()),
       ('phase2manager','Fixture manager',crypt('phase2-only-password',gen_salt('bf',4)),
        'FIN','FIN','active','dept_manager',now()),
       ('phase2pending','Fixture application',crypt('phase2-only-password',gen_salt('bf',4)),
        'HR',NULL,'pending','new_hire',NULL)
ON CONFLICT (login_id) DO NOTHING;
INSERT INTO document(doc_id,title,doc_type,knowledge_pack,dept_owner,allowed_depts,security_level)
VALUES ('P2-PUBLIC','phase2 public document','official_policy','it_service','HR',ARRAY['PUBLIC'],'D'),
       ('P2-PRIVATE','phase2 private document','official_policy','it_service','HR',ARRAY['HR'],'A')
ON CONFLICT (doc_id) DO NOTHING;
INSERT INTO document_version(doc_id,doc_version,raw_markdown,content_hash,effective_from)
SELECT doc_id,'v1','phase2 fixture content',repeat('0',64),current_date
FROM document WHERE doc_id IN ('P2-PUBLIC','P2-PRIVATE') AND current_version_id IS NULL;
UPDATE document AS d SET current_version_id = v.version_id
FROM document_version AS v WHERE d.doc_id = v.doc_id AND d.doc_id IN ('P2-PUBLIC','P2-PRIVATE');
SQL
app_image=${PHASE2_APP_IMAGE:-upmutok-phase2/app:local}
web_image=${PHASE2_WEB_IMAGE:-upmutok-phase2/web:local}
origin=https://127.0.0.1:28443
docker run -d --name upmutok-p2-app --network host \
  -e FORWARDED_ALLOW_IPS=127.0.0.1 \
  -v "$r/tokenizer.json:/fixture/tokenizer.json:ro" -e EMBED_TOKENIZER_PATH=/fixture/tokenizer.json \
  -e DATABASE_URL="postgresql://rag_app:phase2-app@127.0.0.1:25432/$database" \
  -e AUTH_MODE=local -e AUTH_PUBLIC_ORIGIN="$origin" \
  -e AUTH_HMAC_KEY=phase2-isolated-only-example-key-12345678 \
  -e AUTH_DATABASE_URL="postgresql://rag_auth:phase2-auth@127.0.0.1:25432/$database" \
  -e AUTH_ACCOUNT_DATABASE_URL \
  -e AUTH_ACCOUNT_WRITES_ENABLED \
  -e AUTH_SETUP_PASSWORD_MIN_LENGTH \
  -e ACTIVE_PACKS=base,it_service -e VECTOR_CHANNEL_ENABLED=false "$app_image" \
  uvicorn rag_api.main:app --host 127.0.0.1 --port 28000 --no-access-log >/dev/null
docker run -d --name upmutok-p2-web --network host \
  -v "$r/tls/tls.crt:/fixture/tls.crt:ro" -e APP_API_CA_FILE=/fixture/tls.crt \
  -e APP_API_ORIGIN=https://127.0.0.1:28444 -e WEB_PUBLIC_ORIGIN="$origin" \
  -e FORWARDED_ALLOW_IPS=127.0.0.1 -e WEB_LOCAL_LOGIN_ENABLED=true "$web_image" \
  uvicorn ui.main:app --host 127.0.0.1 --port 28010 --no-access-log --proxy-headers >/dev/null
docker run -d --name upmutok-p2-nginx --network host \
  -v "$PWD/infra/rehearsal/nginx.conf:/etc/nginx/conf.d/default.conf:ro" \
  -v "$r/tls:/fixture:ro" nginx:stable-alpine >/dev/null
docker exec upmutok-p2-nginx nginx -t
for i in $(seq 1 45); do
  if curl -fsS --cacert "$r/tls/tls.crt" "$origin/readyz" >/dev/null 2>&1; then
    echo "APP, WEB and Nginx are ready"
    exit 0
  fi
  sleep 1
done
docker logs --tail 18 upmutok-p2-app
docker logs --tail 10 upmutok-p2-web
exit 1

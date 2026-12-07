#!/usr/bin/env bash
# Requires the private DB fixture, versioned S3 test double and the PIPE image.
set -euo pipefail
r=/tmp/upmutok-phase2
export DOCKER_HOST="unix://$r/docker.sock"
export PATH="$r/bin:$PATH"
unset DOCKER_CONTEXT
[[ $(docker info --format '{{.DockerRootDir}}') == "$r/data" ]]
image=upmutok-phase2/pipe:review
database=phase2_pipe_scope
auth=()
if [[ ${PHASE2_PIPE_LOCAL_AUTH:-false} == true ]]; then
  database=rag_v21_teamdev
  auth=(-e PIPE_AUTH_APP_ORIGIN=https://127.0.0.1:28444 -e PIPE_AUTH_PUBLIC_ORIGIN=https://127.0.0.1:28443
    -e PIPE_AUTH_CA_FILE=/fixture/tls.crt -v "$r/tls/tls.crt:/fixture/tls.crt:ro")
fi
docker exec -i --user postgres upmutok-p2-db psql -XwqAt -p 25432 -U postgres \
  -v ON_ERROR_STOP=1 -d "$database" <<'SQL'
INSERT INTO user_account(user_id,login_id,name,requested_dept_code,dept_code,status,role,approved_at)
VALUES ('00000000-0000-0000-0000-00000000200a','pipefixture','Fixture manager','FIN','FIN','active','dept_manager',now())
ON CONFLICT (login_id) DO NOTHING;
SQL
aws=(-e AWS_ACCESS_KEY_ID=test -e AWS_SECRET_ACCESS_KEY=test -e AWS_DEFAULT_REGION=us-east-1)
script=(--mount "type=bind,src=$PWD/infra/rehearsal/pipe-smoke.py,dst=/fixture/pipe_smoke.py,readonly")
docker run --rm --network host "${aws[@]}" "${script[@]}" --workdir /fixture \
  "$image" python -c 'import pipe_smoke; pipe_smoke.create_bucket()'
runtime=(--network host "${aws[@]}" -e S3_ENDPOINT_URL=http://127.0.0.1:29000
  -e RAW_BUCKET=phase2-pipe-originals -e ACTIVE_PACKS=base,it_service
  -e "DATABASE_URL=postgresql://rag_pipeline:phase2-pipe@127.0.0.1:25432/$database"
  --mount "type=bind,src=$r/tokenizer.json,dst=/fixture/tokenizer.json,readonly"
  -e EMBED_TOKENIZER_PATH=/fixture/tokenizer.json -e EMBED_BASE_URL=http://127.0.0.1:28021/v1
  -e WORKER_CONCURRENCY=1)
docker run -d --name upmutok-p2-intake "${runtime[@]}" "${auth[@]}" \
  --mount "type=bind,src=$PWD/infra/rehearsal/pipe-fixture.py,dst=/fixture/pipe_fixture.py,readonly" \
  "$image" uvicorn --app-dir /fixture pipe_fixture:app --host 127.0.0.1 --port 28021 --no-access-log >/dev/null
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:28021/healthz >/dev/null 2>&1; then break; fi
  if [[ $i == 30 ]]; then docker logs --tail 25 upmutok-p2-intake; exit 1; fi
  sleep 1
done
docker run -d --name upmutok-p2-worker "${runtime[@]}" "$image" python -m rag_pipeline.worker >/dev/null
docker restart upmutok-p2-worker >/dev/null
if [[ ${PHASE2_PIPE_LOCAL_AUTH:-false} == true ]]; then
  docker run --rm --network host "${aws[@]}" "${script[@]}" --workdir /fixture \
    -v "$r/tls/tls.crt:/fixture/tls.crt:ro" "$image" python -c 'import pipe_smoke; pipe_smoke.submit_local()'
else
  docker run --rm --network host "${aws[@]}" "${script[@]}" --workdir /fixture \
    "$image" python -c 'import pipe_smoke; pipe_smoke.submit()'
fi

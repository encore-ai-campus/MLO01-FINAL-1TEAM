#!/usr/bin/env bash
# Run only in a disposable local Linux engine, after building the candidate.
set -euo pipefail
: "${DOCKER_HOST:?private Docker endpoint required}" "${AD_LAB:?fresh isolated fixture directory required}"
[[ "$DOCKER_HOST" == "unix://$AD_LAB/docker.sock" ]]
[[ "$(docker info --format '{{.DockerRootDir}}')" == "$AD_LAB/data" ]]
[[ "$(docker ps -aq)" == "" && ! -e "$AD_LAB/state" ]]
image=$(docker image inspect "$1" --format '{{.Id}}')
[[ "$(docker image inspect "$image" --format '{{.Config.User}}')" == 65532:65532 ]]
common=(--pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777 --pids-limit 32 --memory 128m
        --cpus 0.25 --restart no)
docker run --rm "${common[@]}" -e AD_CANDIDATE=rehearsal "$image"
echo "image rehearsal: ok"
# Synthetic non-secret markers. Never mount a production secret or the Docker socket.
install -d -m 0700 -o 65532 -g 65532 "$AD_LAB/state"
for name in ad_auth ad_prov; do
    printf 'fixture-%s\n' "$name" > "$AD_LAB/$name"
    chown 65532:65532 "$AD_LAB/$name"
    chmod 0400 "$AD_LAB/$name"
done
probe='import os,sys
from ad_worker.probe import check_container
from ad_worker.transport import check_role_mount
check_container()
p=check_role_mount(sys.argv[1])
assert os.getuid()==65532 and os.getgid()==65532
assert os.statvfs(p).f_flag & os.ST_RDONLY
assert {x.name for x in p.parent.iterdir()}=={p.name}
assert os.listdir("/sys/class/net")==["lo"]
print(sys.argv[1], "uid=65532 readonly=true isolated=true")'
auth=(-v "$AD_LAB/ad_auth:/run/secrets/ad_auth:ro")
prov=(-v "$AD_LAB/ad_prov:/run/secrets/ad_prov:ro")
python=(--entrypoint /usr/local/bin/python)
docker run --rm "${common[@]}" "${auth[@]}" "${python[@]}" "$image" -B -c "$probe" auth
docker run --rm "${common[@]}" "${prov[@]}" "${python[@]}" "$image" -B -c "$probe" worker
for bad in auth worker; do
    if docker run --rm "${common[@]}" "${auth[@]}" "${prov[@]}" "${python[@]}" "$image" -B -c "$probe" "$bad" >"$AD_LAB/check" 2>&1; then
        echo 'unexpected mixed marker success' >&2; exit 1
    fi
    grep -q 'mixed credential mounts' "$AD_LAB/check"
done
echo "mixed projections rejected: 2/2"
runtime=("${common[@]}" "${python[@]}" -e PYTHONPATH=/opt/worker
         -v "$AD_LAB/state:/state:rw" -v "$PWD/infra/ad-worker/docker_recovery.py:/verify.py:ro")
wait_for_checkpoint() {
    for i in {1..60}; do
        if [[ "$(docker logs ad-checkpoint | grep -c '^offline_checkpoint$')" -eq "$1" ]]; then return; fi
        sleep 0.25
    done
    docker logs ad-checkpoint; exit 1
}
id=$(docker run -d --name ad-checkpoint "${runtime[@]}" "$image" -B /verify.py wait)
wait_for_checkpoint 1
docker restart -t 10 ad-checkpoint >/dev/null
wait_for_checkpoint 2
[[ "$(docker inspect ad-checkpoint --format '{{.Id}}')" == "$id" ]]
docker stop -t 10 ad-checkpoint >/dev/null
[[ "$(docker inspect ad-checkpoint --format '{{.State.Status}} {{.State.ExitCode}}')" == 'exited 0' ]]
docker rm ad-checkpoint >/dev/null
echo "same container restarted, graceful stop: ok"
for result in recovered duplicate_suppressed; do
    new=$(docker create --name ad-checkpoint "${runtime[@]}" "$image" -B /verify.py resume)
    [[ "$new" != "$id" ]]; id=$new
    docker start -a ad-checkpoint | tee "$AD_LAB/recovery"
    [[ "$(docker inspect ad-checkpoint --format '{{.State.ExitCode}}')" == 0 ]]
    grep -q "\"result\": \"$result\"" "$AD_LAB/recovery"
    docker rm ad-checkpoint >/dev/null
done
[[ "$(docker ps -aq)" == '' ]]
echo 'recreation, recovery, replay: ok; remaining containers=0'

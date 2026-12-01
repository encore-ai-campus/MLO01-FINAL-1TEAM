#!/usr/bin/env bash
# Restore a verified source backup to a disposable network-isolated container.
set -Eeuo pipefail
umask 077
export LC_ALL=C

[[ $# -ge 1 && $# -le 2 && (${2:-} == '' || ${2:-} == --verify-seeds) &&
   $EUID == 0 && $(hostname -s) == db01 ]] || {
    echo 'Usage on DB01: sudo bash restore-v1.12-backup.sh /opt/database/v21-source-backup.XXXXXXXX [--verify-seeds]' >&2
    exit 2
}
backup=$1
[[ $backup =~ ^/opt/database/v21-source-backup\.[A-Za-z0-9]{8}$ &&
   ! -L $backup && $(stat -c '%u:%a' -- "$backup") == 0:700 ]] || {
    echo 'Expected a private root-owned backup directory.' >&2
    exit 2
}
for file in rag_dev.dump rag_dev.dump.sha256 container.txt image-digests.txt; do
    [[ -f $backup/$file && ! -L $backup/$file ]] || { echo "Missing regular backup file: $file" >&2; exit 2; }
done
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
test -s "$root/profile-v1.12-restore.sql"
test -s "$root/db01-inventory.sql"
if [[ ${2:-} == --verify-seeds ]]; then
    init="$root/../../db/init.sql"
    expected_init=79ec7365a34dace6795692218517ac00ac67d45baca29f273c4fa89268db45ac
    [[ $(sha256sum "$init" | cut -d' ' -f1) == "$expected_init" ]] || {
        echo 'Unverified v2.1 initializer.' >&2
        exit 1
    }
fi

exec 9>"$backup/.restore.lock"
flock -n 9 || { echo 'A restore for this backup is already running.' >&2; exit 1; }
archive="$backup/rag_dev.dump"
checksum=$(cat -- "$backup/rag_dev.dump.sha256")
[[ $checksum =~ ^[a-f0-9]{64}\ \ rag_dev\.dump$ ]] || { echo 'Unexpected checksum file.' >&2; exit 1; }
(cd "$backup" && sha256sum -c rag_dev.dump.sha256)

docker=(docker --host unix:///var/run/docker.sock)
read -r image state <"$backup/container.txt"
[[ $image =~ ^sha256:[0-9a-f]{64}$ && $state == running ]]
live_image=$("${docker[@]}" inspect -f '{{.Image}}' rag-postgres)
[[ $live_image == "$image" ]] || { echo 'The source container image changed since backup.' >&2; exit 1; }
current_digests=$("${docker[@]}" image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' "$image" | sed '/^$/d' | sort -u)
recorded_digests=$(sed '/^$/d' "$backup/image-digests.txt" | sort -u)
[[ -n $current_digests && $current_digests == "$recorded_digests" ]] || { echo 'Image digest mismatch or unavailable.' >&2; exit 1; }
printf '%s\n' "$current_digests"

awk '/^MemAvailable:/ {exit ($2 < 1600000)}' /proc/meminfo || { echo 'Insufficient memory headroom.' >&2; exit 1; }
docker_root=$("${docker[@]}" info -f '{{.DockerRootDir}}')
free_kib=$(df --output=avail -- "$docker_root" | tail -n 1)
source_size=$("${docker[@]}" exec --user postgres rag-postgres psql -XwAt -U postgres -d rag_dev -c 'SELECT pg_database_size(current_database())')
[[ $source_size =~ ^[0-9]+$ && $free_kib =~ ^[[:space:]]*[0-9]+$ ]]
(( free_kib * 1024 > 3 * source_size + 3 * 1024 * 1024 * 1024 )) || { echo 'Insufficient Docker storage headroom.' >&2; exit 1; }
report=$(mktemp -d "$backup/restore-test.XXXXXXXX")
log="$report/restore.log"
printf 'Private restore evidence: %s\n' "$report"

scratch=""
cleanup() {
    local result=$?
    trap - EXIT INT TERM
    if [[ -n $scratch ]] && ! "${docker[@]}" stop -t 20 "$scratch" >/dev/null; then
        echo "Scratch container still needs cleanup: $scratch" >&2
        [[ $result != 0 ]] || result=1
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
scratch=$("${docker[@]}" run -d --rm --pull never --network none --cpus 0.5 --memory 1g --memory-swap 1g \
    --label org.officemanlab.purpose=database-restore-verification \
    -e POSTGRES_HOST_AUTH_METHOD=trust "$image" -c shared_preload_libraries=timescaledb,pg_textsearch -c timezone=Asia/Seoul)
[[ $scratch =~ ^[0-9a-f]{64}$ ]]
run() { "${docker[@]}" exec -i --user postgres "$scratch" "$@"; }
ready=false
for _ in $(seq 1 90); do
    if run pg_isready -h 127.0.0.1 -U postgres >/dev/null; then ready=true; break; fi
    sleep 1
done
[[ $ready == true ]]
run pg_restore --list <"$archive" >"$report/archive.list" 2>>"$log"
run createdb -w -U postgres --template template0 rag_legacy_restore
psql_scratch() { run psql -Xw -v ON_ERROR_STOP=1 -U postgres -d rag_legacy_restore "$@"; }
timescale=false
if grep -Eq ' EXTENSION - timescaledb[[:space:]]*$' "$report/archive.list"; then
    timescale=true
    psql_scratch -c 'CREATE EXTENSION IF NOT EXISTS timescaledb' -c 'SELECT timescaledb_pre_restore()' >>"$log" 2>&1
fi
run pg_restore -w -U postgres --exit-on-error --single-transaction --no-owner --no-privileges \
    -d rag_legacy_restore <"$archive" >>"$log" 2>&1
if [[ $timescale == true ]]; then
    psql_scratch -c 'SELECT timescaledb_post_restore()' >>"$log" 2>&1
fi
psql_scratch -f - <"$root/db01-inventory.sql" >"$report/restored-inventory.txt" 2>"$report/inventory.log"
psql_scratch -qAt -f - <"$root/profile-v1.12-restore.sql" >"$report/source-profile.txt" 2>"$report/profile.log"
printf 'Archive restored with matching image in a network-isolated scratch container. Ownership and ACL were excluded.\n'
cat -- "$report/source-profile.txt"

if [[ ${2:-} == --verify-seeds ]]; then
    # Catalog inspection only and only through the original container.
    "${docker[@]}" exec -i --user postgres rag-postgres psql -Xw -v ON_ERROR_STOP=1 -U postgres -d rag_dev -f - \
        <"$root/db01-service-role-audit.sql" >"$report/live-role-audit.txt" 2>"$report/live-role-audit.log"

    # These roles and mutations exist only in the disposable restore container.
    run psql -Xw -v ON_ERROR_STOP=1 -U postgres -d postgres >>"$log" 2>&1 <<'SQL'
CREATE ROLE rag_app LOGIN;
CREATE ROLE rag_pipeline LOGIN;
CREATE ROLE rag_batch LOGIN;
CREATE ROLE rag_admin LOGIN;
CREATE ROLE rag_monitor LOGIN;
SQL
    run createdb -w -U postgres --template template0 rag_v21_seed_verify
    {
        printf 'BEGIN;\nSET LOCAL search_path = public, pg_catalog;\n'
        sed '/^BEGIN;$/d; /^COMMIT;$/d' "$init"
        cat "$root/schema-v2.1-roles.sql" "$root/schema-v2.1-verify.sql"
        printf '\nCOMMIT;\n'
    } | run psql -Xw -v ON_ERROR_STOP=1 -U postgres -d rag_v21_seed_verify -f - >>"$log" 2>&1
    run psql -XwqAt -v ON_ERROR_STOP=1 -U postgres -d rag_v21_seed_verify -f - \
        <"$root/verify-v1.12-seed-transition.sql" >"$report/seed-transition.txt" 2>>"$log"
    cat -- "$report/seed-transition.txt"
    echo 'PASS: protected-source seed comparison, isolated target role policy, and read-only live-role inventory'
fi

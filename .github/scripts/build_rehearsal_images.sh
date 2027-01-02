#!/usr/bin/env bash
# One disposable hosted runner. Keep the image tags and Dockerfiles under test.
set -euo pipefail

app=$(python3 -I apps/rag_shared/image_db.py APP)
pipe=$(python3 -I apps/rag_shared/image_db.py PIPE)
pg=$(awk '$1 == "image:" {sub(/\r$/, "", $2); print $2}' infra/database/compose.yml)
[[ $pg =~ ^[^[:space:]]+@sha256:[0-9a-f]{64}$ ]]

timed() {
    local target=$1 rc=0
    shift
    SECONDS=0
    "$@" || rc=$?
    printf 'Rehearsal image %s: %ds, exit %d\n' "$target" "$SECONDS" "$rc"
    return "$rc"
}

case "$1" in
    with-legacy|current-only) mode=$1 ;;
    *) exit 2 ;;
esac

# Start the ordered upgrade once PG is available. The fixture needs the APP
# and PIPE tags only at the final role probes, never for the SQL replay.
sync_dir=$(mktemp -d)
trap 'rm -f -- "$sync_dir/verified"; rmdir -- "$sync_dir"' EXIT
(
    timed postgres docker pull "$pg" || exit $?
    APP_CI_IMAGE_GATE="$sync_dir/verified" APP_REHEARSAL_V24_IMAGE=rag-api:ci \
        PIPE_REHEARSAL_V24_IMAGE=upmutok-pipe:db-ci \
        bash infra/database/tests/rehearse-versioned.sh --worker upgrade
) &
upgrade=$!
timed APP docker build --build-arg "DB_FEATURES=$app" -f infra/app/Dockerfile -t rag-api:ci . &
app_pid=$!
timed PIPE docker build --build-arg "DB_FEATURES=$pipe" -f infra/pipeline/Dockerfile -t upmutok-pipe:db-ci . &
pipe_pid=$!

# Never signal readiness on a failed build, disabled verification or test failure.
images=0
wait "$app_pid" || images=$?
wait "$pipe_pid" || images=$?
if (( images == 0 )); then
    bash infra/app/verify-image.sh rag-api:ci || images=$?
    python3 -m unittest discover -s infra/app/tests -v || images=$?
fi
printf '%d\n' "$images" > "$sync_dir/verified"

# The archived consumer must reject the very same current image.
legacy=0
if [[ $mode == with-legacy && $images == 0 ]]; then
    bash infra/app/tests/rehearse-deploy.sh v1.12 || legacy=$?
fi
db=0
wait "$upgrade" || db=$?
echo "images exit=$images; upgrade exit=$db; legacy mode=$mode exit=$legacy"
[[ $images == 0 && $legacy == 0 && $db == 0 ]]

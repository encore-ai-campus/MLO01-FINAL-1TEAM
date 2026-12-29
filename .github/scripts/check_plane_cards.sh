#!/usr/bin/env bash
# The dedicated workflow owns discovery and systemd. Do not run relay services here.
set -euo pipefail
root=infra/plane-notify
workflow=.github/workflows/plane-notify-ci.yml
if [[ ! -d $root && ! -e $workflow ]]; then
    echo "Plane Notify not present in this checkout"
    exit 0
fi
test -s "$workflow"
cd "$root"
for suite in test_card_policy test_shared test_manager test_notice_cutover regression14; do
    test -s "$suite.py"
done
log=$(mktemp)
trap 'rm -f "$log"' EXIT
docker run --rm --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
    --tmpfs /tmp:rw,exec,nosuid,nodev,size=64m,mode=1777 \
    --mount "type=bind,source=$PWD,target=/tests,readonly" --workdir /tests \
    python:3.14-slim python -B regression14.py | tee "$log"
test "$(grep -c ' PASS$' "$log")" -eq 14
test "$(grep ' PASS$' "$log" | sort -u | wc -l)" -eq 14

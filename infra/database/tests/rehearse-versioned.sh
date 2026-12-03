#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
shopt -s nullglob

# The v1.12 migration is already incorporated in the legacy fixture rehearsed
# by rehearse-v2.1.sh. Later versions apply to the disposable v2.1 database.
migration_dir=infra/database/migrations
legacy=20261126_01_review_reason.sql
if [[ "$(git hash-object "$migration_dir/$legacy")" != c9894f252c58ef3e64e21efc1367e5f9007d7c85 ]]; then
    echo "::error::The archived v1.12 migration is immutable; add a new migration."
    exit 1
fi
previous_version=20261126_01
for path in "$migration_dir/"*.sql; do
    file=${path##*/}
    [[ "$file" == "$legacy" ]] && continue
    if [[ ! "$file" =~ ^([0-9]{8}_[0-9]{2})_[a-z0-9_]+\.sql$ || ! -s "$path" ]]; then
        echo "::error::Invalid versioned migration filename or empty SQL."
        exit 1
    fi
    version=${BASH_REMATCH[1]}
    if [[ ! "$version" > "$previous_version" ]]; then
        echo "::error::Duplicate or out-of-order migration version."
        exit 1
    fi
    printf 'Rehearsing %s\n' "$file"
    docker exec -i --user postgres rag-postgres psql -X -U postgres -v ON_ERROR_STOP=1 -d rag_v21_ci <"$path"
    previous_version=$version
done

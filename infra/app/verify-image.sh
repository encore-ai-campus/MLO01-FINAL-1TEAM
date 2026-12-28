#!/usr/bin/env bash
set -euo pipefail
image=${1:?image reference required}
docker run --rm --network none "$image" python -m rag_shared.image_db APP --check
fixture=$(mktemp -d)
trap 'rm -f -- "$fixture/compose.yml" "$fixture/.env"; rmdir -- "$fixture"' EXIT
cp infra/app/compose.yml "$fixture/compose.yml"
cp infra/app/.env.example "$fixture/.env"
docker compose --project-directory "$fixture" -f "$fixture/compose.yml" config --quiet
docker run --rm --network none "$image" python -c 'from rag_api.main import app; print(app.title)'
if [[ -d apps/rag_shared ]]; then
  docker run --rm --network none "$image" python -c 'import rag_shared'
fi
docker run --rm --network none "$image" python -c '
from importlib.util import find_spec
from pathlib import Path
from rag_api.main import app

assert not Path("/app/apps/ui").exists()
assert find_spec("jinja2") is None
assert find_spec("rag_api.adapters.rest.ui") is None
assert all(not getattr(route, "path", "").startswith("/ui") for route in app.routes)
'

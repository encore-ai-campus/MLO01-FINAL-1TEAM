# Local v2.3 smoke

Run from this worktree with Python 3.11 or newer and the backend dependencies installed. Use a local Docker Unix socket, a preloaded `rustfs/rustfs:1.0.6` image, PostgreSQL 17.12 with `vector` and `pg_textsearch`, the received v2.3 SQL and the unmodified KURE-v3 tokenizer. The runner uses the local Git objects for app baseline `0d0b7b3` and transition fixture `c5dae11`. It reads the fixture from Git with replacement objects and lazy fetching disabled.

```bash
project=/Users/ahh/bootcamp/Final_Project
assets=/Users/ahh/bootcamp/Final_Project_local
pg="$assets/pgroot/Cellar/postgresql@17/17.12"
run=$(mktemp -d /private/tmp/rag-v23-smoke-evidence.XXXXXXXX)
/opt/homebrew/Caskroom/miniforge/base/envs/claude/bin/python -B infra/database/tests/smoke-rag-v23-local.py \
  --v23-sql "$project/docs/mailbox/2026-12-03/init_v2.3.sql" \
  --pg-bin "$pg/bin" --pg-library "$pg/lib/postgresql" \
  --tokenizer "$assets/models/KURE-v3/tokenizer.json" \
  --docker-socket /Users/ahh/.docker/run/docker.sock --artifacts "$run/results"
```

The default runs two independent cases. Use `--case success` or `--case startup-failure` to select one. On this Mac the Docker socket and PostgreSQL shared memory require running the command with local shell access. The runner records the artifact timestamps in KST.

- `success/http-db-s3.json` links multipart intake, GET and SSE, the exact RustFS object version and SHA-256, the published version, search, QA and original document responses. It records the two audit rows selected by the respective HTTP trace IDs. The model receiver answers only on loopback.
- Each case records received and supplemented DB privileges in `database.json`. The per-process connection logs identify the HTTP API pools, the worker pool and the worker's dedicated queue connections. The queue log records execution of the claim query.
- The failure case starts the API and rejects pipeline startup after the real RustFS versioning check. Both cases verify resource cleanup. Each owns a Docker bridge, volume, container and bucket and uses randomly allocated loopback ports. The Python child processes use a fresh environment and a port allowlist. The guard is also exercised with a separate rejected connection probe.

This smoke covers the local API, pipeline and worker entry points. Archive search and feedback endpoints rely on their existing v2.3 verification at the pinned app baseline. Team Compose, deployment preflight, CI integration, production identity and AWS policy verification remain deployment checks.

# Local v2.3 smoke

Run from this worktree with Python 3.11 or newer and the backend dependencies installed. Use a local Docker Unix socket, a preloaded `rustfs/rustfs:1.0.6` image, PostgreSQL 17.12 with `vector` and `pg_textsearch`, the received v2.3 SQL and the unmodified KURE-v3 tokenizer. The runner uses the local Git objects for app baseline `0d0b7b3` and transition fixture `c5dae11`. It reads the app, D1 SQL, OpenAPI checker and fixture as raw blobs from the pinned Git commits into a fresh temporary tree. Replacement objects and lazy fetching are disabled.

Replace the placeholders first: `<repo>` is this repository, `<assets>` holds `models/KURE-v3`, `<pg17-prefix>` is the PostgreSQL 17.12 install prefix, `<python>` is the Python interpreter and `<docker.sock>` is the local Docker socket.

```bash
project=<repo>
assets=<assets>
pg=<pg17-prefix>
run=$(mktemp -d)
<python> -B infra/database/tests/smoke-rag-v23-local.py \
  --v23-sql "$project/docs/mailbox/2026-12-03/init_v2.3.sql" \
  --pg-bin "$pg/bin" --pg-library "$pg/lib/postgresql" \
  --tokenizer "$assets/models/KURE-v3/tokenizer.json" \
  --docker-socket <docker.sock> --artifacts "$run/results"
```

The default runs two independent cases. Use `--case success` or `--case startup-failure` to select one. On this Mac the Docker socket and PostgreSQL shared memory require running the command with local shell access. The runner records the artifact timestamps in KST.

- `success/http-db-s3.json` links multipart intake, GET and SSE, the exact RustFS object version and SHA-256, the published version, search, QA and original document responses. It records the two audit rows selected by the respective HTTP trace IDs. The model receiver answers only on loopback.
- Each case records received and supplemented DB privileges in `database.json`. The per-process connection logs identify the HTTP API pools, the worker pool and the worker's dedicated queue connections. The queue log records execution of the claim query.
- The failure case starts the API and rejects pipeline startup after the real RustFS versioning check. Both cases verify resource cleanup. Each owns a Docker bridge, volume, container and bucket and uses randomly allocated loopback ports. The Python child processes use a fresh environment and a port allowlist. A separate probe checks rejection of an unlisted port, a Unix socket and an outside address. SIGTERM and SIGINT let in-flight resource acquisition register its cleanup, then close the owned resources and return exit codes 143 and 130 respectively.

The smoke shares its safer lifecycle and parameterized guard across its launchers. The earlier pinned verifier retains its original fixture and pytest timeout exception. The smoke gets the role roster and privilege checks from that verifier and supplies its narrower grants explicitly.

This smoke covers the local API, pipeline and worker entry points. Archive search and feedback endpoints rely on their existing v2.3 verification at the pinned app baseline. Team Compose, deployment preflight, CI integration, production identity and AWS policy verification remain deployment checks.

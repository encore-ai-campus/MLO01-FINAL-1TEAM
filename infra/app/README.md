# APP01 RAG API pull deployment

The RAG CI workflow keeps the PR checks and publishes only on a successful
`dev` push. It builds and checks the same image it pushes under
`ghcr.io/encore-ai-campus/mlo01-final-1team/rag-api:sha-<40-character-commit>`.
The workflow summary records the commit and the registry digest after the
provenance step. APP01 rechecks the CI run and publishing job, matches the SHA
tag to the approved digest, verifies provenance for the repository, workflow
and `refs/heads/dev`, and pulls by digest.

## Install and approve a release

Perform these steps in an approved APP01 maintenance window. Use a reviewed,
pinned checkout or transfer the reviewed files. The service never downloads
deployment scripts. Install Docker Compose and Buildx and a GitHub CLI that
supports the attestation flags. Confirm registry access and configure
attestation lookup as root if authentication is required. Keep registry and
GitHub credentials separate from the service environment, with read access only
and root-only storage. Package visibility is set separately from repository
visibility and must go through its own approval.

The existing Compose project must be `app` with service and container
`rag-api`. Keep `/opt/app/compose.yml`, its root-only `.env`, and
`127.0.0.1:8000` in place. From the reviewed checkout:

```sh
sudo install -d -m 0700 /opt/app/cd /opt/app/cd-state
sudo install -m 0644 infra/app/compose.yml /opt/app/compose.yml
sudo install -m 0600 infra/app/pull-deploy.py infra/app/smoke_test.py infra/app/verify_database.py /opt/app/cd/
sudo install -m 0644 infra/app/systemd/app01-rag-deploy.service infra/app/systemd/app01-rag-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

Confirm that the publishing run succeeded, review the full source commit and
copy its registry digest from the workflow summary. As an administrator, create a
root-owned `/opt/app/cd/approved.json` with mode `0600`, using an atomic rename
from a file in the same directory. Do not derive its values automatically from
the latest dev commit. Its contents are only:

```json
{"sha":"<40 lowercase hex characters>","digest":"sha256:<64 lowercase hex characters>"}
```

For an upgrade, keep the timer stopped and verify there is no pending switch.
Back up Compose, the runner, state, active image and protected service files
together. Check that the deployment token and registry file are root-owned,
single-link regular files (0600 or stricter). Install Compose and the runner
together. Before enabling paired profiles, run the reviewed runner with
`--check` while still using the old configuration, obtain the local image
IDs with `docker image inspect --format '{{.Id}}' REF`, then prepare all
profiles offline. If the target cannot pass with the old DB, stop at the DB
check and review the verified local image ID before proceeding. An existing
profile directory requires the candidate file even for a successful check.
Use an atomic directory rename and repeat `--check` with the new profiles.
Do not resume the timer until an independent release decision. A missing
profile during automatic deployment can put the digest on the failure list.
An already active or failed digest is skipped even in check mode.

Require Compose supporting `config --no-env-resolution --format json`.
The service must use the selected profile as its only required env_file
without environment overrides. Do not edit a profile during deployment.
An unpinned historical previous image cannot be restored while profiles
are enabled. Restore the reviewed pre-upgrade set together if necessary.
An APP02 current image tagged cd-rollback- after older automatic recovery
is not an initial deployment and cannot be removed by manual rollback.

The timer may run without an approval file. In that case it leaves the app alone.
It also skips an already active digest or a digest recorded as failed. Replace
the approval file when approving a different release. A tag that moves to a
different digest requires a new review and approval.

## Check, deploy, and enable automation

```sh
sudo /usr/bin/python3 /opt/app/cd/pull-deploy.py --check
sudo systemctl start app01-rag-deploy.service
sudo journalctl -u app01-rag-deploy.service -n 40 --no-pager
# Enable only after the first reviewed deployment succeeds.
sudo systemctl enable --now app01-rag-deploy.timer
```

The check pulls the approved image and uses a temporary unpublished Compose
container to check the DB contract in a read-only transaction with the current
`.env`. For v2.2, it also verifies the tokenizer. The image contains a checksum-pinned
KURE-v3 tokenizer at `/app/model/tokenizer.json`. Remove any empty or host-only
`EMBED_TOKENIZER_PATH` from the APP `.env` to use the image default. The check
does not switch the live service. A deploy records the current
working image locally before replacing the one service and verifies the
loopback OpenAPI and anonymous QA response twice. With login disabled it checks
that document search succeeds. Search may return zero documents, and keyword-only
mode with `EMBEDDING_UNAVAILABLE` is valid. With login enabled it checks that
anonymous search and session requests return 401 with a Bearer challenge. The
disposable v2.2 CI rehearsal also exercises login, authenticated search,
session lookup and logout using a fixture account.
A replacement uses the existing port, so allow a short interruption.

For local troubleshooting, `curl -fsS http://127.0.0.1:8000/health` checks
whether the candidate app can handle HTTP requests. The endpoint reports
process liveness only. The deployment smoke checks above still verify API and
database readiness and support rolling back to images without `/health`.

MON01's existing `web-https-policy` Blackbox probe checks the public gateway's
`/openapi.json`. The monitoring inventory also defines an optional
`app-health` target, left unset in the example site configuration. APP01's
local listener is loopback-only and WEB01 selectively publishes routes. A
future APP liveness probe needs an approved route and certificate. The
existing gateway probe, DB exporter and deployment smoke checks keep their own
coverage. In Prometheus, check both `probe_success` and scrape `up`.

The default DB contract is v1.12 on `rag_dev`. In a separate, approved v2.1
rehearsal, set `RAG_DB_CONTRACT=v2.1` and `RAG_DB_NAME=rag_v21_<identifier>`
alongside the candidate `DATABASE_URL`. For v2.2, set
`RAG_DB_CONTRACT=v2.2` and `RAG_DB_NAME=rag_v22_<identifier>` and configure
`AUTH_PUBLIC_ORIGIN`, `AUTH_HMAC_KEY`, and `AUTH_DATABASE_URL`. Both database
connections must target the named database, using `rag_app` and `rag_auth`,
respectively. The probe verifies the logins, table layout, indexes and
authentication permissions in read-only transactions. Follow the
[DB and APP01 cutover runbook](../database/README.md#전환과-복구)
when switching the database together with the image.

## Rollback and history

On a failed switch, the helper checks the previous image against the current
database before restoring it. It verifies the running image and API after the
restore. An interrupted switch is recovered before any new deployment. An
incompatible image or failed restore leaves the pending state and the
`recovery_required` marker in place. After an operator verifies the database
and fallback image, `--rollback` rechecks compatibility and resumes recovery.
Keep the local `rag-api:cd-rollback-*` images available for this check. A
rollback candidate uses the DB contract declared in its image. For a legacy
image without that declaration, record the exact local image ID and its
verified contract in the root-owned `/opt/app/cd/rollback-contracts.json`
file. Use mode 0600 and exact image IDs, for example
`{"sha256:<64 hex digits>": "v2.1"}`. Enroll the contract only after checking
the same image against its DB in an approved rehearsal. An unknown image
contract leaves recovery held before Compose changes any container.

Keep the GitHub read credential in `/opt/app/cd/gh-token` (root, 0600).
The runner uses it for the Actions run and job lookups and the attestation
CLI. Grant only metadata, Actions and attestations read on this repository.
An absent file allows public CI lookup only. A rejected credential fails
closed. For a dedicated GHCR store, install `/opt/app/cd/ghcr/config.json`
(root 0600 in a root 0700 directory). Buildx, pull and OCI verification use
that directory. Only hosts without the directory retain the default Docker
store. A registry denial is never retried with other credentials. Neither
credential belongs in a service environment or database profile.

For an approved database transition, install the matching Compose file with
the runner and prepare a private root-owned directory at
`/opt/app/db-profiles` (0700). Each local image ID needs a complete service
environment in `<64 lowercase hex digits>.env` (0600, regular file, no links).
Use literal values and include `DATABASE_URL`, `RAG_DB_NAME` and
`RAG_DB_CONTRACT`. Keep deployment credentials and image selectors out of these
files. Keep both profiles immutable while referenced by current, previous or
pending state. The runner pins the file hash, preflights the live fallback
before switching, and selects the same profile for Compose run and up.
The live binding check also compares the authentication mode, required flag,
database bindings, account write flag, public origin, HMAC key and trusted
proxy list without logging their values. If the image supplies one of these
defaults explicitly, specify the same setting in the protected profile.
An already deployed digest is a no-op. Do not edit a pinned profile in place
to activate login. Use a distinct approved image ID for the LOCAL step and
keep the previous profile available for rollback.
An absent directory retains legacy `.env` behavior only for unpinned targets.
Do not use a manual Compose up to recover a paired deployment. If a profile
is lost, restore the verified exact file from the restricted backup first.
This restores application bindings only. Reconcile any writes to the other
database separately before reopening traffic.

To roll back by hand, stop the timer to pause new updates and run:

```sh
sudo systemctl disable --now app01-rag-deploy.timer
sudo /usr/bin/python3 /opt/app/cd/pull-deploy.py --rollback
```

If a pending switch exists, this command prioritizes recovery. State and history
are in `/opt/app/cd-state/state.json` and `history.jsonl`. The history identifies
the candidate CI run, SHA and digest when available. Keep the failure list to
prevent repeat rollbacks. To retry a recorded digest after investigation,
disable the timer, wait for the service to finish, and remove only that digest's
`failed` entry from `state.json` using an atomic root-owned replacement. Then run
a manual check and deployment. A separate migration is required when the
database contract changes. The helper performs no migrations.
# LOCAL 프록시 IP 검증

LOCAL 전환 전에 APP01의 승인된 사용자로 `docker inspect rag-api --format '{{range .NetworkSettings.Networks}}{{println .Gateway}}{{end}}'`를 실행하고 Nginx에서 루프백으로 연결했을 때 APP이 보는 소켓 피어와 대조합니다. 릴리스 환경의 `FORWARDED_ALLOW_IPS`에는 확인된 단일 Docker 게이트웨이 IP를 지정합니다. 루프백 리허설에서는 `127.0.0.1`을 사용합니다. 컨테이너 네트워크를 다시 만들면 값을 다시 확인합니다.

WEB01 인증 프록시는 수신한 전달 헤더를 버리고 접속자의 소켓 주소를 보냅니다. APP01 내부 TLS는 WEB01의 소켓 주소에서 온 전달 값만 사용합니다. PIPE01에서 들어오는 세션 조회와 기존 8001 경로는 직접 연결 주소를 사용합니다. 별도 전면 프록시를 추가하려면 신뢰 경계를 먼저 재검토합니다.

## APP02 first installation

APP01 retains project `app`, its approval, state and existing-container requirement.
APP02 uses project `app02`, `/opt/app/cd/approved-app02.json` (same reviewed SHA/digest
format and ownership checks), and `/opt/app/cd-state-app02`. If a previous test installation has a nested APP02 state directory, stop and reconcile that state before upgrading. Install the same reviewed
Compose, smoke and DB files on the separate host. Provide its own root-only environment,
Buildx, GitHub CLI and read-only registry permissions. Never copy host credentials, timers
or rollback state. Confirm the network, DB contract, LOCAL grants and TLS before routing.

Run as root on APP02 only with independent deployment approval:

```sh
/usr/bin/python3 /opt/app/cd/pull-deploy.py --check
/usr/bin/python3 /opt/app/cd/pull-deploy.py --bootstrap
```

Bootstrap requires an empty project including stopped containers. It runs the regular
provenance, DB and two-pass smoke checks. Wait for the deployed audit entry and check
HTTPS separately. Future approved upgrades are manual and use the ordinary invocation without flags.
Interrupted transactions take priority over new approvals.

Drain the node before running `/usr/bin/python3 /opt/app/cd/pull-deploy.py --rollback`.
First-release rollback on APP02 stops and removes only the verified service container.
Unexpected ownership or cleanup failure holds recovery for operator review. Later
upgrades restore the previous image after DB preflight. If the first upgrade fails and
the bootstrap image is restored, a further manual rollback reports `No recorded previous
deployment` and leaves the recovered service running. For recovery performed by an older
runner, check the audit history before any rollback. A legacy `previous: null` can also
mean a recovered deployment and must not be used to infer a safe first-release undo.
No rollback changes the database,
other hosts or volumes. Never enable the APP01 timer on APP02.

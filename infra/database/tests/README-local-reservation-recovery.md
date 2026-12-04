# Local v2.3 ingest reservation recovery

Apply `../migrations/20261205_01_ingest_reservation_recovery.sql` as the owner of a **disposable** database initialized from the received v2.3 SQL. The migration expects the `rag_pipeline` role and adds six nullable reservation columns, a consistency check and column grants. It reports the number of ingest reservations without recovery identity and preserves those rows. The normal pipeline application starts the reservation reconciliation loop every five minutes. Direct object reconciliation and delete-marker handling are separate work.

The upload process owns the existing job session lock from reservation through finalization. It commits the checksum of the actual outbound bytes and the start timestamp before calling S3. The recovery loop skips live job locks and requires ten minutes to elapse. A complete listing of the exact key and verified bytes are required to finalize a reservation. If a started PUT has no matching object, the reservation stays available to a later cycle. An unstarted reservation with no matching object can be abandoned. Old reservations without recovery identity require operator review.

## Verification

Use the [local v2.3 smoke setup](README-local-v23-smoke.md), with the same PostgreSQL 17.12, pinned tokenizer and disposable RustFS image. The focused suite needs the normal integration environment variables and the following fixture inputs.

- `RAG_INIT_SQL` points to a local copy of the received DDL followed by the increment. Create the `rag_app` and `rag_pipeline` test login roles in the disposable cluster before running the tests.
- `RAG_RECOVERY_RECEIVED_SQL` points to the received v2.3 copy before the increment, for the legacy reservation cutover test.
- `RAG_RECOVERY_S3` and `V23_HTTP_PORT` name the isolated RustFS loopback endpoint and port. Use credentials confined to that test instance.

```bash
python -m pytest -q tests/integration/test_ingest_reservation_recovery.py \
  tests/integration/test_pipeline_intake.py tests/unit/test_reconcile.py tests/unit/test_ingestion.py
```

The local runtime replay also verifies the actual HTTP process dying after a successful RustFS PUT, followed by application restart, recovery and publication by a separate worker. It accelerates the reconciliation clock and ages the fixture row so the run does not wait for the production interval.

Before an approved team rollout, stop uploads and resolve existing reservations using the object version and ledger evidence. The v2.3 increment and service access to the new columns, S3 version listing and version-specific reads require review in the target environment. Unresolved legacy reservations continue to prevent duplicate new-document intake for the same document.

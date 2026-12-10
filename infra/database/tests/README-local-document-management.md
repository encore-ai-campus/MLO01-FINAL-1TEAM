# Local v2.3 document management worker

Use the [disposable PostgreSQL and RustFS setup](README-local-v23-smoke.md) and the [reservation increment](README-local-reservation-recovery.md). Start the ordinary worker with `python -m rag_pipeline.worker` and `CHUNK_ARCHIVE_BUCKET` set to a bucket distinct from `RAW_BUCKET`. With the setting omitted, the worker starts with its existing ingest behavior. The local verification uses actual `rag_app` restore inserts and a separate `rag_pipeline` worker process.

Apply [the archive pin increment](../migrations/20261205_02_document_archive_pin.sql) in the disposable fixture before running the archive worker. The local cleanup test then installs [the wrapper SQL](v23-local-archive-purge.sql) as the disposable DB owner. Only the `rag_batch` test role can call the wrapper. It locks the document and the candidate versions before delegating to the received purge function. It holds when the pointer is NULL because the contract keeps two archived versions and the received function keeps one. The team retention decision and scheduling remain open.

The archive bucket must have versioning enabled. The worker stores immutable `content/<version_id>.json` objects with SHA-256 and original chunk IDs, ordinal positions, paths and contents. After validating the object and rechecking PostgreSQL under lock, it commits the URI, exact S3 VersionId and SHA-256 together. Restore reads that pinned version. Legacy URIs with no pin hold both restore and local cleanup pending verification. The worker logs an uncertain conditional PUT with its version and key. The team owner must account for that object when completing offboarding deletion.

A restore queue payload uses `kind` (`rollback` or `reactivate`), `doc_id`, `version_id`, `current_version_id`, `security_level`, `allowed_depts`, `is_discoverable`, and `current_effective_to`. A reactivate payload also carries its requested `effective_to`. Dates use ISO calendar-day strings or JSON null. The worker validates this snapshot before reading the archive and again under database locks. A reactivate date before the current KST day skips the job. Restore results belong to the document-management queue. The existing upload GET and SSE return `404` for those job IDs.

The pending-stage regression supplies synthetic classification through the worker's internal test hook. The workflow uses existing validation, masking and embedding, saves the proposal in the pending version header, and preserves the published document and graph. The pending write or replacement updates the document's classification review flag; normal publication clears that flag. For concurrent quarterly review, the classification reason takes display precedence. The worker preserves a legacy quarterly-only flag as a pending document `review_task` when the flag is the only record of that review. Existing task records retain their state. When a manual publication closes classification, the worker restores the quarterly reason if that task is still pending. The [local review flag grants](../migrations/20261205_03_local_review_flag_grants.sql) permit just the task fields used for this operation. The local proof does not install an automatic classification supplier or a management API.

With the same local fixture inputs as the reservation tests, run:

```bash
python -m pytest -q tests/integration/test_pipeline_management.py \
  tests/integration/test_pipeline_worker.py tests/integration/test_pipeline_intake.py
```

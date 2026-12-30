# APP and RAG regression performance (MLO01FINAL-206)

## Measurement boundary

On PR #235 at 822d4325 the [APP job](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52675523087) took 755 seconds. The three legacy consumers took 126, 121 and 179 seconds in sequence. The current PIPE build and upgrade took another 259 seconds. The [RAG job](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52675522975) took 568 seconds, including 506 seconds for the main pytest step.

The serial control on PR #238 at b61fe1b2 used [APP CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239947) and [RAG CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239932). Compare equivalent service trees, completion counts, skip groups and the sorted node/outcome digest. The base later acquired #233, changing the WEB Compose input and its own tests. Report WEB separately. Job creation to start includes runner scheduling. Sum actual job intervals for runner use, and measure wall time separately. The digest is diagnostic and never grants a pass or replaces an execution.

## Isolation and rollback

* The legacy consumers use fixed names and ports, so v2.1 and v2.2 each get a disposable hosted runner. The v1.12 negative control needs the exact current APP tag. It runs on the upgrade host, with a separate database and Compose network. The upgrade DB uses no published ports and no external network. Both processes must succeed. Keep pinned historical sources and the narrow opt-out. The current APP and PIPE builds use separate tags. Join all three image preparation processes before running the upgrade.
* The upgrade keeps its ordered SQL, restore, role, history and rollback assertions. Database CI runs separate rejection, migration, snapshot and shadow checks with its existing mandatory report. An APP-only change can still require image checks with no Database CI rehearsal. Do not infer image compatibility from the database status.
* RAG uses two pytest workers, one owner per file, no automatic replacement on crashes. Collect the full suite on each worker. Keep the original separate settings fixture and MCP contract. Preserve the signed image publication dependency on the RAG job. The worker packages are CI-only and installed from pinned wheel hashes.
* Revert the parallelization commit through review to restore the serial control. Revert the instrumentation commit separately to remove profiling. No release policy, environment, production DB or image change is required.

# APP and RAG regression performance (MLO01FINAL-206)

## Measurement boundary

On PR #235 at 822d4325 the [APP job](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52675523087) took 755 seconds. The three legacy consumers took 126, 121 and 179 seconds in sequence. The current PIPE build and upgrade took another 259 seconds. The [RAG job](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52675522975) took 568 seconds, including 506 seconds for the main pytest step.

The serial control on PR #238 at b61fe1b2 used [APP CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239947) and [RAG CI](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239932). Compare equivalent service trees, completion counts, skip groups and the sorted node/outcome digest. The base later acquired #233, changing the WEB Compose input and its own tests. Report WEB separately. Job creation to start includes runner scheduling. Sum actual job intervals for runner use, and measure wall time separately. The digest is diagnostic and never grants a pass or replaces an execution.

## Isolation and rollback

* The legacy consumers use fixed names and ports, so v2.1 and v2.2 each get a disposable hosted runner. The v1.12 negative control needs the exact current APP tag. It runs on the upgrade host, with a separate database and Compose network. The upgrade DB uses no published ports and no external network. Both processes must succeed. Keep pinned historical sources and the narrow opt-out. The current APP and PIPE builds use separate tags. Join all three image preparation processes before running the upgrade.
* The upgrade keeps its ordered SQL, restore, role, history and rollback assertions. Database CI runs separate rejection, migration, snapshot and shadow checks with its existing mandatory report. An APP-only change can still require image checks with no Database CI rehearsal. Do not infer image compatibility from the database status.
* The #238 baseline uses two pytest workers, one owner per file, no automatic replacement on crashes. Collect the full suite on each worker. Keep the original separate settings fixture and MCP contract. Preserve the signed image publication dependency on the RAG job. The worker packages are CI-only and installed from pinned wheel hashes.
* Revert the parallelization commit through review to restore the serial control. Revert the instrumentation commit separately to remove profiling. No release policy, environment, production DB or image change is required.


## Reviewed #238 results

[Review 6555747839](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/pull/238#pullrequestreview-6555747839) measured first job to last completion. Workflow creation to final update can include an extra 1–2 seconds.

| Workload | Serial b61fe1b2 | Parallel d7da877d | Runner seconds |
|---|---:|---:|---:|
| APP | [742 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239947) | [328 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52682752514) | 765 → 727 |
| RAG | [625 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52680239932) | [308 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52682752462) | 596 → 294 |

Both revisions passed 5,238 tests and 18 subtests with 821 skips (669 DB, 144 storage, 4 MCP, 4 other). The sorted outcome hash was `29ae36c0c9ca434855b8caa0663a384a789bd03c0f0e1bee30f8d3e3de0ce4ac`. The [failed v1.12 experiment](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52681911453) also failed validate.

The [merged dev run](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52686398421) took 366 seconds from creation to update. The 337-second upgrade job spent 73 seconds preparing images, 11 checking the current APP and 248 in the combined rehearsal. The 230- and 145-second legacy jobs ran concurrently.

## Second pass (#240)

[APP control](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544852) · [RAG control](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544704) · [database control](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544813). Use the PR checks on the reviewed head for the candidate. Compare identical test and service trees and separate WEB builds if helper changes select WEB.

Start the ordered upgrade immediately after the pinned PostgreSQL pull. The APP and PIPE builds overlap it. The upgrade may use the images only after both builds, Compose/image validation and APP tests succeed. The private status file gates the probe even on slow builds. v1.12 still uses the same current APP as a negative control. All child statuses must pass. The fixture reports only aggregate times for backup, restore, SQL and post-commit work, including expected negative probes. Never reuse a restored database or skip checksum, rollback or privilege assertions.

The RAG classifier hands one set of decisions to both MCP and the required test job. Missing or invalid outputs fail the required job. Use four pytest workers on hosts with four or more available CPUs, otherwise two. Keep module ownership, the original settings fixture, no worker replacement and the guarded protected-dev cache writer. Compare outcome digests, skips and service checks before accepting. Revert the scheduling commit through review to restore the measured control.

### Cache and publication boundary

APP and PIPE use the same requirements but their Dockerfile environment and copied code differ. Keep separate images, the same local BuildKit daemon and the exact production recipes. Do not import PR-written cache layers into protected publication or share unverified Python environments. A future dependency-only layer would require matching Python ABI, platform, base image digest, build flags and dependency inputs plus a protected writer. Do not reuse test results across different PR merge parents.

Before #241 the publish-app job depended on RAG alone. The #241 publication guard checks APP success for the same protected dev SHA before registry login. Requiring APP for merge remains a separate policy decision. Requiring a PR status alone cannot guard a later push. The guard checks the trusted workflow identity, repository, push event, protected ref, SHA, latest attempt and selected upgrade/legacy results, and fails closed on cancellation, missing or ambiguous evidence. Preserve signing and independent deployment approvals.

### Second-pass remote sample

| Workload | Control 7b4df060 | First candidate 84814ce1 | Final 7c0395cc | Runner seconds |
|---|---:|---:|---:|---:|
| APP | [367 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544852) | [253 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52698612759) | [305 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52699556228) | 715 → 598 → 685 |
| RAG | [356 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544704) | [278 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52698612755) | [246 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52699556132) | 341 → 287 → 257 |
| Database | [387 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52697544813) | [294 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52698612774) | [267 s](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52699556161) | 375 → 265 → 258 |

Each revision was measured once on cab65eb2 from workflow creation to final update. The final APP run saved 62 seconds versus the control. The required checks finished in 267 seconds. All five workflows finished in 305 seconds using 1,333 runner seconds. The first candidate used three pytest workers. Both profiles retained the #238 outcome hash and 34 backup and restore checks per upgrade. The independent DB rehearsal includes variable startup time, so the observed difference is not attributable solely to scheduling. WEB was scope-only in the control and took [56 seconds including a real build](https://github.com/encore-ai-campus/MLO01-FINAL-1TEAM/actions/runs/52698612754) in the candidate. The final trial used four workers on a four-core runner. It matched the first candidate’s WEB and DB selection. The RAG result fingerprint and the backup and restore counts stayed unchanged.

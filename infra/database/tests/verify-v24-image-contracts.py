"""Run read-only image capability SQL under the fixture service roles."""

import asyncio
from subprocess import CalledProcessError
import sys

from migrate_v21 import psql
from rag_shared.db_contract_v24 import verify_v24


class FixtureConnection:
    def __init__(self, container, database, role, acl_change=""):
        self.target = container, database
        self.role = role
        self.acl_change = acl_change

    async def fetch(self, query):
        # Each privilege mutation and its probe share a transaction in the
        # disposable fixture, while the probe itself runs as the service role.
        begin = f"BEGIN; {self.acl_change};" if self.acl_change else "BEGIN READ ONLY;"
        return psql(*self.target, f"{begin} SET LOCAL ROLE {self.role}; {query}; ROLLBACK;")

    async def fetchval(self, query):
        return (await self.fetch(query)) == "t"


async def verify_pipeline_acl_regressions(container, database):
    cases = (
        ("missing pipeline_job.reservation_sha256 UPDATE",
         "REVOKE UPDATE (reservation_sha256) ON public.pipeline_job FROM rag_pipeline"),
        ("missing chunk_history INSERT",
         "REVOKE INSERT ON public.chunk_history FROM rag_pipeline"),
        ("table-wide pipeline_job UPDATE",
         "GRANT UPDATE ON public.pipeline_job TO rag_pipeline"),
        ("chunk.content UPDATE",
         "GRANT UPDATE (content) ON public.chunk TO rag_pipeline"),
        ("chunk.tsv UPDATE WITH GRANT OPTION",
         "GRANT UPDATE (tsv) ON public.chunk TO rag_pipeline WITH GRANT OPTION"),
        ("pipeline_job.reservation_sha256 UPDATE WITH GRANT OPTION",
         "GRANT UPDATE (reservation_sha256) ON public.pipeline_job TO rag_pipeline WITH GRANT OPTION"),
        ("chunk_history INSERT WITH GRANT OPTION",
         "GRANT INSERT ON public.chunk_history TO rag_pipeline WITH GRANT OPTION"),
        ("chunk_history.doc_id INSERT WITH GRANT OPTION",
         "GRANT INSERT (doc_id) ON public.chunk_history TO rag_pipeline WITH GRANT OPTION"),
    )
    accepted = []
    for description, sql in cases:
        conn = FixtureConnection(container, database, "rag_pipeline", acl_change=sql)
        try:
            await verify_v24(conn, "rag_pipeline")
        except RuntimeError as error:
            if "service privileges" not in str(error):
                raise
        else:
            accepted.append(description)
    if accepted:
        raise AssertionError(f"PIPE deployment check accepted: {', '.join(accepted)}")
    await verify_v24(FixtureConnection(container, database, "rag_pipeline"), "rag_pipeline")
    print("PASS: PIPE rejects missing and excessive grants while preserving the minimum ACL")


async def main():
    container, database = sys.argv[1:3]
    stage = sys.argv[3] if len(sys.argv) == 4 else None
    stages = (None, "settings", "document-review", "ingest_accepted_scope", "upload-formats", "ingest_accepted_basis")
    if stage not in stages:
        raise ValueError(f"Unknown v2.4 rehearsal stage: {stage}")
    for role, followups in (
        ("rag_app", ("review-tasks", "restore-results", "settings", "document-review", "upload-formats")),
        ("rag_pipeline", ("settings", "document-review", "ingest_accepted_scope", "upload-formats", "ingest_accepted_basis")),
    ):
        conn = FixtureConnection(container, database, role)
        await verify_v24(conn, role)
        for feature in followups:
            # review-tasks and restore-results (20261209_01/02) are present from the settings stage on.
            if stages.index(stage) >= stages.index(feature if feature in stages else "settings"):
                await verify_v24(conn, role, feature)
                continue
            try:
                await verify_v24(conn, role, feature)
            except (RuntimeError, CalledProcessError):
                pass
            else:
                raise AssertionError(f"{role}: {stage or 'base v2.4'} was accepted for {feature}")
        try:
            await verify_v24(conn, role, "unrecognized")
        except RuntimeError as exc:
            assert "capabilities" in str(exc)
        else:
            raise AssertionError("Unrecognized image capability was accepted")
    if stage is None:
        print("PASS: APP and PIPE base v2.4 access; absent follow-up capabilities are rejected")
        await verify_pipeline_acl_regressions(container, database)
    else:
        print(f"PASS: APP and PIPE v2.4 {stage} capabilities under their service roles")


if __name__ == "__main__":
    asyncio.run(main())

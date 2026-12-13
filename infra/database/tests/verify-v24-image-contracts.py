"""Run read-only image capability SQL under the fixture service roles."""

import asyncio
from subprocess import CalledProcessError
import sys

from migrate_v21 import psql
from rag_shared.db_contract_v24 import verify_v24


class FixtureConnection:
    def __init__(self, container, database, role):
        self.target = container, database
        self.role = role

    async def fetch(self, query):
        return psql(*self.target, f"BEGIN READ ONLY; SET LOCAL ROLE {self.role}; {query}; ROLLBACK;")

    async def fetchval(self, query):
        return (await self.fetch(query)) == "t"


async def main():
    container, database = sys.argv[1:3]
    require_followups = sys.argv[3:] == ["followups"]
    for role, followups in (
        ("rag_app", ("review-tasks", "restore-results", "settings", "document-review")),
        ("rag_pipeline", ("settings", "document-review")),
    ):
        conn = FixtureConnection(container, database, role)
        await verify_v24(conn, role)
        if require_followups:
            await verify_v24(conn, role, ",".join(followups))
            continue
        for feature in followups:
            try:
                await verify_v24(conn, role, feature)
            except (RuntimeError, CalledProcessError):
                pass
            else:
                raise AssertionError(f"{role}: base v2.4 was accepted for {feature}")
        try:
            await verify_v24(conn, role, "unrecognized")
        except RuntimeError as exc:
            assert "capabilities" in str(exc)
        else:
            raise AssertionError("Unrecognized image capability was accepted")
    if require_followups:
        print("PASS: APP and PIPE v2.4 follow-up capabilities under their service roles")
    else:
        print("PASS: APP and PIPE base v2.4 access; absent follow-up capabilities are rejected")


if __name__ == "__main__":
    asyncio.run(main())

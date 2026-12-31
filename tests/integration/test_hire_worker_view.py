"""Real intake, queue and publish transaction. Only storage, identities and embeddings are synthetic."""
import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from company_rules import ADMIN_PUBLISHES
from fakes import real_tokenizer_path
from formats_common import site
from storage_fakes import MemoryOriginalStore
from test_upload_convert import MD, basis, company, store

from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS


@pytest.mark.parametrize("direct,keep,worker_mode,review", [
    (True, False, "direct_hire", True),
    (True, True, "direct_hire", False),
    (True, True, None, True),
    (True, False, "standard", True),
    (False, False, "standard", False),
])
def test_hire_worker_view_recheck(monkeypatch, direct, keep, worker_mode, review):
    async def run():
        async with site(None, "raw", load_tokenizer(real_tokenizer_path())) as s:
            if direct:
                root = Path(__file__).resolve().parents[2] / "infra/database/proposals/local-auth"
                for filename in ("reviewed-enrollment.sql", "direct-hire.sql", "direct-hire-inbox.sql"):
                    await s.owner.execute((root / filename).read_text(encoding="utf-8"))
            app = s.apps[0]
            storage = app.state.original_store = MemoryOriginalStore()

            async def process():
                worker = s.worker()
                worker.original_store = storage
                await s.run(w=worker)

            seed = await s.accepted("seed.md", MD.format("첫").encode(), "company_admin")
            await process()
            doc = seed["doc_id"]
            old = (await s.version(doc))["version_id"]
            assert await s.owner.fetchval("SELECT security_level FROM document WHERE doc_id=$1", doc) == "B"
            s.contexts["admin"] = s.contexts["admin"].model_copy(update={"system_admin": direct})
            await company(s, ADMIN_PUBLISHES.model_dump(mode="json"))
            default = DEFAULT_DOCUMENT_VIEW_PERMISSIONS.model_dump(mode="json")
            explicit = {"who": {"roles": ["ADMIN"]}, "allowed_depts": ["FIN"]}
            await store(s, "document_view_permissions", {**default, "rules": [*default["rules"], explicit]})
            async with s.pipe_pool.acquire() as conn:
                app.state.settings_snapshot.document_view_permissions = await read_policy(conn, "document_view_permissions")
            job = await s.accepted("next.md", MD.format("두").encode(), "admin", mode="new_version", doc_id=doc)
            assert await basis(s, job) == ("admin", "official_policy", "B")
            assert await s.owner.fetchval(
                "SELECT i.requires_review FROM pipeline_job j JOIN document_intake i USING(intake_id) WHERE j.job_id=$1",
                UUID(job["job_id"])) is False
            if not keep:
                await store(s, "document_view_permissions", default)
            if worker_mode is None:
                monkeypatch.delenv("PIPE_WORKER_ACCOUNT_MODE", raising=False)
            else:
                monkeypatch.setenv("PIPE_WORKER_ACCOUNT_MODE", worker_mode)
            await process()
            latest = await s.version(doc)
            current = await s.owner.fetchval("SELECT current_version_id FROM document WHERE doc_id=$1", doc)
            assert latest["version_id"] != old
            assert latest["version_status"] == ("pending_review" if review else "active")
            assert current == (old if review else latest["version_id"])
            assert {r["version_id"] for r in await s.owner.fetch(
                "SELECT version_id FROM chunk WHERE doc_id=$1", doc)} == {current}

    asyncio.run(run())

"""퇴사자 폐기 시험의 자리: 실제 `rag_pipeline` 계정으로 부르는 작업, 업로드 화면으로 올린 문서, 저장소(S3 · 폴더). 사람과 값은 모두 지어낸 것."""
import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from formats_common import Site
from integration_common import fake_vec
from test_api_rate_limits import FIN
from test_document_workflow_e2e import _md
from test_pipeline_worker import CountingEmbedder

from rag_pipeline.jobs import offboarding
from rag_pipeline.offboarding import embedding
from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage, StorageNotFoundError
from rag_pipeline.storage.folder import FolderStorage
from rag_pipeline.store_gone import Mark, mark_gone
from rag_pipeline.store_places import PLACES
from rag_shared.chunking import archive_json

LEFT = "access_end_date_expired"
EMAIL, NUMBER = "kim@example.com", "E01234"
LEAVER = UUID(int=9001)
BY = FIN  # 계정을 짚는 사람
GUIDE = Path(offboarding.__file__).parents[1] / "offboarding" / "README.md"
WORDS = ("kim", "e01234")  # 색인 낱말에 남으면 안 되는 것


@dataclass
class Scene:
    s: Site
    call: Callable
    bucket: str  # 보관본
    originals: Any
    archives: Any
    embedder: CountingEmbedder = field(default_factory=CountingEmbedder)
    remover: Any = None

    @property
    def owner(self):
        return self.s.owner

    async def purge(self, *args):
        """(종료 코드, done, failed)."""
        return await self.call("purge_offboarded", *args)

    async def pick(self, user: UUID, *args):
        return await self.purge("--account", str(user), "--by", str(BY), *args)

    @staticmethod
    def guide(title: str, **values) -> str:
        """운영 글에서 제목에 `title` 이 든 절의 SQL."""
        [part] = [part for part in GUIDE.read_text(encoding="utf-8").split("\n### ") if title in part.splitlines()[0]]
        sql = part.split("```sql\n")[1].split("```")[0]
        for name, value in values.items():
            assert f"<{name}>" in sql
            sql = sql.replace(f"<{name}>", str(value))
        return sql

    async def gone(self, *documents: str, found=False) -> None:
        """`python -m rag_pipeline.store_move gone`."""
        async with self.s.pipe_pool.acquire() as conn:
            await mark_gone(conn, OriginalStore(self.originals), documents, Mark(BY, found, self.originals.url))

    # --- 사람 ----------------------------------------------------------------------------------------------
    async def person(self, user: UUID = LEAVER, *, email=EMAIL, number=NUMBER, login="leaver01", status="inactive"):
        await self.owner.execute("ALTER TABLE user_account DROP CONSTRAINT IF EXISTS user_account_email_key")  # v2.5: 퇴사한 사람의 이메일을 다시 씀(25차 54줄)
        await self.owner.execute("INSERT INTO user_account (user_id, login_id, email, employee_no, name, dept_code, role, status)"
                                 " VALUES ($1, $2, $3, $4, '가상', 'FIN', 'employee', $5)", user, login, email, number, status)

    async def account_event(self, days_ago: float, *, user: UUID = LEAVER, action="deactivate", reason=LEFT):
        await self.owner.execute("INSERT INTO auth_audit_log (target_user_id, action, detail_json, created_at)"
                                 " VALUES ($1, $2, $3::jsonb, now() - make_interval(secs => $4))",
                                 user, action, json.dumps({"reason": reason} if reason else {}), days_ago * 86400)

    async def enabled(self, days_ago: float = 100):
        await self.owner.execute("INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('offboarding-purge',"
                                 " jsonb_build_object('enabled_since', now() - make_interval(secs => $1)))", days_ago * 86400)

    async def leaves(self):
        """퇴사해서 이미 기다리는 날이 지난 사람."""
        await self.person()
        await self.account_event(40)
        await self.enabled()

    async def setting(self, **changes):
        value = {"enabled": True, "reasons": [LEFT], "wait_days": 30, "min_digits": 8, "max_documents": 20} | changes
        await self.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('offboarding_purge', $1::jsonb)"
                                 " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))

    async def record(self, user: UUID = LEAVER):
        return await self.owner.fetchrow("SELECT * FROM offboarding_purge WHERE user_id = $1", user)

    # --- 문서 ----------------------------------------------------------------------------------------------
    async def publish(self, doc_id: str, body: str, *, title="출장 안내", mode="new", extra="", run=True) -> dict:
        text = _md(doc_id, title=title, doc_type="official_policy", body=body).replace("effective_from:", f"{extra}effective_from:", 1)
        res = await self.s.upload("doc.md", text.encode(), "company_admin", mode=mode, **({"doc_id": doc_id} if mode == "new_version" else {}))
        assert res.status_code == 202, res.text
        if run:
            await self.s.run()
        return res.json()

    async def current(self, doc_id: str):
        return await self.owner.fetchrow("SELECT v.*, d.title AS doc_title FROM document d JOIN document_version v ON v.version_id = d.current_version_id"
                                         " WHERE d.doc_id = $1", doc_id)

    async def keep_archive(self, version_id: UUID) -> None:
        """지난 판의 조각을 보관본으로도 둠(밤 정리와 같은 모양)."""
        row = await self.owner.fetchrow("SELECT doc_id, doc_version FROM document_version WHERE version_id = $1", version_id)
        chunks = await self.owner.fetch("SELECT chunk_id, chunk_index, section_path, content FROM chunk_history WHERE version_id = $1 ORDER BY 2", version_id)
        assert chunks
        data = archive_json(version_id, *row, [dict(c) for c in chunks])
        ref = await asyncio.to_thread(ArchiveStore(S3Storage(self.s.s3, self.bucket)).put_once, version_id, data, hashlib.sha256(data).hexdigest())
        await self.owner.execute("UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = $3, chunk_archive_sha256 = $4"
                                 " WHERE version_id = $1", version_id, ref.uri, ref.version_id, hashlib.sha256(data).hexdigest())

    # --- 본 것 ---------------------------------------------------------------------------------------------
    async def everything(self) -> str:
        """이 폐기가 맡은 DB 의 글 전부."""
        rows = await self.owner.fetch(
            "SELECT raw_markdown || coalesce(source_org, '') || coalesce(source_url, '') FROM document_version UNION ALL SELECT title FROM document"
            " UNION ALL SELECT section_path || content || tsv::text FROM chunk UNION ALL SELECT section_path || content || tsv::text FROM chunk_history")
        return "\n".join(row[0] for row in rows).lower().replace("akim@example.com", "<다른 사람>")

    async def assert_searchable_as_it_reads(self) -> None:
        """남은 조각의 벡터가 지금 글의 것."""
        from rag_shared.embedding import embed_text
        from rag_shared.version_header import split_header
        for table in ("chunk", "chunk_history"):
            for row in await self.owner.fetch(f"SELECT c.section_path, c.content, c.embedding::text AS e, v.raw_markdown FROM {table} c JOIN document_version v USING (version_id)"):
                head = split_header(row["raw_markdown"])[0]
                want = fake_vec(embed_text(head["title"], head["chapter_id"], head["chapter_name"], row["section_path"], row["content"]))
                assert max(abs(a - b) for a, b in zip(json.loads(row["e"]), want, strict=True)) < 0.01, row["section_path"]

    def original(self, doc_id: str, version_id: str) -> bytes | None:
        try:
            return self.originals.read(f"{doc_id}.md", version_id)
        except StorageNotFoundError:
            return None

    async def intakes(self, doc_id: str) -> list:
        return await self.owner.fetch("SELECT * FROM document_intake WHERE doc_lineage_key = $1 ORDER BY created_at", doc_id)

    async def redactions(self) -> int:
        return await self.owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_expire' AND detail_json->>'trigger' = 'offboarding_pii_redact'")


def in_folders(s3, bucket: str, root: Path, space: str) -> FolderStorage:
    """S3 에 올린 것을 옮긴 폴더 저장소. 원본의 판 ID 는 그대로."""
    (root / space / ".staging").mkdir(parents=True)
    (root / space / ".rag-store").write_text(space)
    folder = FolderStorage(root / space, space, versioned=PLACES[space].versioned)
    for v in reversed(s3.list_object_versions(Bucket=bucket).get("Versions", [])):
        body = s3.get_object(Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])["Body"].read()
        folder.put(v["Key"], body, hashlib.sha256(body).hexdigest(), media_type="", tag=v["VersionId"])
    return folder


def connect(scene: Scene, monkeypatch, *, folders: Path | None = None) -> None:
    """작업이 여는 저장소와 임베딩을 이 시험의 것으로. 판 삭제 전용 열쇠도 있음."""
    if folders:
        scene.originals = in_folders(scene.s.s3, scene.s.raw, folders, "original")
        scene.archives = in_folders(scene.s.s3, scene.bucket, folders, "archive")
    scene.remover = scene.originals
    monkeypatch.setattr(offboarding, "build_original_store", lambda cfg: OriginalStore(scene.originals))
    monkeypatch.setattr(offboarding, "build_archive_store", lambda cfg: ArchiveStore(scene.archives))
    monkeypatch.setattr(offboarding, "build_original_remover", lambda cfg: scene.remover)
    monkeypatch.setattr(embedding, "load_embedder", lambda cfg: (None, scene.embedder))
    monkeypatch.setattr(offboarding, "time_left", lambda *args: 6600.0)  # 시험은 하루 중 아무 때나 돎

"""Install a verified pack into the explicit v2.3 target, retaining unit checkpoints."""
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import asyncpg

from rag_pipeline import pack_knowledge, pack_law
from rag_pipeline.age_sync import AgeGraphSync
from rag_pipeline.graph_sync import GraphSync, PgGraphSync
from rag_pipeline.index_profile import in_use
from rag_pipeline.law.store import LawEmbeddingError, embed_law
from rag_pipeline.pack_checkpoint import (CONTROL_READ, CONTROL_WRITE, complete, create_checkpoint, get_checkpoint, initial_state,
                                          required_states, save_checkpoint)
from rag_pipeline.pack_database import InstallError, check_permissions
from rag_pipeline.pack_departments import map_departments, parse_map
from rag_pipeline.pack_input import cut_for_company
from rag_pipeline.pack_kind import Kind, Run
from rag_pipeline.pack_vectors import lowest_cosine, vector_text
from rag_pipeline.reservation_locks import LOCK_SESSION, RECONCILE_LOCK, advisory_lock
from rag_pipeline.swap_gate import require_stored_model, writing
from rag_shared.age import DEFAULT_AGE_GRAPH_NAME, validate_graph_backend, verify_age_ready
from rag_shared.embed_check import BATCH, MIN_COSINE, EmbeddingModelMismatch, load_reference, require_model
from rag_shared.embedding import OpenAIEmbeddingClient

DEFAULT_PACK_EMBED_TIMEOUT_S = 30.0
DEFAULT_PACK_DB_TIMEOUT_S = 5.0
INSTALL_KEY = "external-pack-install"
# 결과에 함께 알리는 상태 값
REPORTED = ("retagged_chunks", "retagged_law_chunks", "skipped_terms", "overlapping_terms", "restricted_terms", "skipped_documents", "other_documents",
            "revoked_links")
KINDS: dict[str, Kind] = {"knowledge": pack_knowledge.KIND, "law": pack_law.KIND}


@dataclass(frozen=True)
class Vectors:
    """임베딩 입력 글의 벡터: 팩이 담아 온 것이 있으면 그것, 없으면 이 서버에서 계산. `how` 는 결과에 적을 말."""
    how: str | None = None
    packed: Mapping[str, bytes] | None = None
    embedder: Any = None
    slots: int = 1

    async def of(self, conn, texts: Sequence[str]) -> list:
        if self.packed is not None:
            return [vector_text(self.packed[text]) for text in texts]
        try:
            return await embed_law(conn, [{"embed_text": text} for text in texts], self.embedder, self.slots)
        except LawEmbeddingError as e:
            raise InstallError(str(e).removeprefix("law ")) from None
        except EmbeddingModelMismatch as e:
            raise InstallError(str(e)) from None


async def _require_model(conn, reference_sha256: str) -> None:
    try:
        await require_stored_model(conn, reference_sha256)
    except EmbeddingModelMismatch:
        raise InstallError("the stored vectors come from another embedding model: set RAG_PACK_EMBED_BASE_URL and RAG_PACK_EMBED_REFERENCE_PATH"
                           " to the model in use") from None


async def _choose_vectors(conn, pack, embedder, slots) -> Vectors:
    """임베딩 서버가 있으면 몇 개를 견줘 다른 모델의 값이면 모두 새로 계산."""
    if int(slots) < 1:
        raise InstallError("RAG_PACK_EMBED_SLOTS must be positive")
    server = Vectors("computed", embedder=embedder, slots=int(slots))
    if pack.vectors is None:
        if embedder is None:
            raise InstallError("embedding settings required for packs without vectors")
        return server
    if embedder is None:
        await _require_model(conn, load_reference().digest)  # 팩의 벡터는 앱에 든 기준 파일의 모델이 만든 것
        return Vectors("pack (not compared: no embedding server)", pack.vectors)
    try:
        lowest = await lowest_cosine(conn, [(row, text) for text, row in pack.vectors.items()], embedder, server.slots)
    except Exception as e:
        raise InstallError(f"embedding server failed while comparing pack vectors ({type(e).__name__})") from None
    if lowest < MIN_COSINE:
        return Vectors(f"computed (pack vectors differ from this embedding server: cosine {lowest:.3f})", embedder=embedder, slots=server.slots)
    return Vectors("pack", pack.vectors)


def _keep_source(state: dict, vectors: Vectors) -> None:
    """처음에 고른 쪽을 확인 기록에 적고, 이어 넣을 때 다르면 멈춤: 한 팩에 두 모델의 벡터가 섞이지 않게. 아직 아무것도 넣지 않았으면 다시 고름."""
    source = "computed" if vectors.packed is None else "pack"
    if not state["changed_count"]:
        state.pop("vectors", None)
    if (first := state.setdefault("vectors", source)) != source:
        raise InstallError(f"this install began with vectors from '{first}' and would continue with '{source}'; "
                           "use the embedding server settings of the first run")


async def _check_target(conn, target: str) -> None:
    who = await conn.fetchrow("SELECT current_database() AS db, session_user AS login, current_user AS effective")
    if (who["db"], who["login"], who["effective"]) != (target, "rag_pipeline", "rag_pipeline"):
        raise InstallError("database and both PostgreSQL role identities must match the explicit pack target")


async def _write_units(run: Run, kind: Kind, vectors: Vectors, pending: set[str]) -> None:
    for name, unit in list(kind.units(run.pack).items())[run.state["completed"]:]:
        made = await vectors.of(run.conn, kind.texts(run.pack, unit)) if name in pending else []
        async with run.conn.transaction():
            run.state["changed_count"] += await kind.write(run, unit, made)
            run.state["completed"] += 1
            await save_checkpoint(run.conn, run.pack, run.state)


async def apply_pack(conn, pack, target: str, *, embedder_factory=None, slots=1, graph_sync: GraphSync = PgGraphSync()) -> dict:
    await _check_target(conn, target)
    async with writing(conn) as may_write:
        if not may_write:
            raise InstallError("the embedding model is being changed; run the same pack again after the swap has finished")
        return await _apply(conn, pack, embedder_factory, slots, graph_sync)


async def _apply(conn, pack, embedder_factory, slots, graph_sync: GraphSync) -> dict:
    kind = KINDS[pack.manifest.kind]
    units = kind.units(pack)
    async with advisory_lock(conn, RECONCILE_LOCK, INSTALL_KEY, wait=True):
        await check_permissions(conn, CONTROL_READ)
        saved = await get_checkpoint(conn, pack, list(units))
        if saved and saved["status"] == "complete":
            used = saved.get("dept_map", pack.dept_map)  # 법령 팩의 기록에는 없음
            return {"status": "skipped", "changed_count": 0, "sha256": pack.sha256, **({"installed_dept_map": used} if used != pack.dept_map else {})}
        # Permissions and all conflicts are checked before the reservation writes any rows.
        await check_permissions(conn, CONTROL_WRITE | kind.privileges(pack))
        run = Run(conn, pack, saved or initial_state(pack), await required_states(conn, pack), graph_sync)
        pending = await kind.check(run)
        vectors = Vectors()
        if any(kind.texts(pack, units[name]) for name in pending):
            vectors = await _choose_vectors(conn, pack, embedder_factory() if embedder_factory else None, slots)
            _keep_source(run.state, vectors)
        if not saved:
            await create_checkpoint(conn, pack, run.state)
        await _write_units(run, kind, vectors, pending)
        status = await complete(conn, pack, run.state)
        return {"status": status, "changed_count": run.state["changed_count"], "sha256": pack.sha256,
                **({"vectors": vectors.how} if vectors.how else {}),
                **{k: run.state[k] for k in REPORTED if k in run.state}}


def _positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
        if not 0 < value < math.inf:
            raise ValueError
    except ValueError:
        raise InstallError(f"{name} must be a positive finite number") from None
    return value


def _embedding_from_env(tokenizer):
    url = os.environ.get("RAG_PACK_EMBED_BASE_URL", "")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise InstallError("explicit RAG_PACK_EMBED_BASE_URL required")
    timeout_s = _positive_float_env("RAG_PACK_EMBED_TIMEOUT_S", DEFAULT_PACK_EMBED_TIMEOUT_S)
    client = OpenAIEmbeddingClient(url, os.environ.get("RAG_PACK_EMBED_MODEL", "nlpai-lab/KURE-v3"), timeout_s,
                                   os.environ.get("RAG_PACK_EMBED_API_KEY") or "unused", tokenizer=tokenizer)
    try:
        return require_model(client, os.environ.get("RAG_PACK_EMBED_REFERENCE_PATH", ""), int(os.environ.get("EMBED_BATCH_SIZE") or BATCH))
    except ValueError as e:
        raise InstallError(str(e)) from None


async def _graph_sync_from_env(conn) -> GraphSync:
    """워커와 같은 두 값. 다르게 두면 팩이 만든 관계가 AGE 그래프에 빠지므로, AGE 를 쓸 수 없으면 넣기 전에 멈춤."""
    name = os.environ.get("AGE_GRAPH_NAME") or DEFAULT_AGE_GRAPH_NAME
    try:
        if validate_graph_backend(os.environ.get("GRAPH_BACKEND") or "pg") == "pg":
            return PgGraphSync()
        await verify_age_ready(conn, name)
    except (RuntimeError, ValueError) as e:  # 틀린 값, AGE 가 없는 DB
        raise InstallError(str(e)) from None
    return AgeGraphSync(PgGraphSync(), name)


async def apply_from_env(pack, tokenizer):
    dsn = os.environ.get("RAG_PACK_DATABASE_URL", "")
    target = os.environ.get("RAG_PACK_TARGET_DATABASE", "")
    parsed = urlsplit(dsn)
    if (not target or parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname
            or parsed.username != "rag_pipeline" or unquote(parsed.path) != f"/{target}"):
        raise InstallError("explicit PostgreSQL URL for rag_pipeline and the named pack target are required")
    codes = parse_map(os.environ.get("RAG_PACK_DEPT_MAP", ""))
    unused = sorted(codes.keys() - pack.dept_map.keys())  # 여러 팩에 같은 표를 쓰므로 거절하지 않고 알림
    pack = map_departments(pack, codes)
    db_timeout_s = _positive_float_env("RAG_PACK_DB_TIMEOUT_S", DEFAULT_PACK_DB_TIMEOUT_S)
    conn = await asyncpg.connect(dsn, timeout=db_timeout_s,
                                 server_settings=LOCK_SESSION | {"search_path": "pg_catalog,public"})
    try:
        graph_sync = await _graph_sync_from_env(conn)
        if pack.docs:  # 법령 팩은 공급자가 쪼갠 조각을 그대로 넣음
            pack = cut_for_company(pack, tokenizer, await in_use(conn))
        needs_server = pack.vectors is None or os.environ.get("RAG_PACK_EMBED_BASE_URL")
        if needs_server:
            await _require_model(conn, load_reference(os.environ.get("RAG_PACK_EMBED_REFERENCE_PATH", "")).digest)
        done = await apply_pack(conn, pack, target, slots=os.environ.get("RAG_PACK_EMBED_SLOTS", "1"), graph_sync=graph_sync,
                                embedder_factory=(lambda: _embedding_from_env(tokenizer)) if needs_server else None)
        return done | ({"unused_departments": unused} if unused else {})
    finally:
        await conn.close()

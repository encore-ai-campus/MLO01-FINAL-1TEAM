"""`begin`: 바꿔도 되는지 보고, 조각을 쓰는 일을 멈추고, 지금 벡터를 떠 둠. 벡터는 아직 고치지 않음."""
import asyncio
import hashlib
import shutil
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from rag_pipeline.embedding_swap import SwapRefused
from rag_pipeline.embedding_swap.rewrite import Server
from rag_pipeline.embedding_swap.texts import KINDS, pages
from rag_pipeline.storage import StorageError, StorageTransientError, SwapBackup, storage_error_name
from rag_pipeline.swap_gate import Model
from rag_shared.embed_check import MIN_COSINE, Reference, cosine, load_reference
from rag_shared.embed_tokens import count_embed_tokens, load_verified_tokenizer
from rag_shared.embedding import EMBED_DIM

BYTES_PER_CHUNK = 2200  # 벡터 2,052 와 번호 둘. 3만 조각에 57MB 를 재고 여유를 둠
FUNCTION = "public.fn_swap_embeddings(text, text[], public.halfvec[])"
UNFINISHED_PACK_SQL = "SELECT EXISTS (SELECT FROM pipeline_checkpoint WHERE pipeline_name LIKE 'external-pack:%' AND metadata_json->>'status' = 'installing')"


@dataclass(frozen=True)
class NewModel:
    """`begin` 이 받는 새 모델의 값. 서버는 아직 옛 모델이므로 새 모델은 파일 둘로 봄."""
    name: str
    tokenizer_path: Path
    reference_path: Path
    max_tokens: int

    def load(self) -> tuple[Model, Reference, object]:
        try:
            sha256 = hashlib.sha256(self.tokenizer_path.read_bytes()).hexdigest()
            tokenizer, reference = load_verified_tokenizer(self.tokenizer_path, sha256), load_reference(self.reference_path)
        except (OSError, ValueError) as e:
            raise SwapRefused(f"새 모델의 토크나이저나 기준 파일을 읽을 수 없습니다({type(e).__name__})") from None
        return Model(self.name, sha256, reference.digest, self.max_tokens), reference, tokenizer


def refuse_same_or_wrong(old: Reference, new: Reference) -> None:
    """새 모델의 기준 파일이 1,024차원이고, 옛 모델과 같은 글로 만들었고, 값이 다른지."""
    if any(len(vector) != EMBED_DIM for vector in new.vectors):
        raise SwapRefused(f"새 모델의 벡터가 {EMBED_DIM}차원이 아닙니다")
    if new.texts != old.texts:
        raise SwapRefused("새 모델의 기준 파일이 지금 기준 파일과 다른 글로 만들어졌습니다. `reference` 명령으로 만드세요")
    if min(cosine(a, b) for a, b in zip(old.vectors, new.vectors, strict=True)) >= MIN_COSINE:
        raise SwapRefused("새 모델의 기준 파일이 지금 모델의 값과 같습니다. 바꿀 것이 없거나, 옛 모델이 켜진 서버로 만든 파일입니다")


def free_bytes() -> int:
    return shutil.disk_usage(tempfile.gettempdir()).free


async def refuse_unusable_store(store: SwapBackup, chunks: int) -> None:
    """적재를 멈추기 앞에 봄: 저장소에 쓰고 지울 수 있는지, 두 파일이 임시 폴더에 들어가는지."""
    try:
        await asyncio.to_thread(store.check)
        usable = await asyncio.to_thread(store.can_write_and_delete)
    except StorageTransientError:
        raise
    except (RuntimeError, StorageError) as e:  # 앞의 것은 폴더의 표시 파일 · 하드 링크
        raise SwapRefused(f"MODEL_SWAP_STORE 에 쓸 수 없습니다({e if isinstance(e, RuntimeError) else storage_error_name(e)})") from None
    if not usable:
        raise SwapRefused("MODEL_SWAP_STORE 에 쓴 것을 지울 수 없습니다. 백업은 3일 뒤 지워야 합니다")
    if (needed := chunks * BYTES_PER_CHUNK) > (free := free_bytes()):
        raise SwapRefused(f"임시 폴더의 빈 자리가 {free >> 20}MB 인데 백업에 {(needed >> 20) + 1}MB 가 듭니다. TMPDIR 을 넓은 곳으로 두세요")


async def expected_time(conn, server: Server, chunks: int) -> timedelta:
    """실제 글 한 묶음을 지금 모델로 재서 어림함. 새 모델이 더 크면 더 걸림."""
    async for page in pages(conn, KINDS[0]):
        texts = [text for _, _, text in page.texts()][:server.embedder.passages_per_request]
        started = time.monotonic()
        await server.embed(conn, texts)
        return timedelta(seconds=round((time.monotonic() - started) / len(texts) * chunks))
    return timedelta(0)


async def check_database(conn) -> None:
    """증분이 들어갔고 이 계정이 부를 수 있는지."""
    ready = await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL AND has_function_privilege(to_regprocedure($1), 'EXECUTE')", FUNCTION)
    if not ready:
        raise SwapRefused("DB 증분 20261231_01(fn_swap_embeddings)이 들어가지 않았습니다")


async def refuse_unfinished_pack(conn) -> None:
    """끊긴 팩 설치를 남겨 두면, 이어서 넣을 때 벡터를 가져오던 쪽과 달라 끝낼 수 없음."""
    if await conn.fetchval(UNFINISHED_PACK_SQL):
        raise SwapRefused("설치하다 끊긴 팩이 있습니다. 같은 팩의 설치를 먼저 끝내세요")


async def refuse_too_long(conn, tokenizer, old: Model, new: Model) -> None:
    """새 토크나이저로 다시 재서 상한을 넘는 조각이 있으면 그 문서의 번호를 모아 알림(3.5 '토크나이저가 바뀌는 교체')."""
    if new.tokenizer_sha256 == old.tokenizer_sha256 and new.max_tokens >= old.max_tokens:
        return
    found: Counter[str] = Counter()
    for kind in KINDS:
        async for page in pages(conn, kind):
            found.update(version.name for version, _, text in page.texts() if count_embed_tokens(tokenizer, text) > new.max_tokens)
    if found:
        raise SwapRefused(f"새 토크나이저로 {new.max_tokens}토큰을 넘는 조각이 {found.total()}개 있습니다. 새 모델이 더 긴 글을 받으면"
                          f" --max-tokens 를 올리고, 아니면 이 문서들을 다시 올려 새로 쪼개야 합니다: {', '.join(sorted(found))}")

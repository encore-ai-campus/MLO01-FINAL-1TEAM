"""임베딩 모델을 바꾸고 되돌리는 명령(계정 `rag_pipeline`, 설정은 워커와 같은 환경 변수와 `MODEL_SWAP_STORE`).

차례는 begin → (서버의 모델을 바꿈) → reembed → finish → (3일 뒤) cleanup 이고, 되돌릴 때는 restore → (서버를 옛 모델로) → restore → cleanup.
`reference` 는 새 모델의 기준 파일을 만들며 DB 를 쓰지 않음. 어디서 끊겨도 같은 명령을 다시 부르면 이어짐.
종료 코드: 0 됨 / 1 멈춤(다시 부르면 이어짐) / 2 지금은 할 수 없음 / 3 다른 교체 명령이 돌고 있음.
"""
import argparse
import asyncio
import json
import logging
import sys
from functools import partial
from pathlib import Path

import asyncpg
import openai

from rag_pipeline.config import Config
from rag_pipeline.embedding_slots import embed_client
from rag_pipeline.embedding_swap import SwapInterrupted, SwapRefused
from rag_pipeline.embedding_swap.start import NewModel
from rag_pipeline.embedding_swap.steps import NEXT, WHERE, Desk, begin, cleanup, finish, reembed, restore
from rag_pipeline.embedding_swap.texts import use_binary_vectors
from rag_pipeline.jobs.registry import PIPELINE
from rag_pipeline.reservation_locks import LOCK_SESSION, RECONCILE_LOCK, try_advisory_lock
from rag_pipeline.storage import StorageError, build_swap_backup, storage_error_name
from rag_pipeline.swap_gate import COMMAND_KEY, read_record
from rag_shared import logs
from rag_shared.embed_check import load_reference

log = logging.getLogger(__name__)
OK, INTERRUPTED, REFUSED, BUSY = 0, 1, 2, 3
CONNECT_TIMEOUT_S, STATEMENT_TIMEOUT_S = 10, 1800
SESSION = LOCK_SESSION | {"lock_timeout": "1min", "application_name": "rag_embedding_swap"}


def say(text: str) -> None:
    print(text, flush=True)


def _config() -> Config:
    try:
        return Config.from_env()
    except KeyError as e:
        raise SwapRefused(f"{e.args[0]} 이 없습니다") from None
    except ValueError as e:
        raise SwapRefused(str(e)) from None


async def _run(cfg: Config, step) -> int:
    if (store := build_swap_backup(cfg)) is None:
        raise SwapRefused("MODEL_SWAP_STORE 가 없습니다")
    conn = await asyncpg.connect(cfg.database_url, timeout=CONNECT_TIMEOUT_S, command_timeout=STATEMENT_TIMEOUT_S, server_settings=SESSION)
    try:
        if not await conn.fetchval("SELECT session_user = $1 AND current_user = $1", PIPELINE):
            raise SwapRefused(f"이 명령의 DB 계정은 {PIPELINE} 입니다")
        if not await try_advisory_lock(conn, RECONCILE_LOCK, COMMAND_KEY):  # 연결을 닫을 때 풀림
            say("다른 교체 명령이 돌고 있습니다")
            return BUSY
        await use_binary_vectors(conn)
        return await _guided(Desk(conn, cfg, store, say, await read_record(conn)), step)
    finally:
        await conn.close()
        store.close()


async def _guided(desk: Desk, step) -> int:
    """앞뒤로 지금 어디인지와 다음에 할 일을 알림. 기록은 끝난 뒤 다시 읽음."""
    say(f"지금: {WHERE[desk.status]}")
    try:
        await step(desk)
        return OK
    finally:
        if not desk.conn.is_closed():
            status = (record := await read_record(desk.conn)) and record.status
            say(f"지금: {WHERE[status]}\n다음: {NEXT[status]}")


async def _command(step) -> int:
    try:
        return await _run(_config(), step)
    except SwapRefused as e:
        say(f"할 수 없음: {e}")
        return REFUSED
    except (SwapInterrupted, StorageError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
        code = getattr(e, "sqlstate", None) or storage_error_name(e)
        log.error("교체 명령이 멈춤", exc_info=True, extra={"event": "embedding_swap.interrupted", "code": code})
        say(f"멈춤: {e if isinstance(e, SwapInterrupted) else code}. 까닭이 풀리면 같은 명령을 다시 부르세요")
        return INTERRUPTED


def write_reference(out: Path, revision: str) -> int:
    """지금 EMBED_BASE_URL · EMBED_MODEL 의 서버로 기준 파일을 만듦. 글은 지금 기준 파일(EMBED_REFERENCE_PATH)의 것: 같은 글이어야 두 모델을 견줌."""
    try:
        cfg = _config()
        _, client = embed_client(cfg)
        items = [{"text": text, "vector": [round(x, 6) for x in client.embed_query(text)]} for text in load_reference(cfg.embed_reference_path).texts]
        out.write_text(json.dumps({"model": cfg.embed_model, "revision": revision, "items": items}, ensure_ascii=False), encoding="utf-8")
    except openai.OpenAIError as e:
        say(f"멈춤: 임베딩 서버가 답하지 않습니다({type(e).__name__})")
        return INTERRUPTED
    except (SwapRefused, OSError, ValueError) as e:
        say(f"할 수 없음: {e}")
        return REFUSED
    say(f"{out} 에 {cfg.embed_model} 의 기준 벡터를 적었습니다")
    return OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m rag_pipeline.embedding_swap", description="임베딩 모델을 바꾸고 되돌립니다")
    names = parser.add_subparsers(dest="command", required=True, metavar="<명령>")
    off = argparse.ArgumentParser(add_help=False)
    off.add_argument("--vector-channel-off", action="store_true", help="서버의 VECTOR_CHANNEL_ENABLED 를 끄고 다시 띄운 것을 확인함")
    start = names.add_parser("begin", parents=[off], help="확인하고, 적재를 멈추고, 지금 벡터를 떠 둠")
    start.add_argument("--model", required=True, help="새 모델의 이름(기록과 안내에 씀)")
    start.add_argument("--tokenizer", required=True, type=Path, help="새 모델의 tokenizer.json")
    start.add_argument("--reference", required=True, type=Path, help="`reference` 로 만든 새 모델의 기준 파일")
    start.add_argument("--max-tokens", type=int, help="새 모델의 EMBED_MAX_TOKENS(기본: 지금 값)")
    names.add_parser("reembed", help="새 모델로 모든 조각을 다시 임베딩")
    names.add_parser("finish", help="다 됐는지 보고 적재를 다시 엶")
    back = names.add_parser("restore", parents=[off], help="옛 벡터로 되돌림")
    back.add_argument("--recompute", action="store_true", help="백업을 쓰지 않고 옛 모델로 모두 다시 계산")
    names.add_parser("cleanup", help="백업을 지움(3일 뒤, 또는 되돌린 뒤)")
    reference = names.add_parser("reference", help="지금 임베딩 서버의 모델로 기준 파일을 만듦(DB 를 쓰지 않음)")
    reference.add_argument("--out", required=True, type=Path)
    reference.add_argument("--revision", default="", help="모델의 판(파일에 적어 둠)")
    return parser


def _step(args: argparse.Namespace):
    if args.command == "begin":
        async def start(desk: Desk) -> None:
            limit = desk.cfg.embed_max_tokens if args.max_tokens is None else args.max_tokens
            await begin(desk, NewModel(args.model, args.tokenizer, args.reference, limit), channel_off=args.vector_channel_off)
        return start
    if args.command == "restore":
        return partial(restore, channel_off=args.vector_channel_off, recompute=args.recompute)
    return {"reembed": reembed, "finish": finish, "cleanup": cleanup}[args.command]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logs.setup("rag_embedding_swap")
    if args.command == "reference":
        return write_reference(args.out, args.revision)
    return asyncio.run(_command(_step(args)))


if __name__ == "__main__":
    sys.exit(main())

"""법령을 법제처와 맞추는 작업(계정 `rag_pipeline`). 법 하나를 맞추는 일은 `law/sync.py`, 여기는 어느 법을 부르고 실패를 어떻게 셀지."""
import logging
import re
import sys
from argparse import ArgumentParser, ArgumentTypeError
from collections.abc import Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field

from rag_pipeline.config import Config
from rag_pipeline.embedding_slots import load_embedder
from rag_pipeline.jobs import JobConfigError, Tally, check_or_config_error, job_setting
from rag_pipeline.law.ports import LawSource, LawSourceError
from rag_pipeline.law.source import LawGoKrSource
from rag_pipeline.law.store import OldLaw, law_pack_installing, numbered_laws, old_by_title, old_laws, turned_off_laws
from rag_pipeline.law.sync import LawTools, drop_law, identify, sync_law, use_stored
from rag_pipeline.law.versions import LawRejected
from rag_pipeline.pack_store import INSTALL_KEY
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock, connection_lost
from rag_pipeline.storage import build_law_raw_store, storage_error_name
from rag_pipeline.swap_gate import Model, require_stored_model
from rag_shared.current_version import today_kst
from rag_shared.laws import DOC_CODE, LAW_ID
from rag_shared.policy_settings.law_sync import LawSyncPolicy

log = logging.getLogger(__name__)
MAX_SILENT = 5  # 법제처가 연달아 이만큼 답하지 않으면 그만둠: 멈춘 날 법마다 60초씩 기다리지 않게
ACCEPT = re.compile(rf"{DOC_CODE}({LAW_ID})@([0-9]{{8}}-[0-9]+)")


def _accepted(text: str) -> tuple[str, str]:
    if not (match := ACCEPT.fullmatch(text)):
        raise ArgumentTypeError("LAW-API-001872@20261208-285279 꼴이어야 합니다")
    return match[1], match[2]


def arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--accept", action="append", default=[], type=_accepted, metavar="<doc_code>@<law_version>",
                        help="조문이 절반 아래로 줄었어도 받을 판. 로그가 알려 준 이름 그대로(여러 번 가능)")


class _SourceDown(Exception):
    """법제처가 멈춤: 남은 법을 부르지 않음."""


@asynccontextmanager
async def _law_tools(conn):
    """환경 변수에서 만듦. 임베딩 값은 워커와 같은 자리(`Config` · `load_embedder`)."""
    try:
        cfg = Config.from_env()
        if "law" not in cfg.store_urls:
            raise ValueError("LAW_RAW_STORE(또는 LAW_RAW_BUCKET) 가 없습니다")
        model = Model.of(cfg)
        await require_stored_model(conn, model.reference_sha256, model.tokenizer_sha256)
        tokenizer, embedder = load_embedder(cfg)
        store = build_law_raw_store(cfg)
        source = LawGoKrSource.from_env()
    except KeyError as e:
        raise JobConfigError(f"{e.args[0]} 이 없습니다") from None
    except (ValueError, OSError) as e:
        raise JobConfigError(str(e)) from None
    try:
        await check_or_config_error(store)
        yield LawTools(conn, source, store, embedder, tokenizer, cfg.embed_slots, cfg.embed_max_tokens)
    finally:
        await source.aclose()
        store.close()


def _why(error: Exception) -> str:
    """까닭의 이름. 예외의 글은 남기지 않음(답의 글이나 DB 의 값이 들 수 있음)."""
    if isinstance(error, (LawSourceError, LawRejected)):
        return error.code
    return getattr(error, "sqlstate", None) or storage_error_name(error)


@dataclass
class _Run:
    """실행 하나: 법 하나씩 맞추고, 실패한 법은 까닭을 남기고 세고 다음으로."""
    conn: object
    policy: LawSyncPolicy
    accept: list[tuple[str, str]]
    tally: Tally
    silent: int = 0  # 연달아 답하지 않은 수. 답을 받았을 때만 0 으로(법을 끄는 일은 법제처를 부르지 않음)
    ended: list[str] = field(default_factory=list)  # 이번에 끝을 적은 없어진 행정규칙

    async def drop_excluded(self) -> None:
        """뺄 법을 끔. 법제처에 묻지 않으므로 받기를 끈 회사에서도, 법제처가 멈춘 날에도 들음."""
        old = await old_by_title(self.conn)
        for law_id in self.policy.excluded_law_ids:
            with self._one(law_id):
                await self._drop(law_id, old.get(law_id, ()))

    async def use_stored(self) -> None:
        """받기를 끈 회사: 다시 쓰기로 한 법을 켜고 옛 번호의 줄을 새 줄로 바꿈. 받아야 하는 것은 하지 않음."""
        targets = {law_id: [] for law_id in await turned_off_laws(self.conn)} | await old_by_title(self.conn)
        for law_id in sorted(targets.keys() - set(self.policy.excluded_law_ids)):
            with self._one(law_id):
                self.tally.done += bool(await use_stored(self.conn, law_id, targets[law_id], today_kst()))

    async def every_law(self, tools: LawTools) -> None:
        for law_id, old in sorted((await self._targets(tools.source)).items()):
            with self._one(law_id):
                await (self._drop(law_id, old) if law_id in self.policy.excluded_law_ids else self._sync(law_id, old, tools))

    async def _targets(self, source: LawSource) -> dict[str, list[OldLaw]]:
        """맞출 법과 그 옛 줄. 옛 번호만 있는 법은 법제처에 한 번 물어야 번호를 앎."""
        targets = {law_id: [] for law_id in (*await numbered_laws(self.conn), *self.policy.extra_law_ids)}
        for old in await old_laws(self.conn):
            with self._one(old.doc_codes[0]):
                targets.setdefault(await identify(source, old), []).append(old)
                self.silent = 0
        return targets

    async def _drop(self, law_id: str, old: Sequence[OldLaw]) -> None:
        self.tally.done += bool(await drop_law(self.conn, law_id, old))

    async def _sync(self, law_id: str, old: Sequence[OldLaw], tools: LawTools) -> None:
        outcome = await sync_law(law_id, tools, old=old, accept={name for number, name in self.accept if number == law_id})
        self.silent = 0
        self.tally.done += any((outcome.added, outcome.switched, outcome.old_off))
        if outcome.ended:
            self.tally.failed += 1
            self.ended.append(law_id)
            log.warning("행정규칙이 없어져 끝을 적음: %s", law_id, extra={"event": "law_sync.rule_ended", "key": law_id})

    @contextmanager
    def _one(self, number: str):
        try:
            yield
        except Exception as e:  # 받기 · 확인 · 임베딩 · 저장소 · DB 오류에 공통 부모가 없어 여기서 모두 받음
            if connection_lost(self.conn):
                raise
            self._failed(number, e)

    def _failed(self, number: str, error: Exception) -> None:
        self.tally.failed += 1
        code, what = _why(error), "법령을 맞추지 못함"
        if isinstance(error, LawRejected) and code == "SHRUNK":
            what = f"조문이 절반 아래로 줄어 넣지 않음. 맞는 개정이면 --accept {error.what} 으로 다시 돌림"
        log.warning("%s: %s", what, number, extra={"event": "law_sync.failed", "key": number, "code": code})
        if getattr(error, "no_answer", False):
            self.silent += 1
        elif isinstance(error, (LawSourceError, LawRejected)):  # 답은 왔는데 그 법만 틀림
            self.silent = 0
        if self.silent == MAX_SILENT:
            raise _SourceDown from None


def _rules_ended(numbers: Sequence[str]) -> JobConfigError:
    """없어진 규칙을 알리는 오류. 도중에 멈춘 것이면 이 오류에 덮이므로 그 까닭을 먼저 기록에 남김."""
    if error := sys.exception():
        log.error("끝까지 돌지 못함. 남은 법은 다음 실행이 봄", exc_info=True, extra={"event": "law_sync.cut", "code": _why(error)})
    return JobConfigError(f"없어진 행정규칙: {', '.join(numbers)}. 번호가 바뀌었으면 law_sync 설정의 extra_law_ids 에 더해야 함")


async def _receive(run: _Run) -> None:
    try:
        async with _law_tools(run.conn) as tools:
            await run.every_law(tools)
    except _SourceDown:
        log.error("법제처가 연달아 %d번 답하지 않아 그만둠", MAX_SILENT, extra={"event": "law_sync.source_down"})
    finally:  # 끝은 한 번만 적히므로 다른 실패보다 먼저 알림: 코드 1 로 끝내면 다시 돌린 실행이 0 이라 묻힘
        if run.ended:
            raise _rules_ended(run.ended)


async def law_sync(conn, tally, accept=()) -> None:
    """`done` 은 바뀐 법의 수. 팩 설치와는 같은 잠금으로 겹치지 않음: 설치가 끊긴 동안 줄을 넣거나 고치면 이어서 설치하지 못함."""
    policy = await job_setting(conn, "law_sync")
    async with advisory_lock(conn, RECONCILE_LOCK, INSTALL_KEY) as alone:
        if not alone or await law_pack_installing(conn):
            tally.failed += 1
            log.error("팩을 설치하는 중이라 법령을 맞추지 않음. 설치가 끊겼으면 같은 명령으로 끝내야 함", extra={"event": "law_sync.pack_installing"})
            return
        run = _Run(conn, policy, accept, tally)
        await run.drop_excluded()
        if not policy.enabled:
            log.info("법령 받기가 꺼져 있어 저장된 법령만 맞춤", extra={"event": "law_sync.disabled"})
            await run.use_stored()
        else:
            await _receive(run)

"""명령 다섯의 차례. 어디까지 왔는지는 교체 기록 하나로만 보고, 차례가 아니면 거절함."""
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from rag_pipeline.config import Config
from rag_pipeline.embedding_slots import embed_client
from rag_pipeline.embedding_swap import SwapRefused
from rag_pipeline.embedding_swap.backup import fetch_all, take_backup, work_folder
from rag_pipeline.embedding_swap.rewrite import DONE, Rewriter, Server, why_not_done
from rag_pipeline.embedding_swap.start import NewModel, check_database, refuse_same_or_wrong, refuse_too_long, refuse_unfinished_pack
from rag_pipeline.reservation_locks import RECONCILE_LOCK, try_advisory_lock
from rag_pipeline.storage import SwapBackup
from rag_pipeline.swap_gate import GATE_KEY, NEW, OLD, Model, SwapRecord, read_record, save_record
from rag_shared.current_version import KST
from rag_shared.embed_check import load_reference

log = logging.getLogger(__name__)
KEEP = timedelta(days=3)  # 백업을 뜬 뒤 되돌릴 수 있는 기간(16차 회신 257줄, 04 ERD v2.5 104줄)
WAIT_S = 1.0
CHANNEL = "서버의 벡터 채널을 끄세요(VECTOR_CHANNEL_ENABLED=false 로 다시 띄움). 이 명령은 그것을 볼 수 없습니다. 껐으면 --vector-channel-off 를 붙여 다시 부르세요"
WHERE = {
    None: "교체 중이 아닙니다",
    "preparing": "교체를 준비하는 중입니다. 벡터는 그대로이고 적재는 멈춰 있습니다",
    "backed_up": "백업까지 끝났습니다. 벡터는 그대로이고 적재는 멈춰 있습니다",
    "reembedding": "새 모델로 다시 임베딩하는 중입니다. 적재는 멈춰 있습니다",
    "reembedded": "모두 다시 임베딩했습니다. 확인이 남았고 적재는 멈춰 있습니다",
    "finished": "새 모델로 바꾸는 일이 끝났고 되돌릴 수 있는 기간입니다",
    "restoring": "옛 벡터로 되돌리는 중입니다. 적재는 멈춰 있습니다",
    "restored": "옛 모델의 벡터로 돌아왔습니다",
    "closed": "교체 중이 아닙니다",
}
NEXT = {
    None: "바꾸려면 `begin`",
    "preparing": "`begin` 을 다시 부르거나, 그만두려면 `restore`",
    "backed_up": "임베딩 서버의 모델과 이 명령의 EMBED_* 설정을 새 모델로 바꾸고 `reembed`. 그만두려면 `restore`",
    "reembedding": "`reembed` 를 다시 부르면 이어집니다. 그만두려면 `restore`",
    "reembedded": "`finish`. 되돌리려면 `restore`",
    "finished": "나빠졌으면 `restore`, 기간이 지나면 `cleanup`",
    "restoring": "임베딩 서버의 모델과 이 명령의 EMBED_* 설정을 옛 모델로 두고 `restore` 를 다시",
    "restored": "`cleanup`",
    "closed": "바꾸려면 `begin`",
}
AFTER = """할 일이 남았습니다. 차례대로:
 1. 서버 · 접수 앱 · 워커 · 팩 설치의 EMBED_* 설정(모델 · 토크나이저와 그 해시 · 기준 파일 · 상한)을 {name} 의 것으로 고치고 다시 띄웁니다
 2. 색인을 다시 만듭니다(계정 rag_batch): python -m rag_pipeline.jobs maintain --reindex
 3. 벡터 채널을 켭니다(VECTOR_CHANNEL_ENABLED=true 로 서버를 다시 띄움)
 4. 근거 부족의 기준값(설정 answer_evidence)을 이 모델로 다시 재서 정합니다. 저절로 바뀌지 않습니다"""


@dataclass
class Desk:
    """명령 하나가 쓰는 것."""
    conn: Any
    cfg: Config
    store: SwapBackup
    say: Callable[[str], None]
    record: SwapRecord | None = None

    @property
    def status(self) -> str | None:
        return self.record and self.record.status

    def require(self, *allowed: str | None) -> None:
        if self.status not in allowed:
            raise SwapRefused("지금 부를 명령이 아닙니다")

    async def save(self, record: SwapRecord) -> None:
        self.record = await save_record(self.conn, record)
        log.info("교체 %s: %s", record.swap_id, record.status, extra={"event": f"embedding_swap.{record.status}"})

    async def close_gate(self) -> None:
        """기록을 적은 뒤에 부름: 이미 하던 일이 모두 끝나기를 기다리고, 연결을 닫을 때까지 혼자 쥠."""
        waited = False
        while not await try_advisory_lock(self.conn, RECONCILE_LOCK, GATE_KEY):
            if not waited:
                self.say("이미 돌던 작업(워커 · 정해진 시각 작업 · 팩 설치)이 끝나기를 기다립니다")
            waited = True
            await asyncio.sleep(WAIT_S)

    async def server(self, model: Model, which: str) -> Server:
        """이 명령의 설정과 임베딩 서버가 모두 `model` 인지 보고 연결을 돌려줌."""
        if not Model.of(self.cfg).is_same(model) or self.cfg.embed_max_tokens != model.max_tokens:
            raise SwapRefused(f"EMBED_REFERENCE_PATH · EMBED_TOKENIZER_SHA256 · EMBED_MAX_TOKENS 가 {which} 모델({model.name})의 것이 아닙니다")
        try:
            _, client = embed_client(self.cfg)
        except (OSError, ValueError) as e:
            raise SwapRefused(str(e)) from None
        server = Server(client, load_reference(self.cfg.embed_reference_path), self.cfg)
        await server.check()
        return server


async def begin(desk: Desk, new_model: NewModel, *, channel_off: bool) -> None:
    desk.require(None, "closed", "preparing")
    if not channel_off:
        raise SwapRefused(CHANNEL)
    await check_database(desk.conn)
    new, reference, tokenizer = new_model.load()
    refuse_same_or_wrong(load_reference(desk.cfg.embed_reference_path), reference)
    old = desk.record.stored_model if desk.record else Model.of(desk.cfg)
    await desk.server(old, "지금")
    try:
        await asyncio.to_thread(desk.store.check)
    except RuntimeError as e:  # 폴더의 표시 파일 · 하드 링크
        raise SwapRefused(str(e)) from None
    swap_id = desk.record.swap_id if desk.status == "preparing" else f"{datetime.now(KST):%Y%m%d%H%M%S}"
    await desk.save(SwapRecord(swap_id, "preparing", old, new))
    await desk.close_gate()
    try:
        await refuse_unfinished_pack(desk.conn)
        await refuse_too_long(desk.conn, tokenizer, old, new)
    except SwapRefused:
        await desk.save(replace(desk.record, status="closed"))  # 아무것도 바꾸지 않았으므로 적재를 다시 엶
        raise
    taken_at, files = await take_backup(desk.conn, desk.store, swap_id)
    await desk.save(replace(desk.record, status="backed_up", taken_at=taken_at.isoformat(), files=files))
    desk.say(f"교체 {swap_id}: 벡터 {sum(f['rows'] for f in files.values())}개를 떠 두고 되읽어 확인했습니다")
    desk.say(f"{_until(desk.record):%Y-%m-%d %H:%M} 까지 되돌릴 수 있습니다. {await _who_deletes(desk)}")


def _until(record: SwapRecord) -> datetime:
    return datetime.fromisoformat(record.taken_at).astimezone(KST) + KEEP


async def _who_deletes(desk: Desk) -> str:
    if await asyncio.to_thread(desk.store.expires):
        return "그 뒤에는 저장소가 백업을 지웁니다"
    return "이 저장소는 백업을 저절로 지우지 않으므로 그 뒤에 `cleanup` 을 꼭 부르세요"


async def reembed(desk: Desk) -> None:
    desk.require("backed_up", "reembedding")
    server = await desk.server(desk.record.new, "새")
    if desk.status == "backed_up":
        await desk.save(desk.record.from_start("reembedding"))
    await desk.close_gate()
    desk.record = await Rewriter(desk.conn, server, desk.say).run(desk.record)
    await desk.save(replace(desk.record, status="reembedded"))
    desk.say(f"조각 {desk.record.rewritten}개를 새 모델로 다시 임베딩했습니다")


async def _check_done(desk: Desk, server: Server, backups: dict | None = None) -> None:
    """덜 됐으면 처음부터 다시 쓰게 되돌려 둠: 어느 판이 틀렸는지 알 수 없음."""
    if why := await why_not_done(desk.conn, server, desk.record, backups):
        again = "reembedding" if desk.status == "reembedded" else desk.status
        await desk.save(desk.record.from_start(again))
        raise SwapRefused(f"{why}. 처음부터 다시 써야 합니다")


async def finish(desk: Desk) -> None:
    desk.require("reembedded")
    server = await desk.server(desk.record.new, "새")
    await desk.close_gate()
    await _check_done(desk, server)
    await desk.save(replace(desk.record, status="finished", current=NEW, finished_at=datetime.now(KST).isoformat()))
    desk.say(AFTER.format(name=desk.record.new.name))
    desk.say(f"{_until(desk.record):%Y-%m-%d %H:%M} 까지 되돌릴 수 있습니다. 그때까지 옛 모델({desk.record.old.name})의 파일을 서버에서 지우지 마세요")


async def restore(desk: Desk, *, channel_off: bool, recompute: bool) -> None:
    desk.require("preparing", "backed_up", "reembedding", "reembedded", "finished", "restoring")
    if desk.status in ("preparing", "backed_up"):  # 벡터를 아직 하나도 고치지 않음
        await desk.save(replace(desk.record, status="restored"))
        desk.say("바꾼 벡터가 없어 그대로 그만둡니다. 서버를 옛 모델로 두고 벡터 채널을 켜세요")
        return
    if not channel_off:
        raise SwapRefused(CHANNEL)
    with work_folder() as folder:
        backups = None if recompute else await _backups(desk, folder)  # 백업을 쓸 수 있는 것을 본 뒤에만 적재를 멈춤
        if desk.status != "restoring":
            await desk.save(desk.record.from_start("restoring"))
        await desk.close_gate()
        server = await desk.server(desk.record.old, "옛")
        desk.record = await Rewriter(desk.conn, server, desk.say, backups).run(desk.record)
        await _check_done(desk, server, backups)
    await desk.save(replace(desk.record, status="restored", current=OLD))
    desk.say(AFTER.format(name=desk.record.old.name))


async def _backups(desk: Desk, folder) -> dict:
    try:
        return await fetch_all(desk.store, desk.record, folder)
    except SwapRefused as e:
        raise SwapRefused(f"{e}. 백업 없이 옛 모델로 모두 다시 계산하려면 --recompute 를 붙이세요") from None


async def cleanup(desk: Desk) -> None:
    desk.require("finished", "restored")
    if desk.status == "finished" and datetime.now(KST) < _until(desk.record):
        raise SwapRefused(f"{_until(desk.record):%Y-%m-%d %H:%M} 까지는 되돌릴 수 있게 백업을 둡니다")
    deleted = await asyncio.to_thread(desk.store.delete, desk.record.swap_id)
    await desk.save(replace(desk.record, status="closed"))
    desk.say(f"백업 파일 {deleted}개를 지웠습니다")

"""두 작업이 운영 표에 쓰는 DB 연결(계정 `rag_ops_writer`). 접속은 환경 변수 `PG*` 로: 주소에 끼우면 비밀번호의 특수문자가 깨지고 오류 글에 찍힘."""
import asyncio
import json
import logging
import threading
import uuid
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)
RELOAD_S = 10
TIMEOUT_S = 10
DEFAULTS = json.loads((Path(__file__).parent / "defaults.json").read_text(encoding="utf-8"))  # 회사가 저장하지 않았을 때
INCIDENT_IDS = uuid.UUID("6f6d2f5e-0000-4000-8000-6c696e656167")
SETTINGS_SQL = "SELECT setting_key, setting_value FROM public.fn_stream_settings()"
INCIDENT_SQL = """
INSERT INTO public.ops_debug_incident (incident_id, rule_name, severity, trace_id, doc_id, intake_id, job_id, detail_json)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING
"""
INDEX_COLUMNS = ("current_version_id", "latest_intake_id", "latest_job_id", "origin_type", "latest_stage", "latest_outcome", "latest_code",
                 "archive_pinned", "last_trace_id", "updated_at")
INDEX_SQL = f"""
INSERT INTO public.doc_lineage_index (doc_id, doc_lineage_key, {', '.join(INDEX_COLUMNS)})
VALUES ($1, $1, $2::text::uuid, $3::text::uuid, $4::text::uuid, $5, $6, $7, $8, $9, $10, $11::text::timestamptz)
ON CONFLICT (doc_id) DO UPDATE SET {', '.join(f'{name} = excluded.{name}' for name in INDEX_COLUMNS)}
"""


async def read_settings(conn) -> dict:
    return DEFAULTS | {row["setting_key"]: json.loads(row["setting_value"]) for row in await conn.fetch(SETTINGS_SQL)}


async def _check() -> None:
    conn = await asyncpg.connect(timeout=TIMEOUT_S)
    try:
        await read_settings(conn)
    finally:
        await conn.close()


def check() -> None:
    """작업을 올리기 전에 접속과 권한을 봄. 작업 안의 연결은 첫 줄이 올 때에야 열려 틀린 비밀번호를 늦게 앎."""
    asyncio.run(_check())


class OpsDb:
    """PyFlink 의 함수는 동기라 연결은 따로 도는 이벤트 루프에 둠. 쓰지 못하면 오류가 올라가 작업이 체크포인트부터 다시 함."""

    def __init__(self):
        self._conn, self._lock, self._following = None, asyncio.Lock(), None
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def _call(self, act):
        return asyncio.run_coroutine_threadsafe(self._with(act), self._loop).result(3 * TIMEOUT_S)

    async def _with(self, act):
        async with self._lock:
            if self._conn is None or self._conn.is_closed():
                self._conn = await asyncpg.connect(timeout=TIMEOUT_S, command_timeout=TIMEOUT_S)
            return await act(self._conn)

    def follow_settings(self) -> None:
        """`settings` 에 회사 설정을 두고 주기로 다시 읽음."""
        self.settings = self._call(read_settings)
        self._following = asyncio.run_coroutine_threadsafe(self._reload(), self._loop)

    async def _reload(self) -> None:
        while True:
            await asyncio.sleep(RELOAD_S)
            try:
                self.settings = await self._with(read_settings)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as e:  # 앞에서 읽은 값을 그대로 씀
                log.warning("설정을 다시 읽지 못함", extra={"event": "stream.settings_stale", "code": type(e).__name__})

    def report(self, rule: str, severity: str, trigger: str, facts: dict, detail: dict) -> None:
        """이상 한 건. 규칙과 방아쇠로 번호를 만들어, 작업이 다시 떠도 한 줄."""
        row = (uuid.uuid5(INCIDENT_IDS, f"{rule}:{trigger}"), rule, severity, facts.get("trace_id"), facts.get("doc_id"),
               facts.get("intake_id"), facts.get("job_id"), json.dumps(detail))
        self._call(lambda conn: conn.execute(INCIDENT_SQL, *row))

    def save_state(self, doc_id: str, state: dict) -> None:
        """문서의 지금 상태 한 줄(`doc_state.row`)."""
        self._call(lambda conn: conn.execute(INDEX_SQL, doc_id, *(state[name] for name in INDEX_COLUMNS)))

    async def _close(self) -> None:
        async with self._lock:
            if self._conn is not None and not self._conn.is_closed():
                await self._conn.close()
            self._conn = None

    def close(self) -> None:
        if self._following:
            self._following.cancel()
        try:
            if self._conn is not None:
                asyncio.run_coroutine_threadsafe(self._close(), self._loop).result(TIMEOUT_S)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)

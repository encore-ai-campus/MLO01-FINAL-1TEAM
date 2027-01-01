"""이 앱이 기대는 서버의 상태(`rag_shared/server_state.py`)에 무엇을 넣고, 누가 읽는지."""
from rag_api.settings.pipe_sync import PipeSyncClient
from rag_api.shared.config import Config
from rag_shared.database_gate import DB, DatabaseCheck
from rag_shared.engine_health import EMBEDDING, LLM, TEXT_READING, Engines
from rag_shared.server_state import Probe, ServerStates
from rag_shared.text_reading.settings import TextReadingSettings

PIPE = "pipe"


def app_states(cfg: Config, reading: TextReadingSettings, pipe_sync: PipeSyncClient | None) -> ServerStates:
    states, engines = ServerStates(), Engines()
    states.add(DB, DatabaseCheck(cfg.database_url, {"timezone": "Asia/Seoul"}).probe)
    if cfg.vector_channel_enabled:
        states.add(EMBEDDING, *engines.probes(cfg.embed_health))
    if cfg.llm_health:
        states.add(LLM, *engines.probes(cfg.llm_health))
    if reading.text_reading_origin:
        ca_file = "" if reading.is_local_http else reading.text_reading_ca_file
        states.add(TEXT_READING, *engines.probes(reading.health, ca_file=ca_file))
    if pipe_sync is not None:
        states.add(PIPE, Probe(pipe_sync.ask))
    return states


def hand_over(state) -> None:
    """서버를 부르는 자리마다 그 서버의 상태를. 묻지 않는 서버는 None 이라 늘 부름."""
    states: ServerStates = state.servers
    state.engine.server = states.get(EMBEDDING)
    for client, name in ((state.llm, LLM), (state.text_reader, TEXT_READING), (state.pipe_sync_client, PIPE)):
        if client is not None and name in states:
            client.server = states[name]

"""팩의 종류가 정하는 것(`Kind`)과 설치 한 번이 들고 다니는 것(`Run`). 넣는 흐름은 `pack_store`, 종류마다의 내용은 `pack_knowledge` · `pack_law`."""
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rag_pipeline.graph_sync import GraphSync
from rag_pipeline.pack_model import Pack


@dataclass(frozen=True)
class Run:
    conn: Any
    pack: Pack
    state: dict  # `pipeline_checkpoint` 에 적는 값
    required: Sequence[dict]  # 먼저 설치한 팩이 `pipeline_checkpoint` 에 남긴 값
    graph_sync: GraphSync


@dataclass(frozen=True)
class Kind:
    """한 종류의 팩을 넣는 법. 단위 하나가 트랜잭션 하나이고 차례는 `units` 가 정함."""
    units: Callable[[Pack], dict[str, Any]]  # 단위의 이름 → 그 단위의 내용
    privileges: Callable[[Pack], Mapping[tuple[str, str], tuple[str, ...]]]
    check: Callable[[Run], Awaitable[set[str]]]  # 쓰기 전에 충돌을 모두 보고, 새로 넣을 단위의 이름을 돌려줌
    texts: Callable[[Pack, Any], list[str]]  # 그 단위의 임베딩 입력 글
    write: Callable[[Run, Any, Sequence], Awaitable[int]]  # (실행, 내용, 글마다의 벡터) → 넣은 줄 수. 트랜잭션 안에서 부름

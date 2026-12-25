"""팩 파일의 공통 모양: `manifest.json`, 읽어 들인 팩, 거절 예외, 줄마다 확인하는 읽기."""
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from rag_pipeline.pack_vectors import VectorInfo

Nonempty = Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]+$")]
Id = Annotated[Nonempty, Field(max_length=64)]
Version = Annotated[Nonempty, Field(max_length=32)]
LongId = Annotated[Nonempty, Field(max_length=128)]
Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class PackRejected(ValueError):
    """팩을 받지 않는 까닭. 글에는 파일 이름 · 번호까지만(팩의 내용은 넣지 않음)."""


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Manifest(Input):
    pack_id: Id
    kind: Literal["knowledge", "law"]
    version: Version
    target_schema: Literal["v2.3"]
    files: dict[str, Sha]
    vectors: VectorInfo | None = None  # 없으면 설치할 때 계산


@dataclass(frozen=True)
class Pack:
    manifest: Manifest
    sha256: str
    concepts: tuple[dict, ...] = ()
    laws: tuple[dict, ...] = ()
    chunks: dict[UUID, list[dict]] | None = None
    vectors: dict[str, bytes] | None = None  # 임베딩 입력 글 → 담아 온 벡터


@dataclass(frozen=True)
class Reader:
    """한 종류의 파일 읽기. `file_sets` 는 받는 파일 이름의 묶음들(벡터 파일은 빼고), `read` 는 (`Pack` 에 넣을 값, 청크 파일 차례의 임베딩 입력 글)."""
    file_sets: tuple[frozenset[str], ...]
    read: Callable[[dict[str, bytes]], tuple[dict, list[str]]]


def unique(pairs):
    pairs = tuple(pairs)
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate object key")
    return obj


def jsonl(raw: bytes, schema: type[Input]) -> list[dict]:
    rows = [schema.model_validate(json.loads(line, object_pairs_hook=unique)).model_dump()
            for line in raw.decode("utf-8").split("\n") if line.strip()]
    if not rows:
        raise ValueError("required JSONL must contain rows")
    return rows

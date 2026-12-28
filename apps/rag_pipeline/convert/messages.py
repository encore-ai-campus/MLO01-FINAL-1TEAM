"""워커와 변환 프로세스가 표준 입출력으로 주고받는 것. 앞에 종류 한 글자와 길이를 적음.

워커 → 프로세스: 파일(`FILE`), 그림에서 읽은 글(`BLOCKS`). 프로세스 → 워커: 읽을 그림(`PICTURE`), 끝난 답(`ANSWER`).
"""
import json
import struct
from collections.abc import Iterable
from dataclasses import asdict

from rag_shared.text_reading import Block, Cell, Table, Text

HEAD = struct.Struct(">cI")
FILE, BLOCKS, PICTURE, ANSWER = b"F", b"B", b"P", b"A"


def dump_blocks(blocks: Iterable[Block]) -> bytes:
    return json.dumps([asdict(block) for block in blocks]).encode()


def load_blocks(data: bytes) -> list[Block]:
    return [Table(**found | {"cells": tuple(Cell(**cell) for cell in found["cells"])}) if "cells" in found else Text(**found) for found in json.loads(data)]

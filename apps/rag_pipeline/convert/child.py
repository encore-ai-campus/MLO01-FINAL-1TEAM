"""변환 프로세스의 안쪽: 상한을 걸고, 표준 입력으로 받은 파일을 바꿔 결과를 JSON 으로 냄(`messages.py`). `process.py` 가 띄움.

스캔한 쪽은 그림을 워커에 내보내고 읽은 글을 받아 이어 감. 기다리는 동안은 CPU 를 쓰지 않아 상한에 들지 않음.
"""
import json
import os
import resource
import sys
import threading
import time
from dataclasses import asdict
from typing import TYPE_CHECKING

from rag_pipeline.convert.errors import OUT_OF_MEMORY, ConvertError, Limits
from rag_pipeline.convert.messages import ANSWER, HEAD, PICTURE, load_blocks
from rag_pipeline.convert.read import run
from rag_shared.text_reading import Block

if TYPE_CHECKING:
    from rag_pipeline.convert.scans import Pictures

PARENT_CHECK_SECONDS = 1.0


def _limit(limits: Limits) -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (limits.timeout_seconds, limits.timeout_seconds + 1))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # 죽을 때 문서의 글이 든 메모리를 파일로 남기지 않게
    if limits.memory_bytes and sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (limits.memory_bytes, limits.memory_bytes))


def _end_with_parent(parent: int) -> None:
    """워커가 강제로 죽으면 따라 끝남. CPU 상한은 기다리기만 하는 프로세스를 끝내지 못함."""
    while os.getppid() == parent:
        time.sleep(PARENT_CHECK_SECONDS)
    os._exit(1)


def _receive() -> bytes:
    _, size = HEAD.unpack(sys.stdin.buffer.read(HEAD.size))
    return sys.stdin.buffer.read(size)


def _send(kind: bytes, data: bytes) -> None:
    sys.stdout.buffer.write(HEAD.pack(kind, len(data)) + data)
    sys.stdout.buffer.flush()


def _read_picture(image: bytes) -> list[Block]:
    _send(PICTURE, image)
    return load_blocks(_receive())


def _pictures(max_pages: int) -> "Pictures | None":
    if not max_pages:
        return None
    from rag_pipeline.convert.scans import Pictures  # Word · 한글에는 PDF 도구를 올리지 않음
    return Pictures(max_pages, _read_picture)


def _answer(kind: str, limits: Limits, scan_pages: int) -> bytes:
    try:
        done = run(_receive(), kind, limits, _pictures(scan_pages))
        return json.dumps(asdict(done)).encode()
    except ConvertError as e:
        code = e.code
    except MemoryError:
        os._exit(OUT_OF_MEMORY)  # 답을 만들 메모리도 없을 수 있음
    except Exception:  # noqa: BLE001  예외의 글에 문서의 글이 섞일 수 있어 까닭을 남기지 않음
        code = ConvertError("FAILED").code
    return json.dumps({"code": code}).encode()


def main() -> None:
    parent, kind, scan_pages, *numbers = json.loads(sys.argv[1])
    limits = Limits(*numbers)
    _limit(limits)
    threading.Thread(target=_end_with_parent, args=(parent,), daemon=True).start()
    _send(ANSWER, _answer(kind, limits, scan_pages))

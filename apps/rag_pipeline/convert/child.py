"""변환 프로세스의 안쪽: 상한을 걸고, 표준 입력으로 받은 파일을 바꿔 결과를 JSON 한 줄로 냄. `process.py` 가 띄움."""
import json
import os
import resource
import sys
import threading
import time

from rag_pipeline.convert.errors import OUT_OF_MEMORY, ConvertError, Limits
from rag_pipeline.convert.read import run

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


def _answer(kind: str, limits: Limits) -> bytes:
    try:
        done = run(sys.stdin.buffer.read(), kind, limits)
        return json.dumps({"markdown": done.markdown, "warnings": done.warnings}).encode()
    except ConvertError as e:
        code = e.code
    except MemoryError:
        os._exit(OUT_OF_MEMORY)  # 답을 만들 메모리도 없을 수 있음
    except Exception:  # noqa: BLE001  예외의 글에 문서의 글이 섞일 수 있어 까닭을 남기지 않음
        code = ConvertError("FAILED").code
    return json.dumps({"code": code}).encode()


def main() -> None:
    parent, kind, *numbers = json.loads(sys.argv[1])
    limits = Limits(*numbers)
    _limit(limits)
    threading.Thread(target=_end_with_parent, args=(parent,), daemon=True).start()
    sys.stdout.buffer.write(_answer(kind, limits))

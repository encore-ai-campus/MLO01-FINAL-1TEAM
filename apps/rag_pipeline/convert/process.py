"""파일 하나를 별도 프로세스에서 바꿈. 다음 단계(워커)가 부르는 자리.

    done = await convert(data, "docx", Limits(max_pages=300, timeout_seconds=60))   # Converted(markdown, warnings)
    실패는 ConvertError.code — `DATA:CONVERT_*`. 다시 해도 같으므로 재시도하지 않음
"""
import asyncio
import json
import os
import signal
import sys
from pathlib import Path

from rag_pipeline.convert.errors import FAILURES, FORMATS, OUT_OF_MEMORY, Converted, ConvertError, Limits

_APPS = str(Path(__file__).resolve().parents[2])
# `-I` 는 환경 변수와 지금 폴더의 모듈을 읽지 않음. 앱의 자리만 직접 알려 줌
_START = f"import sys; sys.path.insert(0, {_APPS!r}); from rag_pipeline.convert.child import main; main()"
# DB 비밀번호 같은 워커의 환경을 넘기지 않음. 할당기가 스레드마다 주소 공간 64MB 를 잡으면 메모리 상한의 결과가 들쭉날쭉함
_ENV = {"LANG": "C.UTF-8", "PATH": os.defpath, "MALLOC_ARENA_MAX": "1"}
_ENDED = {-signal.SIGXCPU: "TIMEOUT", OUT_OF_MEMORY: "TOO_LARGE", -signal.SIGKILL: "TOO_LARGE"}  # SIGKILL 은 메모리가 모자라 운영체제가 끝낸 것


async def convert(data: bytes, kind: str, limits: Limits) -> Converted:
    if kind not in FORMATS:
        raise ConvertError("FORMAT_MISMATCH")
    arguments = json.dumps([os.getpid(), kind, limits.max_pages, limits.timeout_seconds, limits.max_xml_bytes, limits.memory_bytes])
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _START, arguments, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=_ENV, cwd="/")  # 표준 오류에는 문서의 글이 섞일 수 있음
    try:
        async with asyncio.timeout(limits.timeout_seconds):
            answer, _ = await child.communicate(data)
    except TimeoutError:
        raise ConvertError("TIMEOUT") from None
    finally:  # 시간 초과 · 취소
        if child.returncode is None:
            child.kill()
            await child.wait()
    return _result(child.returncode, answer)


def _result(returncode: int, answer: bytes) -> Converted:
    if returncode != 0:
        raise ConvertError(_ENDED.get(returncode, "FAILED"))
    found = json.loads(answer)
    if (code := found.get("code")) is not None:
        raise ConvertError(code.removeprefix("DATA:CONVERT_") if code in FAILURES else "FAILED")
    return Converted(**(found | {"warnings": tuple(found["warnings"])}))

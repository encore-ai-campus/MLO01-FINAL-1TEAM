"""별도 프로세스: 상한, 실패 코드, 새지 않는 글, 부모가 죽은 뒤, 실패한 뒤의 다음 파일."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from convert_files import docx, hwpx, lines, packed, pdf

from rag_pipeline.convert import process
from rag_pipeline.convert.errors import ConvertError, Limits

LIMITS = Limits(max_pages=5, timeout_seconds=30)
GOOD = docx("제1조(목적) 이 규정은")
APPS = str(Path(__file__).parents[2] / "apps")


def convert(data, kind, limits=LIMITS):
    return asyncio.run(process.convert(data, kind, limits))


def failure(data, kind, limits=LIMITS):
    with pytest.raises(ConvertError) as e:
        convert(data, kind, limits)
    return e.value.code


def test_every_format_comes_back_the_same_way():
    for data, kind in ((GOOD, "docx"), (hwpx("제1조(목적) 이 규정은"), "hwpx"), (pdf(lines("제1조(목적) 이 규정은")), "pdf")):
        assert convert(data, kind).markdown == "### 제1조(목적)\n\n이 규정은\n"
    assert convert(docx("가", header1="<w:p><w:r><w:t>머리</w:t></w:r></w:p>"), "docx").warnings == ("WARN:CONVERT_HEADER_FOOTER:1",)
    done = convert(docx("가", header1="<w:p><w:r><w:t>머리</w:t></w:r><w:r><w:drawing><pic:pic/></w:drawing></w:r></w:p>"), "docx")
    assert (done.left_out, done.is_unread) == ("머리", True)


@pytest.mark.parametrize("data, kind, code", [
    (b"PK\x03\x04", "docx", "BROKEN"), (GOOD, "hwpx", "FORMAT_MISMATCH"), (GOOD, "md", "FORMAT_MISMATCH"),
    (packed({"word/document.xml": '<!DOCTYPE d [<!ENTITY m "12만원">]><d>&m;</d>'}), "docx", "UNSAFE_XML"),
    (docx("<w:p><w:ins><w:r><w:t>가</w:t></w:r></w:ins></w:p>"), "docx", "TRACKED_CHANGES"),
    (docx("가", newThing="<w:t>나</w:t>"), "docx", "TEXT_LOST"),
    (pdf(("", (595, 842), [])), "pdf", "SCANNED"), (pdf(*[lines("가")] * 6), "pdf", "TOO_MANY_PAGES")])
def test_a_bad_file_fails_with_its_code_and_the_next_one_works(data, kind, code):
    assert failure(data, kind) == f"DATA:CONVERT_{code}"
    assert convert(GOOD, "docx").markdown


def test_size_limit_reaches_the_child():
    assert failure(docx("가" * 5000), "docx", Limits(5, 30, max_xml_bytes=1000)) == "DATA:CONVERT_TOO_LARGE"


def child_that(monkeypatch, body):
    """변환 대신 `body` 를 도는 자식."""
    code = (f"import sys; sys.path.insert(0, {APPS!r}); from rag_pipeline.convert import child\ndef run(*_):\n    {body}\nchild.run = run; child.main()")
    monkeypatch.setattr(process, "_START", code)


def test_a_file_that_never_ends_is_stopped(monkeypatch):
    for body in ("import time; time.sleep(60)", "while True: pass"):
        child_that(monkeypatch, body)
        started = time.monotonic()
        assert failure(GOOD, "docx", Limits(5, 1)) == "DATA:CONVERT_TIMEOUT"
        assert time.monotonic() - started < 5
        monkeypatch.undo()
        assert convert(GOOD, "docx").markdown


def limits_in_the_child(monkeypatch, name):
    child_that(monkeypatch, f"import resource; from rag_pipeline.convert.errors import Converted; return Converted(str(resource.getrlimit(resource.{name})), ())")
    return convert(GOOD, "docx", Limits(5, 30, memory_bytes=700 << 20)).markdown


def test_the_child_runs_under_a_processor_limit(monkeypatch):
    assert limits_in_the_child(monkeypatch, "RLIMIT_CPU") == "(30, 31)"
    assert limits_in_the_child(monkeypatch, "RLIMIT_CORE") == "(0, 0)"


@pytest.mark.skipif(sys.platform != "linux", reason="macOS 는 메모리 상한을 받지 않음")
def test_the_child_runs_under_a_memory_limit(monkeypatch):
    assert limits_in_the_child(monkeypatch, "RLIMIT_AS") == str((700 << 20, 700 << 20))


def test_running_out_of_memory_and_crashes_have_codes(monkeypatch):
    for body, code in (("raise MemoryError", "TOO_LARGE"), ("import os; os.kill(os.getpid(), 9)", "TOO_LARGE"), ("raise RecursionError", "FAILED"), ("import os; os._exit(3)", "FAILED")):
        child_that(monkeypatch, body)
        assert failure(GOOD, "docx") == f"DATA:CONVERT_{code}"


def test_running_out_of_memory_while_answering_has_a_code(monkeypatch):
    child_that(monkeypatch, "import json; from rag_pipeline.convert.errors import Converted; json.dumps = lambda *_: (_ for _ in ()).throw(MemoryError()); return Converted('가', ())")
    assert failure(GOOD, "docx") == "DATA:CONVERT_TOO_LARGE"


def test_the_child_gets_only_the_environment_it_needs(monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "x")
    child_that(monkeypatch, "import os; from rag_pipeline.convert.errors import Converted; return Converted(' '.join(sorted(os.environ)) + os.environ['MALLOC_ARENA_MAX'], ())")
    found = convert(GOOD, "docx").markdown
    assert "DB_PASSWORD" not in found and "MALLOC_ARENA_MAX" in found and found.endswith("1")


def test_document_text_does_not_leak_through_errors(monkeypatch, capfd):
    child_that(monkeypatch, "import sys, logging; print('홍길동 900101', file=sys.stderr); logging.warning('홍길동'); raise ValueError('홍길동 900101')")
    with pytest.raises(ConvertError) as e:
        convert(GOOD, "docx")
    assert e.value.args == ("DATA:CONVERT_FAILED",) and e.value.__cause__ is None
    assert "".join(capfd.readouterr()) == ""


def test_an_unknown_code_from_the_child_is_not_passed_on():
    with pytest.raises(ConvertError, match="DATA:CONVERT_FAILED"):
        process._result(0, json.dumps({"code": "홍길동"}).encode())


def test_the_child_does_not_get_the_worker_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    child_that(monkeypatch, "import os; from rag_pipeline.convert.errors import Converted; return Converted(','.join(os.environ), ())")
    assert "DATABASE_URL" not in convert(GOOD, "docx").markdown


def test_cancelling_the_caller_stops_the_child(monkeypatch, tmp_path):
    child_that(monkeypatch, f"import os, time; open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid())); time.sleep(60)")

    async def cancelled():
        task = asyncio.create_task(process.convert(GOOD, "docx", LIMITS))
        await asyncio.to_thread(wait_for, lambda: pid_in(tmp_path))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancelled())
    assert not alive(pid_in(tmp_path))


def test_no_child_is_left_when_the_parent_is_killed(tmp_path):
    body = f"import os, time; open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    start = f"import sys; sys.path.insert(0, {APPS!r}); from rag_pipeline.convert import child\ndef run(*_):\n    {body}\nchild.run = run; child.main()"
    parent = subprocess.Popen([sys.executable, "-c", f"import asyncio, sys; sys.path.insert(0, {APPS!r}); from rag_pipeline.convert import process\n"
                               f"process._START = {start!r}\nfrom rag_pipeline.convert.errors import Limits\nasyncio.run(process.convert(b'x', 'docx', Limits(5, 50)))"])
    wait_for(lambda: pid_in(tmp_path))
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    wait_for(lambda: not alive(pid_in(tmp_path)))


def pid_in(folder):
    file = folder / "pid"
    return int(file.read_text() or 0) if file.exists() else 0


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = Path(f"/proc/{pid}/stat")  # 컨테이너에는 끝난 프로세스를 거둬 줄 1번 프로세스가 없을 수 있음(Z)
    return not (state.exists() and state.read_text().rsplit(")", 1)[-1].split()[0] == "Z")


def wait_for(done, seconds=10):
    until = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < until, "기다린 일이 일어나지 않음"
        time.sleep(0.05)


def test_convert_turn_give_resets_held_and_suppresses_disconnect():
    import asyncpg
    from rag_pipeline.convert_step import ConvertTurn

    class BrokenConn:
        def is_closed(self):
            return False

        async def execute(self, *args):
            raise asyncpg.PostgresConnectionError("lost")

    turn = ConvertTurn(BrokenConn(), held=True)
    asyncio.run(turn.give())
    assert turn.held is False


def test_reading_slot_wait_does_not_consume_scan_timeout():
    from contextlib import asynccontextmanager
    from test_convert_scans import SCAN, at

    class SlowSlotReader:
        def __init__(self):
            self.seen = 0

        @asynccontextmanager
        async def slot(self):
            await asyncio.sleep(0.6)
            yield

        async def read(self, picture):
            self.seen += 1
            await asyncio.sleep(0.1)
            return [at(100, "본문이다.")]

    reader = SlowSlotReader()
    reading = process.Reading(reader, max_pages=5, timeout_seconds=1)
    done = asyncio.run(process.convert(pdf(SCAN, SCAN), "pdf", LIMITS, reading))
    assert reader.seen == 2 and "본문이다." in done.markdown

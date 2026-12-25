"""작업 명령의 로그를 그 시험의 화면에서 읽게 함."""
import logging

import pytest

from rag_shared.logs import JsonFormatter


def _detach() -> None:
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h.formatter, JsonFormatter)]:
        root.removeHandler(handler)


@pytest.fixture
def job_logs():
    """`logs.setup` 은 프로세스에서 처음 부른 때의 표준 출력에 한 번만 붙음: 떼지 않으면 둘째 시험부터 로그가 `capsys` 에 없음."""
    _detach()
    yield
    _detach()

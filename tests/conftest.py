"""모든 시험 공통: 이 컴퓨터에 떠 있을 수 있는 실제 서버(설정의 기본 주소)와 이 컴퓨터 밖의 주소에 닿지 않게 막음.
시험이 띄운 하위 프로세스에는 걸리지 않으므로, 그런 시험은 환경 변수로 닫힌 주소(`http://127.0.0.1:1/v1`)를 줌."""
import ipaddress
import os
import sys
import traceback
from pathlib import Path

import pytest
import yaml

from rag_shared.rate_settings import DEFAULT_PATH

REAL_SERVERS = {11434: "Ollama", 5432: "운영 PostgreSQL"}
ROOT = str(Path(__file__).parents[1])
_refused: list[str] = []
# 열쇠가 환경에 없으면 boto3 가 EC2 의 열쇠 주소(169.254.169.254)에 물음: 셸에 AWS 열쇠가 있느냐에 따라 시험의 결과가 달라지지 않게
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"


def _is_outside(host) -> bool:
    """이 컴퓨터 밖의 이름이나 주소."""
    name = os.fsdecode(host or "localhost").partition("%")[0]
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name != "localhost" and not name.endswith(".invalid")  # 어디에도 없다고 정해진 이름(RFC 6761)
    return not (address.is_loopback or address.is_unspecified)


def _forbidden(event, args) -> str | None:
    if event == "socket.getaddrinfo":  # 이름을 찾는 물음도 밖으로 나감
        return f"밖의 주소({args[0]})" if _is_outside(args[0]) else None
    address = args[1]
    if not isinstance(address, tuple):  # 유닉스 소켓: asyncpg 는 호스트가 없는 주소를 `/tmp/.s.PGSQL.5432` 로 먼저 붙음
        return f"실제 서버({REAL_SERVERS[5432]}, {address})" if os.fsdecode(address).endswith(".s.PGSQL.5432") else None
    if _is_outside(address[0]):
        return f"밖의 주소({address})"
    return f"실제 서버({REAL_SERVERS[address[1]]}, {address})" if address[1] in REAL_SERVERS else None


def _refuse_real_servers(event, args):
    """파이썬 소켓의 connect · connect_ex 가 모두 지나는 감사 이벤트와 이름 찾기. asyncio · httpx · asyncpg · boto3 도 여기를 지남."""
    if event not in ("socket.connect", "socket.getaddrinfo") or (what := _forbidden(event, args)) is None:
        return
    ours = [f"{f.filename.removeprefix(ROOT + os.sep)}:{f.lineno} {f.name}" for f in traceback.extract_stack()[:-1]
            if f.filename.startswith(ROOT + os.sep)]
    _refused.append(f"시험이 {what}에 붙으려 함: {os.environ.get('PYTEST_CURRENT_TEST', '시험 밖')}"
                    f" ← {' ← '.join(reversed(ours[-8:]))}")
    pytest.fail(_refused[-1])  # Exception 이 아니라서 앱의 `except Exception` 이 삼키지 못함


sys.addaudithook(_refuse_real_servers)


@pytest.fixture(scope="session", autouse=True)
def _rate_limits_off(tmp_path_factory):
    """앱을 띄우는 시험이 호출 한도의 열쇠 없이 돌고 한도에 막히지 않게, 회사가 끄는 방법 그대로(api_limits.md) 끈 파일을 넘김.
    한도를 보는 시험은 제 파일을 줌."""
    data = yaml.safe_load(DEFAULT_PATH.read_bytes())
    data["version"] += 1
    data["rate"]["enabled"] = False
    path = tmp_path_factory.mktemp("limits") / "off.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("RAG_API_LIMITS_FILE", str(path))
        env.delenv("RAG_RATE_LIMIT_KEY", raising=False)
        yield


@pytest.fixture(autouse=True)
def refused_connections():
    """스레드나 배경 작업에서 막혀 예외가 묻힌 것도 그 시험의 실패로 만듦."""
    yield _refused
    found = _refused.copy()
    _refused.clear()
    if found:
        pytest.fail("\n".join(found))

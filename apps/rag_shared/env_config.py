"""환경 변수로 받는 설정의 공용 도구: 글을 필드의 형으로 읽기, 수와 주소의 검사."""
import ipaddress
from collections.abc import Mapping
from dataclasses import fields
from typing import Any, get_type_hints
from urllib.parse import urlsplit


def check_counts(config, names: tuple[str, ...]) -> None:
    for name in names:
        val = getattr(config, name)
        if isinstance(val, bool) or val < 1:
            raise ValueError(f"{name.upper()}: 1 이상이어야 합니다 ({val})")


def env_values(cls, env: Mapping[str, str]) -> dict[str, Any]:
    """설정 클래스의 필드 가운데 환경 변수가 있는 것."""
    types = get_type_hints(cls)  # f.type 는 문자열일 수도 있어 실제 형으로 받음
    return {f.name: _parse(f.name.upper(), raw, types[f.name]) for f in fields(cls) if (raw := env.get(f.name.upper())) is not None}


def _parse(name: str, raw: str, typ: type):
    if typ is bool:
        if raw.lower() not in ("true", "false"):
            raise ValueError(f"{name}: true 또는 false 여야 합니다 ({raw!r})")
        return raw.lower() == "true"
    return typ(raw)


def origin(url: str, *, env_name: str = "LLM_BASE_URL") -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None
                and parsed.password is None and not parsed.query and not parsed.fragment
                and not any(c.isspace() or ord(c) < 32 or c == "\\" for c in url)):
            port = parsed.port
            if port != 0:
                return parsed.scheme, parsed.hostname, port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        pass
    raise ValueError(f"{env_name} must be an HTTP(S) URL without credentials, query or fragment")


def health_urls(listed: str, default: str, *, env_name: str) -> tuple[str, ...]:
    """쉼표로 이은 상태 주소. 비우면 모델 주소에서 만든 `default`(검사는 그 주소의 변수가 함)."""
    if not listed.strip():
        return (default,)
    urls = tuple(url.strip() for url in listed.split(","))
    for url in urls:
        origin(url, env_name=env_name)
    return urls


def is_loopback(destination: tuple[str, str, int]) -> bool:
    host = destination[1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

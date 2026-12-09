"""내부 서비스 간 검증된 HTTPS 클라이언트(PIPE→APP 인증 조회 · APP→PIPE 설정 동기화 공용)."""
import ssl
from urllib.parse import urlsplit

import httpx


def https_origin(value: str, setting: str) -> str:
    """`https://host[:port]` 형식의 순수 origin 만 허용합니다(경로·쿼리·인증정보·공백·역슬래시 거부)."""
    try:
        url = urlsplit(value)
        url.port
        valid = (
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and url.path in ("", "/")
            and not url.query
            and not url.fragment
            and value.rstrip("/") == f"https://{url.netloc}"
            and not any(char.isspace() or char == "\\" for char in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{setting} must be an HTTPS origin")
    return f"https://{url.netloc}"


def internal_https_client(
    origin_value: str,
    ca_file: str,
    *,
    setting: str,
    timeout: float = 3.0,
) -> httpx.AsyncClient:
    """지정한 내부 CA 파일로 검증하고 리다이렉트·환경 프록시를 끈 HTTPS 클라이언트."""
    origin = https_origin(origin_value, setting)
    return httpx.AsyncClient(
        base_url=origin,
        verify=ssl.create_default_context(cafile=ca_file),
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
    )

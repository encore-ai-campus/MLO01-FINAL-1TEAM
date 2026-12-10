"""내부 서비스 간 검증된 HTTPS 클라이언트(PIPE→APP 인증 조회 · APP→PIPE 설정 동기화 공용)."""
import ssl
from urllib.parse import urlsplit

import httpx

SETTINGS_SYNC_PATH = "/internal/v1/settings/sync"
SETTINGS_SYNC_TOKEN_HEADER = "X-Internal-Sync-Token"


def normalize_internal_token(value: str, setting: str) -> str:
    """내부 동기화 토큰의 앞뒤 공백·개행을 정리하고 출력 가능 ASCII(33..126) 외 문자를 거부합니다.

    예외 메시지에는 토큰 원문을 절대 포함하지 않고 변수명(`setting`)만 남깁니다.
    """
    if not isinstance(value, str):
        raise ValueError(f"{setting} must be a string")
    token = value.strip()
    if token and any(not 33 <= ord(c) <= 126 for c in token):
        raise ValueError(f"{setting} must contain only printable ASCII characters without spaces")
    return token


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

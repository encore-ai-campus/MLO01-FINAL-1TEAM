"""Loopback checks for the real RAG service without test data writes."""
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:8000"
SEARCH = "/api/v1/search/documents"
QA = "/api/v1/qa/answers"
AUTH_LOGIN = "/api/v1/auth/login"
AUTH_ME = "/api/v1/auth/me"


class SmokeCheckError(RuntimeError):
    """A diagnostic built from fixed check names and HTTP status codes."""


def request(path, data=None, *, headers=None):
    payload = json.dumps(data).encode() if data is not None else None
    req = Request(BASE + path, data=payload, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=5) as response:
            body = None if response.status == 204 else json.load(response)
            return response.status, response.headers, body
    except HTTPError as error:
        return error.code, error.headers, None
    except URLError as error:
        raise SmokeCheckError(f"{path}: connection failed ({type(error.reason).__name__})") from None
    except (OSError, ValueError) as error:
        raise SmokeCheckError(f"{path}: response failed ({type(error).__name__})") from None


def verify_search(status, result):
    if status != 200:
        raise SmokeCheckError(f"Search verification failed (HTTP {status}, expected 200)")
    if not isinstance(result, dict) or not isinstance(result.get("total"), int):
        raise SmokeCheckError("Search response is missing an integer total")
    search_state = result.get("status", {})
    if not isinstance(search_state, dict):
        raise SmokeCheckError("Search status verification failed")
    flags = [search_state[key] for key in ("is_fallback", "degraded") if key in search_state]
    if not flags or any(not isinstance(flag, bool) for flag in flags) or flags[0] != flags[-1]:
        raise SmokeCheckError("Search fallback status verification failed")
    if flags[0] and search_state.get("reason_codes") != ["EMBEDDING_UNAVAILABLE"]:
        raise SmokeCheckError("Search reported unexpected fallback")


def verify_unauthenticated(check_name, status, headers):
    if status != 401 or not headers.get("WWW-Authenticate", "").lower().startswith("bearer"):
        raise SmokeCheckError(f"{check_name} verification failed (HTTP {status}, expected 401 with Bearer)")


def smoke():
    status, _, spec = request("/openapi.json")
    if status != 200:
        raise SmokeCheckError(f"OpenAPI verification failed (HTTP {status}, expected 200)")
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict) or not {SEARCH, QA} <= paths.keys():
        raise SmokeCheckError("OpenAPI is missing the search or QA endpoint")
    auth_enabled = AUTH_LOGIN in paths or AUTH_ME in paths
    if auth_enabled and not {AUTH_LOGIN, AUTH_ME} <= paths.keys():
        raise SmokeCheckError("OpenAPI is missing the login or session endpoint")

    status, headers, result = request(SEARCH, {"query": "출장비"})
    if auth_enabled:
        verify_unauthenticated("Anonymous search", status, headers)
        status, headers, _ = request(AUTH_ME)
        verify_unauthenticated("Anonymous session", status, headers)
    else:
        verify_search(status, result)
    status, headers, _ = request(QA, {"question": "출장비 정산 방법"})
    verify_unauthenticated("Anonymous QA", status, headers)


def wait_healthy(check, *, timeout=90):
    """Require two consecutive passes so transient startup success cannot promote an image."""
    end = time.monotonic() + timeout
    successes = 0
    diagnostic = "two consecutive checks did not finish in time"
    while time.monotonic() < end:
        try:
            check()
            successes += 1
            if successes == 2:
                return
        except (RuntimeError, ValueError, TypeError, AttributeError, OSError) as error:
            diagnostic = str(error) if isinstance(error, SmokeCheckError) else type(error).__name__
            successes = 0
        time.sleep(2)
    raise RuntimeError(f"Container or API smoke checks did not stabilize: {diagnostic}")

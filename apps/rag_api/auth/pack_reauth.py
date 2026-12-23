"""Single-use authorization for one pack change on the current LOCAL session."""
import secrets
from time import monotonic

from fastapi import Request, Response

from rag_api.auth.login import COOKIE, digest
from rag_api.auth.routes import same_origin
from rag_api.contracts.packs import PackSwitchRequest
from rag_shared.errors import ApiError


def denied():
    return ApiError(403, "REAUTH_REQUIRED", "관리자 비밀번호를 다시 확인해 주세요.")


class PackGrants:
    """Process-local and fail closed on restart or a different worker."""

    def __init__(self):
        self.pending = {}

    def issue(self, user_id, session, change):
        now = monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now and v[1] != user_id}
        if len(self.pending) >= 1024:
            raise denied()
        ticket = secrets.token_urlsafe(32)
        self.pending[digest(ticket)] = (now + 30, user_id, digest(session), change)
        return ticket

    def consume(self, ticket, user_id, session, change):
        # No await between removal and validation. Even a failed switch needs a fresh grant.
        grant = self.pending.pop(digest(ticket), None)
        if not grant or grant[0] <= monotonic() or grant[1:] != (user_id, digest(session), change):
            raise denied()


async def authorize(request: Request, response: Response, user_id):
    state = request.app.state
    session = request.cookies.get(COOKIE)
    if not session or not hasattr(state, "login_service"):
        raise denied()
    same_origin(request)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise denied()
    # Keep password-bearing bodies out of request validation diagnostics.
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"password", "change"}:
            raise denied()
        password = data["password"]
        if not isinstance(password, str) or not 0 < len(password.encode()) <= 72 or "\x00" in password:
            raise denied()
        change = PackSwitchRequest.model_validate(data["change"])
    except ValueError:
        raise denied() from None
    service = state.login_service
    await service.reauthenticate(user_id, session, password, request.client.host)
    response.headers["Cache-Control"] = "private, no-store"
    return {"grant": state.pack_grants.issue(user_id, session, change)}


async def consume(request: Request, user_id):
    session = request.cookies.get(COOKIE)
    ticket = request.headers.get("X-Pack-Reauth", "")
    state = request.app.state
    if not session or len(ticket) != 43 or not hasattr(state, "pack_grants"):
        raise denied()
    same_origin(request)
    try:
        change = PackSwitchRequest.model_validate(await request.json())
    except ValueError:
        raise denied() from None
    state.pack_grants.consume(ticket, user_id, session, change)

"""요청자 판정 결과와 의존성(인증 컨텍스트, 보안 담당 접점). 서버와 파이프라인 앱이 같이 씁니다(auth.md §1, 인증 경계 1~2절).
앱은 불변 설정 스냅샷(`app.state.settings_snapshot`)을 두고 요청 진입 시 `request.state` 에 고정합니다.
인증 모듈은 `install_auth_resolver` 로 판정을 연결합니다."""
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from inspect import isawaitable, signature
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from pydantic import AfterValidator, AwareDatetime, BaseModel, StringConstraints, TypeAdapter
from starlette.exceptions import HTTPException

from rag_shared.account_state import refuse_closed
from rag_shared.errors import ApiError, CheckFailed


LOCAL_SESSION_COOKIE = "__Host-upmutok_session"


def _not_the_system(role: str) -> str:
    if role == "SYSTEM":  # 시스템 토큰의 이름
        raise ValueError("'SYSTEM' is not a role of an account")
    return role


# 역할의 이름. 회사가 역할을 더하므로 값이 아니라 꼴만 봄. DB 에는 소문자(`account_role.role_id`)
RoleKey = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{1,31}$"), AfterValidator(_not_the_system)]


class AuthContext(BaseModel):
    principal_type: Literal["user", "anonymous", "system"]
    user_id: UUID | None = None          # users.user_id (user 일 때)
    status: Literal["PENDING", "REVISION_REQ", "REJECTED", "ACTIVE"] | None = None  # INACTIVE 는 인증 모듈과 `account_state.refuse_closed` 에서 막힘
    dept_code: str | None = None         # users.dept_code
    extra_depts: list[str] = []          # users.extra_depts (겸직)
    granted_depts: list[str] = []        # 지금 한시로 열린 부서. 인증 모듈이 아니라 `resolve_auth_context` 가 채움. B급까지의 읽기에만 들음(`document_view.Reader.reads`)
    role: RoleKey | None = None
    active_pack: str                     # system_setting('active_packs') 스냅샷에서 읽음
    snapshot_at: datetime                # 판정에 쓴 스냅샷 시각 (감사용)


AuthResolver = Callable[[Request], Awaitable[AuthContext]]
_snapshot_time = TypeAdapter(AwareDatetime)


def unauthenticated() -> ApiError:
    return ApiError(401, "UNAUTHENTICATED", "로그인이 필요하거나 토큰이 만료·위조됐습니다.")


def pin_settings_snapshot(request: Request):
    """요청 진입 시점의 불변 설정 스냅샷을 `request.state` 에 고정합니다(APP · PIPE 공용)."""
    if hasattr(request.state, "settings_snapshot"):
        return request.state.settings_snapshot
    snap = getattr(request.app.state, "settings_snapshot", None)
    if snap is not None:
        request.state.settings_snapshot = snap
        request.state.active_pack = getattr(snap, "active_pack", None)
    return snap


def repin_settings_snapshot(request: Request):
    """열린 스트림(SSE)의 다음 이벤트 전에 앱의 지금 설정 스냅샷으로 다시 고정합니다."""
    for name in ("settings_snapshot", "active_pack"):
        if hasattr(request.state, name):
            delattr(request.state, name)
    return pin_settings_snapshot(request)


def pinned_active_pack(request: Request) -> str | None:
    """요청 진입 시점의 활성 팩을 `request.state` 에 한 번 고정해 전환 순간 503 레이스를 막습니다."""
    if hasattr(request.state, "active_pack"):
        return request.state.active_pack
    snap = pin_settings_snapshot(request)
    pack = getattr(snap, "active_pack", None) if snap is not None else getattr(request.app.state, "active_pack", None)
    request.state.active_pack = pack
    return pack


async def get_auth_context(request: Request) -> AuthContext:
    """FastAPI 의존성. 요청한 사람의 정보. 기본은 늘 비로그인(공개 문서만 보임). 정보가 없을 때 더 많이 보이는 일은 없음.
    ponytail: 인증 모듈이 dependency_overrides 로 바꿔 끼움(인증 경계 2절)."""
    return AuthContext(principal_type="anonymous", active_pack=pinned_active_pack(request), snapshot_at=datetime.now(UTC))


async def current_auth_context(request: Request) -> AuthContext:
    """요청에 연결된 `get_auth_context` 의존성(운영 `install_auth_resolver` 또는 시험 대역)을 다시 불러 지금 계정을 확인합니다."""
    dep = request.app.dependency_overrides.get(get_auth_context, get_auth_context)
    result = dep(request) if signature(dep).parameters else dep()
    return await result if isawaitable(result) else result


async def resolve_auth_context(request: Request, resolver: AuthResolver) -> AuthContext:
    """APP의 현재 활성 팩에 대해 인증 제공자가 반환한 컨텍스트를 검증합니다. 503 은 늘 원인(from)과 함께 올려
    api_error 처리기가 응답과 같은 trace_id 로 로그 한 줄을 남기게 합니다(검사에 막히면 값 없는 고정 문구).
    승인된 사람은 계정의 지금 상태를 DB 에서 다시 읽어, 꺼졌거나 이용 종료일이 지났으면 여기서 막고, 한시로 열린 부서를 채웁니다(`account_state`)."""
    def unavailable() -> ApiError:
        return ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")

    pack = pinned_active_pack(request)
    if not isinstance(pack, str) or not pack.strip():
        raise unavailable() from CheckFailed("활성 팩이 정해지지 않음")

    try:
        pending = resolver(request)
        result = await pending if isawaitable(pending) else None
        if not isinstance(result, AuthContext) or result.model_extra:
            raise unavailable() from CheckFailed("인증 제공자 응답이 AuthContext 가 아니거나 모르는 키가 있음")
        # 기존 모델을 그대로 넘기면 Pydantic이 생성 우회나 대입 이후 값을 다시 검사하지 않습니다.
        ctx = AuthContext.model_validate(vars(result), strict=True, extra="forbid")
        _snapshot_time.validate_python(ctx.snapshot_at, strict=True)
    except Exception as exc:
        # 인증 모듈의 판정(ApiError, HTTPException 4xx)과 위 검사의 503 은 그대로. 그 밖(모양이 틀린 응답, 바깥 의존 장애,
        # detail 글이 응답에 나가면 안 되는 HTTPException 5xx)은 지금 확인하지 못함: 503, 원인은 api_error 처리기가 로그로
        if isinstance(exc, ApiError) or isinstance(exc, HTTPException) and exc.status_code < 500:
            raise
        raise unavailable() from exc

    if ctx.active_pack != pack:
        raise unavailable() from CheckFailed("인증 제공자 응답의 팩이 활성 팩과 다름")
    if ctx.granted_depts:
        raise unavailable() from CheckFailed("서버가 채우는 granted_depts 가 인증 제공자 응답에 있음")
    if ctx.principal_type == "user":
        if ctx.user_id is None or ctx.status is None or (ctx.status == "ACTIVE" and ctx.role is None):
            raise unavailable() from CheckFailed("사용자 응답에 user_id · status · (승인 계정의) role 이 빠짐")
        if ctx.role == "ADMIN" and ctx.extra_depts:  # 겸직 부서의 A급이 열림. 계정 표의 CHECK 가 본체(증분 20261227_03)
            raise unavailable() from CheckFailed("시스템 관리자에게 겸직 부서가 있음")
    elif any(value is not None for value in (ctx.user_id, ctx.status, ctx.role, ctx.dept_code)) or ctx.extra_depts:
        raise unavailable() from CheckFailed("사용자가 아닌 응답에 사용자 값이 있음")
    try:
        granted = await refuse_closed(request, ctx)
    except ApiError:
        raise
    except Exception as exc:  # 계정을 확인하지 못하면 열지 않음
        raise unavailable() from exc
    return ctx.model_copy(update={"granted_depts": granted})


def install_auth_resolver(app: FastAPI, resolver: AuthResolver) -> None:
    """구성 단계에서 공용 의존성에 인증 제공자를 한 번 연결합니다."""
    if get_auth_context in app.dependency_overrides:
        raise RuntimeError("get_auth_context already has an authentication override")

    async def resolve(request: Request) -> AuthContext:
        return await resolve_auth_context(request, resolver)

    app.dependency_overrides[get_auth_context] = resolve


async def require_active(ctx: Annotated[AuthContext, Depends(get_auth_context)]) -> AuthContext:
    """FastAPI 의존성. 승인된 계정(ACTIVE)만 쓰는 기능(AI 답변 등, 약속서 00 2절). 의존성이라 본문 검증(422)보다 먼저
    401·403 을 냄. 막힌 계정은 인증 모듈이 이미 403."""
    if ctx.principal_type != "user":
        raise unauthenticated()
    if ctx.status in ("PENDING", "REVISION_REQ"):
        raise ApiError(403, "ACCOUNT_PENDING", "승인 전 계정입니다.")
    if ctx.status == "REJECTED":
        raise ApiError(403, "ACCOUNT_REJECTED", "가입이 거절된 계정입니다.")
    return ctx

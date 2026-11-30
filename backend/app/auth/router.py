"""Authentication API routes."""

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import (
    AuthResponse,
    LoginRequest,
    MessageResponse,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RegisterRequest,
    SwitchOrgRequest,
    UserResponse,
)
from app.auth.service import AuthService
from app.core.config import Settings, get_settings
from app.core.dependencies import AuthContext, get_auth_context, get_db
from app.core.rate_limit import SlidingWindowRateLimiter

router = APIRouter(prefix="/auth", tags=["auth"])

auth_rate_limiter = SlidingWindowRateLimiter(max_requests=20, window_seconds=60)


def _set_session_cookie(response: Response, raw_token: str, settings: Settings) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.session_absolute_expiry_hours * 3600,
    )


def _clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthResponse:
    client_ip = request.client.host if request.client else "unknown"
    auth_rate_limiter.check(f"register:{client_ip}")

    svc = AuthService(settings)
    user, sess, raw_token = await svc.register(
        db,
        email=payload.email,
        full_name=payload.full_name,
        password=payload.password,
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent"),
    )
    await db.commit()
    _set_session_cookie(response, raw_token, settings)
    return AuthResponse(
        user=UserResponse.model_validate(user),
        active_organization_id=sess.active_organization_id,
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthResponse:
    client_ip = request.client.host if request.client else "unknown"
    auth_rate_limiter.check(f"login:{client_ip}:{payload.email.lower()}")

    svc = AuthService(settings)
    user, sess, raw_token = await svc.login(
        db,
        email=payload.email,
        password=payload.password,
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent"),
    )
    await db.commit()
    _set_session_cookie(response, raw_token, settings)
    return AuthResponse(
        user=UserResponse.model_validate(user),
        active_organization_id=sess.active_organization_id,
    )


@router.post("/logout", response_model=MessageResponse)
async def logout(
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    svc = AuthService(settings)
    await svc.logout(db, auth.session.id)
    await db.commit()
    _clear_session_cookie(response, settings)
    return MessageResponse(message="Logged out successfully.")


@router.post("/logout-all", response_model=MessageResponse)
async def logout_all(
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    svc = AuthService(settings)
    await svc.logout_all(db, auth.user.id)
    await db.commit()
    _clear_session_cookie(response, settings)
    return MessageResponse(message="All sessions revoked.")


@router.get("/me", response_model=AuthResponse)
async def me(auth: AuthContext = Depends(get_auth_context)) -> AuthResponse:
    return AuthResponse(
        user=UserResponse.model_validate(auth.user),
        active_organization_id=auth.session.active_organization_id,
    )


@router.post("/switch-org", response_model=AuthResponse)
async def switch_org(
    payload: SwitchOrgRequest,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthResponse:
    svc = AuthService(settings)
    new_sess, raw_token = await svc.switch_organization(
        db,
        user=auth.user,
        current_session=auth.session,
        target_org_id=payload.organization_id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("User-Agent"),
    )
    await db.commit()
    _set_session_cookie(response, raw_token, settings)
    return AuthResponse(
        user=UserResponse.model_validate(auth.user),
        active_organization_id=new_sess.active_organization_id,
    )


@router.post("/password-reset/request", response_model=MessageResponse)
async def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    client_ip = request.client.host if request.client else "unknown"
    auth_rate_limiter.check(f"reset_req:{client_ip}:{payload.email.lower()}")

    svc = AuthService(settings)
    await svc.request_password_reset(db, payload.email)
    await db.commit()
    return MessageResponse(
        message="If an account with that email exists, a password reset link has been sent."
    )


@router.post("/password-reset/confirm", response_model=MessageResponse)
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    client_ip = request.client.host if request.client else "unknown"
    auth_rate_limiter.check(f"reset_confirm:{client_ip}")

    svc = AuthService(settings)
    await svc.confirm_password_reset(db, raw_token=payload.token, new_password=payload.new_password)
    await db.commit()
    _clear_session_cookie(response, settings)
    return MessageResponse(message="Password has been reset. Please log in again.")

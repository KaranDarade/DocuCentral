"""Authentication and account security API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import (
    AuthResponse,
    ChangePasswordRequest,
    LoginRequest,
    MessageResponse,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RegisterRequest,
    SessionResponse,
    SwitchOrgRequest,
    UpdateProfileRequest,
    UserResponse,
)
from app.auth.service import AuthService
from app.core.config import Settings, get_settings
from app.core.dependencies import AuthContext, get_auth_context, get_db
from app.core.rate_limit import SlidingWindowRateLimiter, extract_client_ip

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
    client_ip = extract_client_ip(request, settings)
    auth_rate_limiter.check(f"register:{client_ip}", settings=settings)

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
    client_ip = extract_client_ip(request, settings)
    email_key = payload.email.strip().lower()
    auth_rate_limiter.check_many(
        (f"login_ip:{client_ip}", f"login_email:{email_key}"), settings=settings
    )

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


@router.patch("/me", response_model=AuthResponse)
async def update_me(
    payload: UpdateProfileRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthResponse:
    svc = AuthService(settings)
    user = await svc.update_profile(db, user=auth.user, full_name=payload.full_name)
    await db.commit()
    return AuthResponse(
        user=UserResponse.model_validate(user),
        active_organization_id=auth.session.active_organization_id,
    )


@router.post("/change-password", response_model=MessageResponse)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    client_ip = extract_client_ip(request, settings)
    auth_rate_limiter.check_many(
        (f"change_pw_ip:{client_ip}", f"change_pw_user:{auth.user.id}"), settings=settings
    )

    svc = AuthService(settings)
    _, raw_token = await svc.change_password(
        db,
        user=auth.user,
        current_session=auth.session,
        current_password=payload.current_password,
        new_password=payload.new_password,
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent"),
    )
    await db.commit()
    _set_session_cookie(response, raw_token, settings)
    return MessageResponse(message="Password updated and other active sessions revoked.")


@router.get("/sessions", response_model=list[SessionResponse])
async def list_sessions(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[SessionResponse]:
    svc = AuthService(settings)
    sessions = await svc.list_sessions(db, user_id=auth.user.id)
    return [
        SessionResponse(
            id=s.id,
            active_organization_id=s.active_organization_id,
            ip_address=s.ip_address,
            user_agent=s.user_agent,
            last_seen_at=s.last_seen_at,
            idle_expires_at=s.idle_expires_at,
            absolute_expires_at=s.absolute_expires_at,
            created_at=s.created_at,
            is_current=s.id == auth.session.id,
        )
        for s in sessions
    ]


@router.delete("/sessions/{session_id}", response_model=MessageResponse)
async def revoke_session(
    session_id: UUID,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    svc = AuthService(settings)
    await svc.revoke_session(db, user_id=auth.user.id, session_id=session_id)
    await db.commit()
    if session_id == auth.session.id:
        _clear_session_cookie(response, settings)
    return MessageResponse(message="Session revoked.")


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
        ip_address=extract_client_ip(request, settings),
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
    client_ip = extract_client_ip(request, settings)
    email_key = payload.email.strip().lower()
    auth_rate_limiter.check_many(
        (f"reset_req_ip:{client_ip}", f"reset_req_email:{email_key}"), settings=settings
    )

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
    client_ip = extract_client_ip(request, settings)
    auth_rate_limiter.check(f"reset_confirm:{client_ip}", settings=settings)

    svc = AuthService(settings)
    await svc.confirm_password_reset(db, raw_token=payload.token, new_password=payload.new_password)
    await db.commit()
    _clear_session_cookie(response, settings)
    return MessageResponse(message="Password has been reset. Please log in again.")

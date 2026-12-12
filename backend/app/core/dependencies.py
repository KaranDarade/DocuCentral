"""FastAPI dependencies for DB sessions, authentication, org context, and permissions."""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Session, User
from app.core.config import Settings, get_settings
from app.core.database import set_tenant_context
from app.core.exceptions import AuthenticationError, ForbiddenError, NotFoundError
from app.organizations.models import Organization, OrganizationMember
from app.organizations.permissions import Permission, has_permission


@dataclass(frozen=True)
class AuthContext:
    user: User
    session: Session


@dataclass(frozen=True)
class OrgContext:
    user: User
    session: Session
    organization: Organization
    membership: OrganizationMember


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """Provide a request-scoped AsyncSession."""
    db_manager = request.app.state.db
    async with db_manager.session_factory() as session:
        yield session


async def get_auth_context(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    """Validate session cookie against server-side store (absolute + idle expiry)."""
    raw_token = request.cookies.get(settings.session_cookie_name)
    if not raw_token:
        raise AuthenticationError("Authentication required.")

    from app.auth.service import AuthService

    auth_svc = AuthService(settings)
    user, session = await auth_svc.validate_session(db, raw_token)
    await db.commit()
    return AuthContext(user=user, session=session)


async def get_current_user(auth: AuthContext = Depends(get_auth_context)) -> User:
    return auth.user


async def get_current_org(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    x_organization_id: str | None = Header(default=None, alias="X-Organization-Id"),
) -> OrgContext:
    """Resolve and authorize organization context, then set transaction-scoped RLS.

    Uses X-Organization-Id header if provided (multi-tab safe), falling back to
    session.active_organization_id. Always verifies active DB membership and returns
    404 if the organization does not exist or the user is not a member.
    """
    target_org_id: UUID | None = None
    if x_organization_id is not None:
        try:
            target_org_id = UUID(x_organization_id)
        except ValueError as exc:
            raise NotFoundError("Organization not found.") from exc
    else:
        target_org_id = auth.session.active_organization_id

    if target_org_id is None:
        raise NotFoundError("No active organization selected.")

    stmt = (
        select(Organization, OrganizationMember)
        .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
        .where(
            Organization.id == target_org_id,
            OrganizationMember.user_id == auth.user.id,
            Organization.lifecycle_status == "active",
            Organization.deactivated_at.is_(None),
        )
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFoundError("Organization not found.")

    org, membership = row
    await set_tenant_context(db, org.id)
    return OrgContext(
        user=auth.user,
        session=auth.session,
        organization=org,
        membership=membership,
    )


def require_permission(
    permission: Permission,
) -> Callable[[OrgContext], Awaitable[OrgContext]]:
    """Return a dependency enforcing that the caller's org role grants permission."""

    async def _check(ctx: OrgContext = Depends(get_current_org)) -> OrgContext:
        if not has_permission(ctx.membership.role, permission):
            raise ForbiddenError("You do not have permission to perform this action.")
        return ctx

    return _check


def require_permission_detached(
    permission: Permission,
) -> Callable[[Request, str | None, Settings], Awaitable[OrgContext]]:
    """Verify session, org membership, and permission using a short-lived DB session.

    Closes and returns the DB connection immediately so streaming routes do not hold a
    pooled PostgreSQL connection open across long-running SSE responses.
    """

    async def _check(
        request: Request,
        x_organization_id: str | None = Header(default=None, alias="X-Organization-Id"),
        settings: Settings = Depends(get_settings),
    ) -> OrgContext:
        db_manager = request.app.state.db
        async with db_manager.session_factory() as db:
            auth = await get_auth_context(request=request, db=db, settings=settings)
            ctx = await get_current_org(auth=auth, db=db, x_organization_id=x_organization_id)
            if not has_permission(ctx.membership.role, permission):
                raise ForbiddenError("You do not have permission to perform this action.")
            await db.commit()
            return ctx

    return _check


async def _resolve_org_admin_for_lifecycle(
    *,
    request: Request,
    settings: Settings,
    x_organization_id: str | None,
    explicit_org_id: UUID | None,
) -> OrgContext:
    """Resolve and verify Admin membership on active, deactivating, or deactivated orgs."""
    db_manager = request.app.state.db
    async with db_manager.session_factory() as db:
        auth = await get_auth_context(request=request, db=db, settings=settings)
        target_org_id: UUID | None = explicit_org_id
        if target_org_id is None and x_organization_id is not None:
            try:
                target_org_id = UUID(x_organization_id)
            except ValueError as exc:
                raise NotFoundError("Organization not found.") from exc
        elif target_org_id is None:
            target_org_id = auth.session.active_organization_id

        if target_org_id is None:
            raise NotFoundError("No target organization specified.")

        stmt = (
            select(Organization, OrganizationMember)
            .join(OrganizationMember, OrganizationMember.organization_id == Organization.id)
            .where(
                Organization.id == target_org_id,
                OrganizationMember.user_id == auth.user.id,
            )
        )
        row = (await db.execute(stmt)).first()
        if row is None:
            raise NotFoundError("Organization not found.")

        org, membership = row
        if membership.role != "admin":
            raise ForbiddenError(
                "Only organization administrators can manage organization lifecycle."
            )

        await db.commit()
        return OrgContext(
            user=auth.user,
            session=auth.session,
            organization=org,
            membership=membership,
        )


async def require_org_admin_for_lifecycle(
    request: Request,
    org_id: UUID,
    x_organization_id: str | None = Header(default=None, alias="X-Organization-Id"),
    settings: Settings = Depends(get_settings),
) -> OrgContext:
    """Narrow Admin dependency for /{org_id}/lifecycle, /{org_id}/deactivate, /{org_id}/restore."""
    return await _resolve_org_admin_for_lifecycle(
        request=request,
        settings=settings,
        x_organization_id=x_organization_id,
        explicit_org_id=org_id,
    )


async def require_current_org_admin_for_lifecycle(
    request: Request,
    x_organization_id: str | None = Header(default=None, alias="X-Organization-Id"),
    settings: Settings = Depends(get_settings),
) -> OrgContext:
    """Narrow Admin dependency for /current/deactivate (works during 'deactivating' retries)."""
    return await _resolve_org_admin_for_lifecycle(
        request=request,
        settings=settings,
        x_organization_id=x_organization_id,
        explicit_org_id=None,
    )

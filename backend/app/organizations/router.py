"""Organization and membership API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageResponse
from app.core.dependencies import (
    AuthContext,
    OrgContext,
    get_auth_context,
    get_db,
    require_permission,
)
from app.organizations.permissions import Permission
from app.organizations.schemas import (
    CreateOrgRequest,
    InviteMemberRequest,
    MemberResponse,
    OrganizationResponse,
    UpdateMemberRoleRequest,
    UpdateOrgRequest,
)
from app.organizations.service import OrganizationService

router = APIRouter(prefix="/organizations", tags=["organizations"])


@router.get("", response_model=list[OrganizationResponse])
async def list_my_organizations(
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> list[OrganizationResponse]:
    items = await OrganizationService.list_user_organizations(db, user_id=auth.user.id)
    return [
        OrganizationResponse(
            id=org.id,
            name=org.name,
            slug=org.slug,
            created_at=org.created_at,
            role=role,
        )
        for org, role in items
    ]


@router.post("", response_model=OrganizationResponse, status_code=status.HTTP_201_CREATED)
async def create_organization(
    payload: CreateOrgRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> OrganizationResponse:
    org, role = await OrganizationService.create_organization(
        db,
        user=auth.user,
        session=auth.session,
        name=payload.name,
        slug=payload.slug,
    )
    await db.commit()
    return OrganizationResponse(
        id=org.id,
        name=org.name,
        slug=org.slug,
        created_at=org.created_at,
        role=role,
    )


@router.get("/current", response_model=OrganizationResponse)
async def get_current_organization(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
) -> OrganizationResponse:
    return OrganizationResponse(
        id=ctx.organization.id,
        name=ctx.organization.name,
        slug=ctx.organization.slug,
        created_at=ctx.organization.created_at,
        role=ctx.membership.role,
    )


@router.patch("/current", response_model=OrganizationResponse)
async def update_current_organization(
    payload: UpdateOrgRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> OrganizationResponse:
    org = await OrganizationService.update_organization(
        db,
        org=ctx.organization,
        actor=ctx.user,
        name=payload.name,
    )
    await db.commit()
    return OrganizationResponse(
        id=org.id,
        name=org.name,
        slug=org.slug,
        created_at=org.created_at,
        role=ctx.membership.role,
    )


@router.get("/current/members", response_model=list[MemberResponse])
async def list_members(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[MemberResponse]:
    rows = await OrganizationService.list_members(db, organization_id=ctx.organization.id)
    return [
        MemberResponse(
            id=m.id,
            user_id=u.id,
            email=u.email,
            full_name=u.full_name,
            role=m.role,
            created_at=m.created_at,
        )
        for m, u in rows
    ]


@router.post("/current/members", response_model=MemberResponse, status_code=status.HTTP_201_CREATED)
async def add_member(
    payload: InviteMemberRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
) -> MemberResponse:
    member, user = await OrganizationService.add_member_by_email(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        email=payload.email,
        role=payload.role,
    )
    await db.commit()
    return MemberResponse(
        id=member.id,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=member.role,
        created_at=member.created_at,
    )


@router.patch("/current/members/{member_id}", response_model=MemberResponse)
async def update_member_role(
    member_id: UUID,
    payload: UpdateMemberRoleRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
) -> MemberResponse:
    member = await OrganizationService.update_member_role(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        member_id=member_id,
        new_role=payload.role,
    )
    await db.commit()
    # Fetch user info for response
    rows = await OrganizationService.list_members(db, organization_id=ctx.organization.id)
    for m, u in rows:
        if m.id == member.id:
            return MemberResponse(
                id=m.id,
                user_id=u.id,
                email=u.email,
                full_name=u.full_name,
                role=m.role,
                created_at=m.created_at,
            )
    raise RuntimeError("Updated member not found")


@router.delete("/current/members/{member_id}", response_model=MessageResponse)
async def remove_member(
    member_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    await OrganizationService.remove_member(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        member_id=member_id,
    )
    await db.commit()
    return MessageResponse(message="Member removed from organization.")

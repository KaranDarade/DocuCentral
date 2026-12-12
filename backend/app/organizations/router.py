"""Organization, membership, and invitation API routes."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageResponse
from app.core.config import Settings, get_settings
from app.core.dependencies import (
    AuthContext,
    OrgContext,
    get_auth_context,
    get_db,
    require_permission,
)
from app.organizations.permissions import Permission
from app.organizations.schemas import (
    AcceptInviteRequest,
    CreateOrgRequest,
    InviteMemberRequest,
    InvitePreviewResponse,
    InviteResponse,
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


@router.get("/invites/preview", response_model=InvitePreviewResponse)
async def preview_organization_invite(
    token: str = Query(min_length=16, max_length=256),
    db: AsyncSession = Depends(get_db),
) -> InvitePreviewResponse:
    row = await OrganizationService.preview_invite(db, raw_token=token)
    org_id = row["organization_id"]
    expires_at = row["expires_at"]
    assert isinstance(org_id, UUID) and isinstance(expires_at, datetime)
    return InvitePreviewResponse(
        organization_id=org_id,
        organization_name=str(row["organization_name"]),
        email=str(row["email"]),
        role=str(row["role"]),
        expires_at=expires_at,
    )


@router.post("/invites/accept", response_model=MemberResponse)
async def accept_organization_invite(
    payload: AcceptInviteRequest,
    auth: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> MemberResponse:
    member = await OrganizationService.accept_invite(
        db,
        user=auth.user,
        session=auth.session,
        raw_token=payload.token,
    )
    await db.commit()
    return MemberResponse(
        id=member.id,
        user_id=auth.user.id,
        email=auth.user.email,
        full_name=auth.user.full_name,
        role=member.role,
        created_at=member.created_at,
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
    updated_member, user = await OrganizationService.get_member_with_user(
        db, organization_id=ctx.organization.id, member_id=member.id
    )
    return MemberResponse(
        id=updated_member.id,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=updated_member.role,
        created_at=updated_member.created_at,
    )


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


@router.get("/current/invites", response_model=list[InviteResponse])
async def list_invites(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
) -> list[InviteResponse]:
    invites = await OrganizationService.list_invites(db, organization_id=ctx.organization.id)
    return [InviteResponse.model_validate(inv) for inv in invites]


@router.post("/current/invites", response_model=InviteResponse, status_code=status.HTTP_201_CREATED)
async def create_invite(
    payload: InviteMemberRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> InviteResponse:
    invite = await OrganizationService.create_invite(
        db,
        org=ctx.organization,
        actor=ctx.user,
        email=payload.email,
        role=payload.role,
        settings=settings,
        replace_existing=payload.replace_existing,
    )
    await db.commit()
    return InviteResponse.model_validate(invite)


@router.delete("/current/invites/{invite_id}", response_model=MessageResponse)
async def revoke_invite(
    invite_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_MANAGE_MEMBERS)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    await OrganizationService.revoke_invite(
        db,
        organization_id=ctx.organization.id,
        actor=ctx.user,
        invite_id=invite_id,
    )
    await db.commit()
    return MessageResponse(message="Invitation revoked.")

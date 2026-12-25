"""Workflow automation rules, execution history, and webhook delivery API routes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import AuditService
from app.auth.schemas import MessageResponse
from app.core.config import Settings, get_settings
from app.core.dependencies import OrgContext, get_db, require_permission
from app.core.exceptions import BadRequestError, NotFoundError
from app.organizations.permissions import Permission
from app.workflows.models import WorkflowRule
from app.workflows.service import WorkflowService
from app.workflows.ssrf import validate_webhook_url_async

router = APIRouter(prefix="/workflows", tags=["workflows"])


class WorkflowRuleCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    trigger_event: Literal[
        "document.uploaded",
        "document.extracted",
        "validation.failed",
        "review.completed",
    ]
    condition_json: dict[str, object] = Field(default_factory=dict)
    actions_json: list[dict[str, object]] = Field(min_length=1)
    is_active: bool = True


class WorkflowRuleUpdateRequest(BaseModel):
    is_active: bool | None = None
    name: str | None = Field(default=None, min_length=2, max_length=200)
    trigger_event: (
        Literal[
            "document.uploaded",
            "document.extracted",
            "validation.failed",
            "review.completed",
        ]
        | None
    ) = None
    condition_json: dict[str, object] | None = None
    actions_json: list[dict[str, object]] | None = Field(default=None, min_length=1)


class WorkflowRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    trigger_event: str
    condition_json: dict[str, object]
    actions_json: list[dict[str, object]]
    is_active: bool
    created_at: datetime


class WorkflowExecutionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workflow_rule_id: UUID
    document_id: UUID | None
    trigger_event: str
    status: str
    actions_taken: list[str]
    error_message: str | None
    created_at: datetime


class WebhookDeliveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workflow_rule_id: UUID | None
    target_url: str
    event_type: str
    response_status: int | None
    success: bool
    error_message: str | None
    created_at: datetime


async def _validate_webhook_actions(
    actions_json: list[dict[str, object]],
    *,
    settings: Settings,
) -> None:
    webhook_actions = [a for a in actions_json if a.get("type") == "webhook"]
    if not webhook_actions:
        return
    if not settings.outbound_webhooks_enabled:
        raise BadRequestError("Outbound webhooks are disabled in this environment.")
    for action in webhook_actions:
        await validate_webhook_url_async(
            str(action.get("url", "")),
            allow_private_ips=settings.webhook_allow_private_ips,
            dns_timeout_seconds=settings.webhook_dns_timeout_seconds,
            dns_max_concurrency=settings.webhook_dns_max_concurrency,
        )


@router.get("", response_model=list[WorkflowRuleResponse])
async def list_workflow_rules(
    ctx: OrgContext = Depends(require_permission(Permission.ORG_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[WorkflowRuleResponse]:
    rules = await WorkflowService.list_rules(db, organization_id=ctx.organization.id)
    return [WorkflowRuleResponse.model_validate(r) for r in rules]


@router.post("", response_model=WorkflowRuleResponse, status_code=status.HTTP_201_CREATED)
async def create_workflow_rule(
    payload: WorkflowRuleCreateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> WorkflowRuleResponse:
    await _validate_webhook_actions(payload.actions_json, settings=settings)

    rule = WorkflowRule(
        organization_id=ctx.organization.id,
        name=payload.name.strip(),
        trigger_event=payload.trigger_event,
        condition_json=payload.condition_json,
        actions_json=payload.actions_json,
        is_active=payload.is_active,
        created_by_user_id=ctx.user.id,
    )
    db.add(rule)
    await db.flush()
    await AuditService.record(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=ctx.user.id,
        action="workflow.rule_created",
        resource_type="workflow_rule",
        resource_id=str(rule.id),
        metadata={"trigger_event": rule.trigger_event},
    )
    await db.commit()
    return WorkflowRuleResponse.model_validate(rule)


@router.patch("/{rule_id}", response_model=WorkflowRuleResponse)
async def update_workflow_rule(
    rule_id: UUID,
    payload: WorkflowRuleUpdateRequest,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> WorkflowRuleResponse:
    if payload.actions_json is not None:
        await _validate_webhook_actions(payload.actions_json, settings=settings)

    rule = (
        await db.execute(
            select(WorkflowRule).where(
                WorkflowRule.id == rule_id, WorkflowRule.organization_id == ctx.organization.id
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        raise NotFoundError("Workflow rule not found.")
    if payload.actions_json is None and payload.is_active is True:
        has_webhook = any(a.get("type") == "webhook" for a in (rule.actions_json or []))
        if has_webhook and not settings.outbound_webhooks_enabled:
            raise BadRequestError("Outbound webhooks are disabled in this environment.")
    if payload.actions_json is not None:
        rule.actions_json = payload.actions_json
    if payload.is_active is not None:
        rule.is_active = payload.is_active
    if payload.name is not None:
        rule.name = payload.name.strip()
    if payload.trigger_event is not None:
        rule.trigger_event = payload.trigger_event
    if payload.condition_json is not None:
        rule.condition_json = payload.condition_json
    await AuditService.record(
        db,
        organization_id=ctx.organization.id,
        actor_user_id=ctx.user.id,
        action="workflow.rule_updated",
        resource_type="workflow_rule",
        resource_id=str(rule.id),
        metadata={"trigger_event": rule.trigger_event, "is_active": rule.is_active},
    )
    await db.commit()
    return WorkflowRuleResponse.model_validate(rule)


@router.delete("/{rule_id}", response_model=MessageResponse)
async def delete_workflow_rule(
    rule_id: UUID,
    ctx: OrgContext = Depends(require_permission(Permission.ORG_UPDATE)),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    rule = (
        await db.execute(
            select(WorkflowRule).where(
                WorkflowRule.id == rule_id, WorkflowRule.organization_id == ctx.organization.id
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        raise NotFoundError("Workflow rule not found.")
    await db.delete(rule)
    await db.commit()
    return MessageResponse(message="Workflow rule deleted.")


@router.get("/executions", response_model=list[WorkflowExecutionResponse])
async def list_workflow_executions(
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[WorkflowExecutionResponse]:
    rows = await WorkflowService.list_executions(
        db, organization_id=ctx.organization.id, limit=limit
    )
    return [WorkflowExecutionResponse.model_validate(r) for r in rows]


@router.get("/webhooks", response_model=list[WebhookDeliveryResponse])
async def list_webhook_deliveries(
    limit: int = Query(default=50, ge=1, le=200),
    ctx: OrgContext = Depends(require_permission(Permission.JOBS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[WebhookDeliveryResponse]:
    rows = await WorkflowService.list_webhook_deliveries(
        db, organization_id=ctx.organization.id, limit=limit
    )
    return [WebhookDeliveryResponse.model_validate(r) for r in rows]

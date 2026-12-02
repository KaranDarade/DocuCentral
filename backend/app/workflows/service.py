"""Workflow execution engine evaluating conditions, notifications, tagging, and signed webhooks."""

import json
from typing import Any
from uuid import UUID

import httpx
import structlog
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.documents.models import Document
from app.notifications.models import Notification
from app.workflows.models import WebhookDelivery, WorkflowExecution, WorkflowRule
from app.workflows.ssrf import sign_webhook_payload, validate_webhook_url

logger = structlog.get_logger("docucentral.workflows")


def _matches_condition(condition: dict[str, Any], event_data: dict[str, Any]) -> bool:
    if not condition:
        return True
    req_type = condition.get("document_type_slug")
    if req_type and event_data.get("document_type_slug") != req_type:
        return False
    req_status = condition.get("document_status")
    return not (req_status and event_data.get("status") != req_status)


class WorkflowService:
    """Evaluates active tenant workflow rules on document/review domain events."""

    @staticmethod
    async def list_rules(db: AsyncSession, *, organization_id: UUID) -> list[WorkflowRule]:
        return list(
            (
                await db.execute(
                    select(WorkflowRule)
                    .where(WorkflowRule.organization_id == organization_id)
                    .order_by(desc(WorkflowRule.created_at))
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def list_executions(
        db: AsyncSession, *, organization_id: UUID, limit: int = 50
    ) -> list[WorkflowExecution]:
        return list(
            (
                await db.execute(
                    select(WorkflowExecution)
                    .where(WorkflowExecution.organization_id == organization_id)
                    .order_by(desc(WorkflowExecution.created_at))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def list_webhook_deliveries(
        db: AsyncSession, *, organization_id: UUID, limit: int = 50
    ) -> list[WebhookDelivery]:
        return list(
            (
                await db.execute(
                    select(WebhookDelivery)
                    .where(WebhookDelivery.organization_id == organization_id)
                    .order_by(desc(WebhookDelivery.created_at))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def dispatch_event(
        db: AsyncSession,
        *,
        organization_id: UUID,
        trigger_event: str,
        document: Document | None,
        event_data: dict[str, Any],
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> list[WorkflowExecution]:
        rules = list(
            (
                await db.execute(
                    select(WorkflowRule).where(
                        WorkflowRule.organization_id == organization_id,
                        WorkflowRule.trigger_event == trigger_event,
                        WorkflowRule.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        executions: list[WorkflowExecution] = []

        for rule in rules:
            if not _matches_condition(rule.condition_json, event_data):
                continue

            actions_taken: list[str] = []
            err_msg: str | None = None

            for action in rule.actions_json:
                kind = str(action.get("type", ""))
                if kind == "notify":
                    title = str(action.get("title") or f"Workflow: {rule.name}")[:200]
                    doc_label = document.title if document else ""
                    body = str(action.get("body") or f"Triggered by {trigger_event}: {doc_label}")
                    link_path = f"/documents/{document.id}" if document else None
                    db.add(
                        Notification(
                            organization_id=organization_id,
                            user_id=None,
                            kind=f"workflow.{trigger_event}",
                            title=title,
                            body=body,
                            link_path=link_path,
                        )
                    )
                    actions_taken.append("notify")

                elif kind == "add_tag" and document is not None:
                    tag = str(action.get("tag", "")).strip()
                    if tag and tag not in document.tags:
                        document.tags = [*document.tags, tag]
                    actions_taken.append(f"add_tag:{tag}")

                elif kind == "webhook":
                    target_url = str(action.get("url", "")).strip()
                    payload = {
                        "event": trigger_event,
                        "organization_id": str(organization_id),
                        "document_id": str(document.id) if document else None,
                        "data": event_data,
                    }
                    payload_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
                    sig = sign_webhook_payload(settings.secret_key, payload_bytes)
                    try:
                        validated_url = validate_webhook_url(
                            target_url, allow_private_ips=settings.webhook_allow_private_ips
                        )
                        if http_client is not None:
                            resp = await http_client.post(
                                validated_url,
                                content=payload_bytes,
                                headers={
                                    "Content-Type": "application/json",
                                    "X-DocuCentral-Signature": sig,
                                },
                            )
                        else:
                            async with httpx.AsyncClient(timeout=10.0) as client:
                                resp = await client.post(
                                    validated_url,
                                    content=payload_bytes,
                                    headers={
                                        "Content-Type": "application/json",
                                        "X-DocuCentral-Signature": sig,
                                    },
                                )
                        ok = 200 <= resp.status_code < 300
                        db.add(
                            WebhookDelivery(
                                organization_id=organization_id,
                                workflow_rule_id=rule.id,
                                target_url=validated_url,
                                event_type=trigger_event,
                                payload_json=payload,
                                response_status=resp.status_code,
                                success=ok,
                                error_message=None if ok else f"HTTP {resp.status_code}",
                            )
                        )
                        actions_taken.append(f"webhook:{resp.status_code}")
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}: {exc}"
                        logger.warning(
                            "workflow_webhook_failed",
                            organization_id=str(organization_id),
                            workflow_rule_id=str(rule.id),
                            error=err_msg[:300],
                        )
                        db.add(
                            WebhookDelivery(
                                organization_id=organization_id,
                                workflow_rule_id=rule.id,
                                target_url=target_url[:500],
                                event_type=trigger_event,
                                payload_json=payload,
                                response_status=None,
                                success=False,
                                error_message=err_msg[:1000],
                            )
                        )
                        actions_taken.append("webhook:failed")

            exe = WorkflowExecution(
                organization_id=organization_id,
                workflow_rule_id=rule.id,
                document_id=document.id if document else None,
                trigger_event=trigger_event,
                status="failed" if err_msg else "completed",
                actions_taken=actions_taken,
                error_message=err_msg,
            )
            db.add(exe)
            executions.append(exe)

        await db.flush()
        return executions

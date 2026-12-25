"""Workflow execution engine evaluating conditions, notifications, tagging, and signed webhooks."""

import asyncio
import contextlib
import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx
import structlog
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.database import set_tenant_context
from app.core.exceptions import BadRequestError
from app.documents.models import Document, DocumentStatus
from app.notifications.models import Notification
from app.organizations.lifecycle import (
    acquire_execution_lease,
    release_execution_lease,
    verify_org_active_for_commit,
)
from app.processing.repository import JobRepository
from app.workflows.models import WebhookDelivery, WorkflowExecution, WorkflowRule
from app.workflows.ssrf import (
    ValidatedWebhookTarget,
    build_pinned_webhook_async_client,
    build_syntax_only_webhook_target,
    sign_webhook_payload,
    validate_webhook_url_async,
    validate_webhook_url_syntax,
)

if TYPE_CHECKING:
    from app.processing.worker import ClaimedJob

logger = structlog.get_logger("docucentral.workflows")
_DEFAULT_WEBHOOK_TOTAL_TIMEOUT_SECONDS = 15.0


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
        dedupe_prefix: str | None = None,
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

            dedupe_key: str | None = None
            if dedupe_prefix:
                dedupe_key = f"{rule.id}:{dedupe_prefix}"[:180]
                existing_id = (
                    await db.execute(
                        select(WorkflowExecution.id)
                        .where(
                            WorkflowExecution.organization_id == organization_id,
                            WorkflowExecution.dedupe_key == dedupe_key,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing_id is not None:
                    logger.info(
                        "workflow_execution_duplicate_skipped",
                        organization_id=str(organization_id),
                        workflow_rule_id=str(rule.id),
                        trigger_event=trigger_event,
                    )
                    continue

            exe_id = uuid.uuid4()
            actions_taken: list[str] = []
            err_msg: str | None = None
            has_queued_webhook = False

            try:
                async with db.begin_nested():
                    for action_idx, action in enumerate(rule.actions_json):
                        kind = str(action.get("type", ""))
                        if kind == "notify":
                            title = str(action.get("title") or f"Workflow: {rule.name}")[:200]
                            doc_label = document.title if document else ""
                            body = str(
                                action.get("body") or f"Triggered by {trigger_event}: {doc_label}"
                            )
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
                                "execution_id": str(exe_id),
                                "organization_id": str(organization_id),
                                "document_id": str(document.id) if document else None,
                                "data": event_data,
                            }
                            if not settings.outbound_webhooks_enabled:
                                logger.info(
                                    "workflow_webhook_disabled_skipped",
                                    organization_id=str(organization_id),
                                    workflow_rule_id=str(rule.id),
                                    trigger_event=trigger_event,
                                )
                                db.add(
                                    WebhookDelivery(
                                        organization_id=organization_id,
                                        workflow_rule_id=rule.id,
                                        target_url=target_url[:500],
                                        event_type=trigger_event,
                                        payload_json=payload,
                                        response_status=None,
                                        delivery_outcome="disabled",
                                        success=False,
                                        error_message="Outbound webhooks are disabled.",
                                    )
                                )
                                actions_taken.append("webhook:disabled")
                                continue

                            try:
                                validated_url = validate_webhook_url_syntax(
                                    target_url,
                                    allow_private_ips=settings.webhook_allow_private_ips,
                                )
                            except Exception as exc:
                                err_msg = f"{type(exc).__name__}: {exc}"
                                logger.warning(
                                    "workflow_webhook_validation_failed",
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
                                        delivery_outcome="ssrf_blocked",
                                        success=False,
                                        error_message=err_msg[:1000],
                                    )
                                )
                                actions_taken.append("webhook:rejected")
                                continue

                            if http_client is not None:
                                delivery_key = f"{exe_id}:{action_idx}"
                                syntax_target = build_syntax_only_webhook_target(
                                    validated_url,
                                    allow_private_ips=settings.webhook_allow_private_ips,
                                )
                                (
                                    status_code,
                                    ok,
                                    inline_err,
                                    delivery_outcome,
                                ) = await WorkflowService._post_signed_webhook(
                                    validated_target=syntax_target,
                                    payload=payload,
                                    secret_key=settings.secret_key,
                                    delivery_key=delivery_key,
                                    http_client=http_client,
                                )
                                if inline_err is not None and status_code is None:
                                    err_msg = inline_err
                                db.add(
                                    WebhookDelivery(
                                        organization_id=organization_id,
                                        workflow_rule_id=rule.id,
                                        target_url=validated_url[:500],
                                        event_type=trigger_event,
                                        payload_json=payload,
                                        response_status=status_code,
                                        delivery_outcome=delivery_outcome,
                                        success=ok,
                                        error_message=inline_err[:1000] if inline_err else None,
                                    )
                                )
                                wh_status_label = (
                                    f"webhook:{status_code}"
                                    if status_code is not None
                                    else "webhook:failed"
                                )
                                actions_taken.append(wh_status_label)
                            else:
                                idem_digest = hashlib.sha256(
                                    f"{exe_id}:{action_idx}:{validated_url}".encode()
                                ).hexdigest()[:32]
                                await JobRepository.enqueue_idempotent(
                                    db,
                                    organization_id=organization_id,
                                    document_id=document.id if document else exe_id,
                                    document_ver=1,
                                    job_type="deliver_webhook",
                                    content_sha256=idem_digest,
                                    payload={
                                        "execution_id": str(exe_id),
                                        "workflow_rule_id": str(rule.id),
                                        "document_id": str(document.id) if document else None,
                                        "trigger_event": trigger_event,
                                        "target_url": validated_url,
                                        "payload": payload,
                                    },
                                )
                                has_queued_webhook = True
                                actions_taken.append("webhook:queued")

                    exe = WorkflowExecution(
                        id=exe_id,
                        organization_id=organization_id,
                        workflow_rule_id=rule.id,
                        document_id=document.id if document else None,
                        trigger_event=trigger_event,
                        status=(
                            "failed"
                            if err_msg
                            else ("queued" if has_queued_webhook else "completed")
                        ),
                        actions_taken=actions_taken,
                        dedupe_key=dedupe_key,
                        error_message=err_msg,
                    )
                    db.add(exe)
                    await db.flush()
                    executions.append(exe)
            except IntegrityError:
                logger.info(
                    "workflow_execution_concurrent_dedupe",
                    organization_id=str(organization_id),
                    workflow_rule_id=str(rule.id),
                    trigger_event=trigger_event,
                )

        return executions

    @staticmethod
    async def execute_workflow_dispatch_job(
        job: "ClaimedJob",
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Process a durable workflow-dispatch job cleanly under tenant RLS."""
        raw_payload = dict(job.payload or {})
        trigger_event = str(raw_payload.get("trigger_event") or "document.uploaded")
        raw_event_data = raw_payload.get("event_data")
        event_data: dict[str, Any] = (
            dict(raw_event_data) if isinstance(raw_event_data, dict) else {}
        )

        async with session_factory() as db:
            await verify_org_active_for_commit(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
            )
            await set_tenant_context(db, job.organization_id)
            doc = (
                await db.execute(
                    select(Document).where(
                        Document.id == job.document_id,
                        Document.organization_id == job.organization_id,
                        Document.deleted_at.is_(None),
                        Document.status != DocumentStatus.ARCHIVED,
                    )
                )
            ).scalar_one_or_none()
            if doc is None:
                await db.commit()
                return

            event_data.setdefault("status", doc.status.value)
            event_data.setdefault("document_type_slug", doc.document_type_slug)
            await WorkflowService.dispatch_event(
                db,
                organization_id=job.organization_id,
                trigger_event=trigger_event,
                document=doc,
                event_data=event_data,
                settings=settings,
                http_client=http_client,
                dedupe_prefix=f"{trigger_event}:{job.idempotency_key}",
            )
            await db.commit()

    @staticmethod
    async def _post_signed_webhook(
        *,
        validated_target: ValidatedWebhookTarget,
        payload: dict[str, Any],
        secret_key: str,
        delivery_key: str,
        http_client: httpx.AsyncClient | None = None,
        total_timeout_seconds: float = _DEFAULT_WEBHOOK_TOTAL_TIMEOUT_SECONDS,
    ) -> tuple[int | None, bool, str | None, str]:
        """Post signed webhook using IP-pinned, no-redirect, non-buffered streaming."""
        payload_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
        sig = sign_webhook_payload(secret_key, payload_bytes)
        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "X-DocuCentral-Signature": sig,
            "X-DocuCentral-Delivery": delivery_key,
            "Idempotency-Key": delivery_key,
        }
        try:
            async with asyncio.timeout(total_timeout_seconds):
                if http_client is not None:
                    async with http_client.stream(
                        "POST",
                        validated_target.original_url,
                        content=payload_bytes,
                        headers=headers,
                        follow_redirects=False,
                    ) as resp:
                        status_code = resp.status_code
                else:
                    async with (
                        build_pinned_webhook_async_client(validated_target) as client,
                        client.stream(
                            "POST",
                            validated_target.pinned_url,
                            content=payload_bytes,
                            headers=headers,
                            follow_redirects=False,
                        ) as resp,
                    ):
                        status_code = resp.status_code
            ok = 200 <= status_code < 300
            return (
                status_code,
                ok,
                None if ok else f"HTTP {status_code}",
                "succeeded" if ok else "http_error",
            )
        except TimeoutError:
            # Overall wall-clock deadline hit (e.g. slow-drip response headers); treat as ambiguous
            return (
                None,
                False,
                f"TimeoutError: Webhook request exceeded {total_timeout_seconds:.1f}s deadline",
                "ambiguous_timeout",
            )
        except (
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.ConnectError,
            httpx.UnsupportedProtocol,
            httpx.InvalidURL,
        ) as exc:
            # Connection never established / request never transmitted: safe to retry
            return None, False, f"{type(exc).__name__}: {exc}", "connect_error"
        except (
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.ReadError,
            httpx.WriteError,
            httpx.CloseError,
            httpx.RemoteProtocolError,
            httpx.TimeoutException,
        ) as exc:
            # Payload may have been received by destination: never blindly auto-retry
            return None, False, f"{type(exc).__name__}: {exc}", "ambiguous_timeout"
        except httpx.HTTPError as exc:
            return None, False, f"{type(exc).__name__}: {exc}", "ambiguous_timeout"

    @staticmethod
    async def execute_webhook_delivery_job(
        job: "ClaimedJob",
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Deliver one queued outbound webhook without holding a DB connection open."""
        from app.processing.worker import NonRetryableJobError

        raw_payload = dict(job.payload or {})
        execution_id_str = str(raw_payload.get("execution_id") or "")
        rule_id_str = raw_payload.get("workflow_rule_id")
        rule_uuid = UUID(str(rule_id_str)) if rule_id_str else None
        trigger_event = str(raw_payload.get("trigger_event") or "workflow.event")
        target_url = str(raw_payload.get("target_url") or "").strip()
        webhook_body = dict(raw_payload.get("payload") or {})

        # TX1: Acquire execution lease + check delivery idempotency
        lease_id: UUID | None = None
        already_delivered: UUID | None = None
        async with session_factory() as db:
            lease_id, _ = await acquire_execution_lease(
                db,
                organization_id=job.organization_id,
                expected_generation=job.org_lifecycle_generation,
                kind="worker_external",
                holder_id=f"webhook:{job.id}",
                ttl_seconds=settings.org_execution_lease_ttl_seconds,
            )
            already_delivered = (
                await db.execute(
                    select(WebhookDelivery.id)
                    .where(
                        WebhookDelivery.organization_id == job.organization_id,
                        WebhookDelivery.target_url == target_url[:500],
                        WebhookDelivery.event_type == trigger_event,
                        WebhookDelivery.success.is_(True),
                        WebhookDelivery.payload_json["execution_id"].astext == execution_id_str,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            await db.commit()

        request_dispatched = False
        validated_url = target_url[:500]
        try:
            if already_delivered is not None:
                logger.info(
                    "workflow_webhook_duplicate_skipped",
                    organization_id=str(job.organization_id),
                    execution_id=execution_id_str,
                )
                return

            if not settings.outbound_webhooks_enabled:
                disabled_msg = "Outbound webhook delivery is disabled."
                await WorkflowService._record_webhook_attempt(
                    session_factory=session_factory,
                    organization_id=job.organization_id,
                    execution_id_str=execution_id_str,
                    rule_uuid=rule_uuid,
                    target_url=target_url[:500],
                    trigger_event=trigger_event,
                    payload=webhook_body,
                    response_status=None,
                    delivery_outcome="disabled",
                    success=False,
                    error_message=disabled_msg,
                    final_failure=True,
                )
                raise NonRetryableJobError(disabled_msg)

            # Re-validate SSRF + resolve pinned IP outside any DB transaction before network I/O
            try:
                validated_target = await validate_webhook_url_async(
                    target_url,
                    allow_private_ips=settings.webhook_allow_private_ips,
                    dns_timeout_seconds=settings.webhook_dns_timeout_seconds,
                    dns_max_concurrency=settings.webhook_dns_max_concurrency,
                )
                validated_url = validated_target.original_url
            except BadRequestError as exc:
                ssrf_err = f"{type(exc).__name__}: {exc}"
                await WorkflowService._record_webhook_attempt(
                    session_factory=session_factory,
                    organization_id=job.organization_id,
                    execution_id_str=execution_id_str,
                    rule_uuid=rule_uuid,
                    target_url=target_url[:500],
                    trigger_event=trigger_event,
                    payload=webhook_body,
                    response_status=None,
                    delivery_outcome="ssrf_blocked",
                    success=False,
                    error_message=ssrf_err,
                    final_failure=True,
                )
                raise NonRetryableJobError(ssrf_err) from exc

            request_dispatched = True
            (
                response_status,
                ok,
                err_msg,
                delivery_outcome,
            ) = await WorkflowService._post_signed_webhook(
                validated_target=validated_target,
                payload=webhook_body,
                secret_key=settings.secret_key,
                delivery_key=job.idempotency_key,
                http_client=http_client,
            )

            retryable = not ok and (
                delivery_outcome == "connect_error"
                or (
                    delivery_outcome == "http_error"
                    and response_status is not None
                    and (response_status >= 500 or response_status in {408, 429})
                )
            )
            non_retryable = not ok and not retryable
            final_failure = non_retryable or (retryable and job.attempts >= job.max_attempts)

            await WorkflowService._record_webhook_attempt(
                session_factory=session_factory,
                organization_id=job.organization_id,
                execution_id_str=execution_id_str,
                rule_uuid=rule_uuid,
                target_url=validated_url[:500],
                trigger_event=trigger_event,
                payload=webhook_body,
                response_status=response_status,
                delivery_outcome=delivery_outcome,
                success=ok,
                error_message=err_msg,
                final_failure=final_failure,
            )

            if non_retryable:
                raise NonRetryableJobError(err_msg or f"Webhook failed ({delivery_outcome})")
            if retryable:
                raise RuntimeError(err_msg or "Webhook delivery failed")
        except asyncio.CancelledError:
            if request_dispatched:
                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        WorkflowService._record_webhook_attempt(
                            session_factory=session_factory,
                            organization_id=job.organization_id,
                            execution_id_str=execution_id_str,
                            rule_uuid=rule_uuid,
                            target_url=validated_url[:500],
                            trigger_event=trigger_event,
                            payload=webhook_body,
                            response_status=None,
                            delivery_outcome="ambiguous_timeout",
                            success=False,
                            error_message="CancelledError: Webhook cancelled in flight",
                            final_failure=True,
                        )
                    )
            raise
        finally:
            if lease_id is not None:
                await asyncio.shield(
                    release_execution_lease(
                        session_factory,
                        organization_id=job.organization_id,
                        lease_id=lease_id,
                    )
                )

    @staticmethod
    async def _record_webhook_attempt(
        *,
        session_factory: async_sessionmaker[AsyncSession],
        organization_id: UUID,
        execution_id_str: str,
        rule_uuid: UUID | None,
        target_url: str,
        trigger_event: str,
        payload: dict[str, Any],
        response_status: int | None,
        delivery_outcome: str,
        success: bool,
        error_message: str | None,
        final_failure: bool,
    ) -> None:
        async with session_factory() as db:
            await set_tenant_context(db, organization_id)
            db.add(
                WebhookDelivery(
                    organization_id=organization_id,
                    workflow_rule_id=rule_uuid,
                    target_url=target_url,
                    event_type=trigger_event,
                    payload_json=payload,
                    response_status=response_status,
                    delivery_outcome=delivery_outcome,
                    success=success,
                    error_message=error_message[:1000] if error_message else None,
                )
            )
            if execution_id_str:
                try:
                    exe_uuid = UUID(execution_id_str)
                except ValueError:
                    exe_uuid = None
                if exe_uuid is not None:
                    exe = (
                        await db.execute(
                            select(WorkflowExecution).where(
                                WorkflowExecution.organization_id == organization_id,
                                WorkflowExecution.id == exe_uuid,
                            )
                        )
                    ).scalar_one_or_none()
                    if exe is not None:
                        if success:
                            exe.status = "completed"
                            exe.error_message = None
                        else:
                            exe.error_message = error_message[:1000] if error_message else None
                            if final_failure:
                                exe.status = "failed"
            await db.commit()

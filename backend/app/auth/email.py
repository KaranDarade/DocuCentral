"""Email provider abstraction for password resets and organization invitations."""

import asyncio
import html
import smtplib
import ssl
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage as MIMEEMessage
from typing import Protocol

import structlog

from app.core.config import Settings

logger = structlog.get_logger("docucentral.email")


DEV_OUTBOX_MAX_MESSAGES = 200
_SMTP_SOCKET_TIMEOUT_SECONDS = 15
_SMTP_ASYNC_WAIT_SECONDS = 20.0


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    reset_url: str = ""
    action_url: str = ""
    kind: str = "password_reset"
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    body: str = ""
    html_body: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def _render_docucentral_email_html(
    *,
    heading: str,
    intro: str,
    cta_label: str,
    cta_url: str,
) -> str:
    esc_heading = html.escape(heading)
    esc_intro = html.escape(intro)
    esc_cta = html.escape(cta_label)
    esc_url = html.escape(cta_url, quote=True)
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:24px;background:#f8fafc;'
        'font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#111827;">'
        '<div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;'
        'border-radius:12px;padding:28px;">'
        '<div style="display:flex;align-items:center;gap:10px;margin-bottom:20px;">'
        '<svg width="32" height="32" viewBox="0 0 40 40" fill="none" '
        'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<rect x="6" y="4" width="22" height="28" rx="4" fill="#06b6d4" fill-opacity="0.22"/>'
        '<path d="M12 10C12 8.34 13.34 7 15 7H27.17L34 13.83V33C34 34.66 32.66 36 31 36H15'
        'C13.34 36 12 34.66 12 33V10Z" fill="#f0fdfa" stroke="#0d9488" stroke-width="1.25"/>'
        '<rect x="16.5" y="17" width="12" height="2.4" rx="1.2" fill="#0f766e"/>'
        '<rect x="16.5" y="22" width="9" height="2.4" rx="1.2" fill="#0f766e"/>'
        "</svg>"
        '<span style="font-size:18px;font-weight:600;color:#111827;">DocuCentral</span>'
        "</div>"
        f'<h2 style="margin:0 0 8px;font-size:18px;">{esc_heading}</h2>'
        '<p style="margin:0 0 20px;font-size:14px;line-height:1.5;color:#475569;">'
        f"{esc_intro}</p>"
        f'<a href="{esc_url}" style="display:inline-block;padding:10px 18px;'
        "background:#0f766e;color:#ffffff;text-decoration:none;border-radius:6px;"
        f'font-size:14px;font-weight:600;">{esc_cta}</a>'
        "</div></body></html>"
    )


def mask_email(email: str) -> str:
    """Mask an email address for safe structured logging (e.g. j***@example.com)."""
    cleaned = email.strip()
    if "@" not in cleaned:
        return "***"
    local, domain = cleaned.split("@", 1)
    prefix = local[:1] if local else "*"
    return f"{prefix}***@{domain}"


def _build_password_reset_content(reset_url: str, *, ttl_minutes: int = 20) -> tuple[str, str, str]:
    subject = "Reset your DocuCentral password"
    body = (
        "A password reset was requested for your DocuCentral account.\n\n"
        f"Reset link: {reset_url}\n"
        f"This link expires in {ttl_minutes} minutes.\n\n"
        "If you did not request this, you can safely ignore this message."
    )
    html_body = _render_docucentral_email_html(
        heading=subject,
        intro=(
            "A password reset was requested for your DocuCentral account. "
            f"This link expires in {ttl_minutes} minutes."
        ),
        cta_label="Reset Password",
        cta_url=reset_url,
    )
    return subject, body, html_body


def _build_password_changed_content() -> tuple[str, str, str]:
    subject = "Your DocuCentral password was changed"
    body = (
        "Your DocuCentral account password was recently changed.\n\n"
        "If you made this change, no further action is needed.\n"
        "If you did not initiate this change, please contact your administrator "
        "immediately and reset your password."
    )
    html_body = _render_docucentral_email_html(
        heading=subject,
        intro=(
            "Your DocuCentral account password was recently changed. "
            "If you did not initiate this change, please contact your administrator "
            "immediately and reset your password."
        ),
        cta_label="Sign in to DocuCentral",
        cta_url="/login",
    )
    return subject, body, html_body


def _build_organization_invite_content(
    *,
    organization_name: str,
    role: str,
    invite_url: str,
) -> tuple[str, str, str]:
    subject = f"Invitation to join {organization_name} on DocuCentral"
    body = (
        f"You have been invited to join {organization_name} as '{role}' on DocuCentral.\n\n"
        f"Accept invitation: {invite_url}\n"
    )
    html_body = _render_docucentral_email_html(
        heading=f"Invitation to join {organization_name}",
        intro=f"You have been invited to join {organization_name} as '{role}' on DocuCentral.",
        cta_label="Accept Invitation",
        cta_url=invite_url,
    )
    return subject, body, html_body


class EmailProvider(Protocol):
    """Protocol for transactional email delivery (console in dev, SMTP in prod)."""

    async def send_password_reset(
        self, to_email: str, reset_url: str, *, ttl_minutes: int = 20
    ) -> None: ...

    async def send_password_changed(self, to_email: str) -> None: ...

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None: ...


class ConsoleEmailProvider:
    """Development email provider storing up to 200 messages in bounded RAM.

    Security: Never writes raw reset or invite tokens to application logs or DB.
    """

    def __init__(self, *, max_messages: int = DEV_OUTBOX_MAX_MESSAGES) -> None:
        self.outbox: deque[EmailMessage] = deque(maxlen=max_messages)

    async def send_password_reset(
        self, to_email: str, reset_url: str, *, ttl_minutes: int = 20
    ) -> None:
        subject, body, html_body = _build_password_reset_content(reset_url, ttl_minutes=ttl_minutes)
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject=subject,
                reset_url=reset_url,
                action_url=reset_url,
                kind="password_reset",
                body=body,
                html_body=html_body,
            )
        )
        logger.info("password_reset_dispatched", recipient=mask_email(to_email), provider="console")

    async def send_password_changed(self, to_email: str) -> None:
        subject, body, html_body = _build_password_changed_content()
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject=subject,
                kind="password_changed",
                body=body,
                html_body=html_body,
            )
        )
        logger.info(
            "password_changed_dispatched", recipient=mask_email(to_email), provider="console"
        )

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None:
        subject, body, html_body = _build_organization_invite_content(
            organization_name=organization_name,
            role=role,
            invite_url=invite_url,
        )
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject=subject,
                action_url=invite_url,
                kind="organization_invite",
                body=body,
                html_body=html_body,
            )
        )
        logger.info(
            "organization_invite_dispatched",
            recipient=mask_email(to_email),
            role=role,
            provider="console",
        )


class SMTPEmailProvider:
    """SMTP transactional email adapter (executes blocking socket IO in a worker thread)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _render_html(self, *, heading: str, intro: str, cta_label: str, cta_url: str) -> str:
        return _render_docucentral_email_html(
            heading=heading,
            intro=intro,
            cta_label=cta_label,
            cta_url=cta_url,
        )

    def _send_sync(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        html_body: str | None = None,
    ) -> None:
        if not self.settings.smtp_host or not self.settings.smtp_from_email.strip():
            raise RuntimeError("SMTP host and sender address must be configured.")
        msg = MIMEEMessage()
        msg["From"] = self.settings.smtp_from_email
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")

        if self.settings.smtp_use_tls:
            tls_context = ssl.create_default_context()
            if self.settings.smtp_port == 465:
                with smtplib.SMTP_SSL(
                    self.settings.smtp_host,
                    self.settings.smtp_port,
                    timeout=_SMTP_SOCKET_TIMEOUT_SECONDS,
                    context=tls_context,
                ) as smtp:
                    if self.settings.smtp_username and self.settings.smtp_password:
                        smtp.login(self.settings.smtp_username, self.settings.smtp_password)
                    smtp.send_message(msg)
                return

        with smtplib.SMTP(
            self.settings.smtp_host,
            self.settings.smtp_port,
            timeout=_SMTP_SOCKET_TIMEOUT_SECONDS,
        ) as smtp:
            if self.settings.smtp_use_tls:
                smtp.starttls(context=ssl.create_default_context())
            if self.settings.smtp_username and self.settings.smtp_password:
                smtp.login(self.settings.smtp_username, self.settings.smtp_password)
            smtp.send_message(msg)

    async def _send_async(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        html_body: str | None = None,
    ) -> None:
        # Bound how long the coroutine waits; socket timeout=15 lets the worker thread unwind.
        await asyncio.wait_for(
            asyncio.to_thread(
                self._send_sync,
                to_email=to_email,
                subject=subject,
                body=body,
                html_body=html_body,
            ),
            timeout=_SMTP_ASYNC_WAIT_SECONDS,
        )

    async def send_password_reset(
        self, to_email: str, reset_url: str, *, ttl_minutes: int = 20
    ) -> None:
        subject, body, html_body = _build_password_reset_content(reset_url, ttl_minutes=ttl_minutes)
        await self._send_async(
            to_email=to_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        logger.info("password_reset_dispatched", recipient=mask_email(to_email), provider="smtp")

    async def send_password_changed(self, to_email: str) -> None:
        subject, body, html_body = _build_password_changed_content()
        await self._send_async(
            to_email=to_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        logger.info("password_changed_dispatched", recipient=mask_email(to_email), provider="smtp")

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None:
        subject, body, html_body = _build_organization_invite_content(
            organization_name=organization_name,
            role=role,
            invite_url=invite_url,
        )
        await self._send_async(
            to_email=to_email,
            subject=subject,
            body=body,
            html_body=html_body,
        )
        logger.info(
            "organization_invite_dispatched",
            recipient=mask_email(to_email),
            role=role,
            provider="smtp",
        )


_dev_email_provider = ConsoleEmailProvider()


def get_email_provider(settings: Settings | None = None) -> EmailProvider:
    """Return configured EmailProvider (console outbox in dev/test, SMTP when configured)."""
    if settings is not None and settings.email_provider == "smtp" and settings.smtp_host:
        return SMTPEmailProvider(settings)
    return _dev_email_provider


def get_dev_outbox() -> deque[EmailMessage]:
    """Return bounded in-memory outbox for local development and tests."""
    return _dev_email_provider.outbox

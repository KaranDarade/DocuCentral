"""Email provider abstraction for password resets and organization invitations."""

import asyncio
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage as MIMEEMessage
from typing import Protocol

import structlog

from app.core.config import Settings

logger = structlog.get_logger("docucentral.email")


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    reset_url: str = ""
    action_url: str = ""
    kind: str = "password_reset"


class EmailProvider(Protocol):
    """Protocol for transactional email delivery (console in dev, SMTP in prod)."""

    async def send_password_reset(self, to_email: str, reset_url: str) -> None: ...

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None: ...


class ConsoleEmailProvider:
    """Development email provider storing messages in an in-memory outbox.

    Security: Never writes raw reset or invite tokens to application logs.
    """

    def __init__(self) -> None:
        self.outbox: list[EmailMessage] = []

    async def send_password_reset(self, to_email: str, reset_url: str) -> None:
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject="Reset your DocuCentral password",
                reset_url=reset_url,
                action_url=reset_url,
                kind="password_reset",
            )
        )
        logger.info("password_reset_dispatched", recipient=to_email, provider="console")

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None:
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject=f"Invitation to join {organization_name} on DocuCentral",
                action_url=invite_url,
                kind="organization_invite",
            )
        )
        logger.info(
            "organization_invite_dispatched",
            recipient=to_email,
            role=role,
            provider="console",
        )


class SMTPEmailProvider:
    """SMTP transactional email adapter (executes blocking socket IO in a worker thread)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _send_sync(self, *, to_email: str, subject: str, body: str) -> None:
        if not self.settings.smtp_host:
            raise RuntimeError("SMTP host is not configured.")
        msg = MIMEEMessage()
        msg["From"] = self.settings.smtp_from_email
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as smtp:
            if self.settings.smtp_use_tls:
                smtp.starttls()
            if self.settings.smtp_username and self.settings.smtp_password:
                smtp.login(self.settings.smtp_username, self.settings.smtp_password)
            smtp.send_message(msg)

    async def send_password_reset(self, to_email: str, reset_url: str) -> None:
        body = (
            "A password reset was requested for your DocuCentral account.\n\n"
            f"Reset link: {reset_url}\n\n"
            "If you did not request this, you can safely ignore this message."
        )
        await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject="Reset your DocuCentral password",
            body=body,
        )
        logger.info("password_reset_dispatched", recipient=to_email, provider="smtp")

    async def send_organization_invite(
        self,
        to_email: str,
        *,
        organization_name: str,
        role: str,
        invite_url: str,
    ) -> None:
        body = (
            f"You have been invited to join {organization_name} as '{role}' on DocuCentral.\n\n"
            f"Accept invitation: {invite_url}\n"
        )
        await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject=f"Invitation to join {organization_name} on DocuCentral",
            body=body,
        )
        logger.info(
            "organization_invite_dispatched",
            recipient=to_email,
            role=role,
            provider="smtp",
        )


_dev_email_provider = ConsoleEmailProvider()


def get_email_provider(settings: Settings | None = None) -> EmailProvider:
    """Return configured EmailProvider (console outbox in dev/test, SMTP when configured)."""
    if settings is not None and settings.email_provider == "smtp" and settings.smtp_host:
        return SMTPEmailProvider(settings)
    return _dev_email_provider


def get_dev_outbox() -> list[EmailMessage]:
    """Return in-memory outbox for local development and tests."""
    return _dev_email_provider.outbox

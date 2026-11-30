"""Email provider abstraction for password reset (D5)."""

from dataclasses import dataclass
from typing import Protocol

import structlog

logger = structlog.get_logger("docucentral.email")


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    reset_url: str


class EmailProvider(Protocol):
    """Protocol for transactional email delivery (console in dev, SMTP/Resend in prod)."""

    async def send_password_reset(self, to_email: str, reset_url: str) -> None: ...


class ConsoleEmailProvider:
    """Development email provider storing messages in an in-memory outbox.

    Security: Never writes raw reset tokens or reset URLs to application logs.
    """

    def __init__(self) -> None:
        self.outbox: list[EmailMessage] = []

    async def send_password_reset(self, to_email: str, reset_url: str) -> None:
        self.outbox.append(
            EmailMessage(
                to=to_email,
                subject="Reset your DocuCentral password",
                reset_url=reset_url,
            )
        )
        logger.info("password_reset_dispatched", recipient=to_email, provider="console")


_dev_email_provider = ConsoleEmailProvider()


def get_email_provider() -> ConsoleEmailProvider:
    """Return the configured EmailProvider (console dev outbox in Phase 1)."""
    return _dev_email_provider

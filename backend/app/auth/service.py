"""Authentication business logic."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.email import EmailProvider, get_email_provider, mask_email
from app.auth.models import Session, User
from app.auth.repository import AuthRepository
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ConflictError, NotFoundError
from app.core.security import (
    generate_token,
    hash_password,
    hash_token,
    needs_rehash,
    verify_password,
)
from app.organizations.models import OrganizationMember

logger = structlog.get_logger("docucentral.auth")


class AuthService:
    """Handles registration, login, session lifecycle, org switching, and password reset."""

    def __init__(self, settings: Settings, email_provider: EmailProvider | None = None) -> None:
        self.settings = settings
        self.email_provider = email_provider or get_email_provider(settings)

    def _compute_expiries(self, now: datetime) -> tuple[datetime, datetime]:
        absolute_exp = now + timedelta(hours=self.settings.session_absolute_expiry_hours)
        idle_exp = min(now + timedelta(hours=self.settings.session_idle_expiry_hours), absolute_exp)
        return idle_exp, absolute_exp

    async def register(
        self,
        db: AsyncSession,
        *,
        email: str,
        full_name: str,
        password: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[User, Session, str]:
        existing = await AuthRepository.get_user_by_email(db, email)
        if existing is not None:
            raise ConflictError("An account with this email already exists.", code="email_exists")

        user = await AuthRepository.create_user(
            db,
            email=email,
            full_name=full_name,
            password_hash=hash_password(password),
        )
        raw_token = generate_token(32)
        now = datetime.now(UTC)
        idle_exp, abs_exp = self._compute_expiries(now)
        session = await AuthRepository.create_session(
            db,
            user_id=user.id,
            token_hash=hash_token(raw_token),
            active_organization_id=None,
            ip_address=ip_address,
            user_agent=user_agent,
            idle_expires_at=idle_exp,
            absolute_expires_at=abs_exp,
        )
        return user, session, raw_token

    async def login(
        self,
        db: AsyncSession,
        *,
        email: str,
        password: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[User, Session, str]:
        user = await AuthRepository.get_user_by_email(db, email)
        if user is None or not verify_password(password, user.password_hash):
            raise AuthenticationError("Invalid email or password.")
        if not user.is_active:
            raise AuthenticationError("Account is disabled.")

        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)

        from app.organizations.models import Organization

        # Default active organization: user's earliest active membership if any
        org_stmt = (
            select(OrganizationMember.organization_id)
            .join(Organization, Organization.id == OrganizationMember.organization_id)
            .where(
                OrganizationMember.user_id == user.id,
                Organization.lifecycle_status == "active",
                Organization.deactivated_at.is_(None),
            )
            .order_by(OrganizationMember.created_at.asc())
            .limit(1)
        )
        default_org_id = (await db.execute(org_stmt)).scalar_one_or_none()

        raw_token = generate_token(32)
        now = datetime.now(UTC)
        idle_exp, abs_exp = self._compute_expiries(now)
        session = await AuthRepository.create_session(
            db,
            user_id=user.id,
            token_hash=hash_token(raw_token),
            active_organization_id=default_org_id,
            ip_address=ip_address,
            user_agent=user_agent,
            idle_expires_at=idle_exp,
            absolute_expires_at=abs_exp,
        )
        return user, session, raw_token

    async def validate_session(self, db: AsyncSession, raw_token: str) -> tuple[User, Session]:
        row = await AuthRepository.get_session_with_user(db, hash_token(raw_token))
        if row is None:
            raise AuthenticationError("Invalid or expired session.")

        sess, user = row
        now = datetime.now(UTC)
        if not user.is_active:
            await AuthRepository.delete_session_by_id(db, sess.id)
            raise AuthenticationError("Account is disabled.")

        if now >= sess.absolute_expires_at or now >= sess.idle_expires_at:
            await AuthRepository.delete_session_by_id(db, sess.id)
            await db.commit()
            raise AuthenticationError("Session expired.")

        # Throttled sliding idle-window update (avoids write amplification)
        elapsed_since_touch = (now - sess.last_seen_at).total_seconds()
        if elapsed_since_touch >= self.settings.session_idle_touch_interval_seconds:
            sess.last_seen_at = now
            sess.idle_expires_at = min(
                now + timedelta(hours=self.settings.session_idle_expiry_hours),
                sess.absolute_expires_at,
            )

        return user, sess

    async def logout(self, db: AsyncSession, session_id: UUID) -> None:
        await AuthRepository.delete_session_by_id(db, session_id)

    async def logout_all(self, db: AsyncSession, user_id: UUID) -> None:
        await AuthRepository.delete_all_user_sessions(db, user_id)

    async def switch_organization(
        self,
        db: AsyncSession,
        *,
        user: User,
        current_session: Session,
        target_org_id: UUID,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Session, str]:
        """Verify membership and rotate session token with updated active_organization_id."""
        from app.organizations.models import Organization

        stmt = (
            select(OrganizationMember)
            .join(Organization, Organization.id == OrganizationMember.organization_id)
            .where(
                OrganizationMember.organization_id == target_org_id,
                OrganizationMember.user_id == user.id,
                Organization.lifecycle_status == "active",
                Organization.deactivated_at.is_(None),
            )
        )
        membership = (await db.execute(stmt)).scalar_one_or_none()
        if membership is None:
            raise NotFoundError("Organization not found.")

        await AuthRepository.delete_session_by_id(db, current_session.id)
        raw_token = generate_token(32)
        now = datetime.now(UTC)
        idle_exp = min(
            now + timedelta(hours=self.settings.session_idle_expiry_hours),
            current_session.absolute_expires_at,
        )
        new_session = await AuthRepository.create_session(
            db,
            user_id=user.id,
            token_hash=hash_token(raw_token),
            active_organization_id=target_org_id,
            ip_address=ip_address,
            user_agent=user_agent,
            idle_expires_at=idle_exp,
            absolute_expires_at=current_session.absolute_expires_at,
        )
        return new_session, raw_token

    async def request_password_reset(self, db: AsyncSession, email: str) -> None:
        """Issue a single-use reset token if the user exists (anti-enumeration)."""
        user = await AuthRepository.get_user_by_email(db, email)
        if user is None or not user.is_active:
            return

        await AuthRepository.invalidate_unused_reset_tokens(db, user.id)
        raw_token = generate_token(32)
        expires_at = datetime.now(UTC) + timedelta(minutes=self.settings.password_reset_ttl_minutes)
        await AuthRepository.create_reset_token(
            db,
            user_id=user.id,
            token_hash=hash_token(raw_token),
            expires_at=expires_at,
        )
        # Commit token to PostgreSQL before dispatching external email.
        await db.commit()

        reset_url = f"{self.settings.frontend_url}/reset-password?token={raw_token}"
        try:
            await self.email_provider.send_password_reset(
                user.email,
                reset_url,
                ttl_minutes=self.settings.password_reset_ttl_minutes,
            )
        except Exception as exc:
            logger.error(
                "password_reset_email_failed",
                recipient=mask_email(user.email),
                error_type=type(exc).__name__,
            )

    async def confirm_password_reset(
        self, db: AsyncSession, *, raw_token: str, new_password: str
    ) -> None:
        """Consume reset token atomically, update password, and revoke all user sessions."""
        user_id = await AuthRepository.consume_reset_token(db, hash_token(raw_token))
        if user_id is None:
            raise AuthenticationError("Invalid or expired password reset token.")

        user = await AuthRepository.get_user_by_id(db, user_id)
        if user is None:
            raise AuthenticationError("Invalid or expired password reset token.")

        user.password_hash = hash_password(new_password)
        await AuthRepository.delete_all_user_sessions(db, user.id)
        await db.commit()

        try:
            await self.email_provider.send_password_changed(user.email)
        except Exception as exc:
            logger.warning(
                "password_changed_notification_failed",
                recipient=mask_email(user.email),
                error_type=type(exc).__name__,
            )

    async def update_profile(self, db: AsyncSession, *, user: User, full_name: str) -> User:
        user.full_name = full_name.strip()
        await db.flush()
        return user

    async def change_password(
        self,
        db: AsyncSession,
        *,
        user: User,
        current_session: Session,
        current_password: str,
        new_password: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[Session, str]:
        """Verify current password, rotate password & current session, revoke other sessions."""
        if not verify_password(current_password, user.password_hash):
            raise AuthenticationError("Current password is incorrect.")

        user.password_hash = hash_password(new_password)
        await AuthRepository.delete_all_user_sessions(db, user.id)

        raw_token = generate_token(32)
        now = datetime.now(UTC)
        idle_exp, abs_exp = self._compute_expiries(now)
        new_session = await AuthRepository.create_session(
            db,
            user_id=user.id,
            token_hash=hash_token(raw_token),
            active_organization_id=current_session.active_organization_id,
            ip_address=ip_address,
            user_agent=user_agent,
            idle_expires_at=idle_exp,
            absolute_expires_at=abs_exp,
        )
        return new_session, raw_token

    async def list_sessions(self, db: AsyncSession, *, user_id: UUID) -> list[Session]:
        return await AuthRepository.list_active_user_sessions(db, user_id, now=datetime.now(UTC))

    async def revoke_session(self, db: AsyncSession, *, user_id: UUID, session_id: UUID) -> None:
        deleted = await AuthRepository.delete_user_session_by_id(
            db, user_id=user_id, session_id=session_id
        )
        if deleted == 0:
            raise NotFoundError("Session not found.")

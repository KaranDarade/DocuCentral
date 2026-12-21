"""Database repository for users, sessions, and password reset tokens."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import PasswordResetToken, Session, User


class AuthRepository:
    """Data-access layer for auth entities."""

    @staticmethod
    async def get_user_by_email(
        session: AsyncSession, email: str, *, for_update: bool = False
    ) -> User | None:
        stmt = select(User).where(User.email == email.lower())
        if for_update:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def get_user_by_id(
        session: AsyncSession, user_id: UUID, *, for_update: bool = False
    ) -> User | None:
        stmt = select(User).where(User.id == user_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def create_user(
        session: AsyncSession,
        *,
        email: str,
        full_name: str,
        password_hash: str,
    ) -> User:
        user = User(
            email=email.lower(),
            full_name=full_name.strip(),
            password_hash=password_hash,
        )
        session.add(user)
        await session.flush()
        return user

    @staticmethod
    async def create_session(
        session: AsyncSession,
        *,
        user_id: UUID,
        token_hash: str,
        active_organization_id: UUID | None,
        ip_address: str | None,
        user_agent: str | None,
        idle_expires_at: datetime,
        absolute_expires_at: datetime,
    ) -> Session:
        sess = Session(
            user_id=user_id,
            token_hash=token_hash,
            active_organization_id=active_organization_id,
            ip_address=ip_address[:64] if ip_address is not None else None,
            user_agent=user_agent[:512] if user_agent is not None else None,
            idle_expires_at=idle_expires_at,
            absolute_expires_at=absolute_expires_at,
        )
        session.add(sess)
        await session.flush()
        return sess

    @staticmethod
    async def get_session_with_user(
        session: AsyncSession, token_hash: str
    ) -> tuple[Session, User] | None:
        stmt = (
            select(Session, User)
            .join(User, User.id == Session.user_id)
            .where(Session.token_hash == token_hash)
        )
        row = (await session.execute(stmt)).first()
        if row is None:
            return None
        return row[0], row[1]

    @staticmethod
    async def list_active_user_sessions(
        session: AsyncSession, user_id: UUID, *, now: datetime
    ) -> list[Session]:
        stmt = (
            select(Session)
            .where(
                Session.user_id == user_id,
                Session.idle_expires_at > now,
                Session.absolute_expires_at > now,
            )
            .order_by(Session.last_seen_at.desc())
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def delete_user_session_by_id(
        session: AsyncSession, *, user_id: UUID, session_id: UUID
    ) -> int:
        res = await session.execute(
            delete(Session).where(Session.user_id == user_id, Session.id == session_id)
        )
        return int(res.rowcount or 0)  # type: ignore[attr-defined]

    @staticmethod
    async def delete_other_user_sessions(
        session: AsyncSession, *, user_id: UUID, keep_session_id: UUID
    ) -> None:
        await session.execute(
            delete(Session).where(Session.user_id == user_id, Session.id != keep_session_id)
        )

    @staticmethod
    async def delete_session_by_id(session: AsyncSession, session_id: UUID) -> int:
        res = await session.execute(delete(Session).where(Session.id == session_id))
        return int(res.rowcount or 0)  # type: ignore[attr-defined]

    @staticmethod
    async def delete_all_user_sessions(session: AsyncSession, user_id: UUID) -> None:
        await session.execute(delete(Session).where(Session.user_id == user_id))

    @staticmethod
    async def invalidate_unused_reset_tokens(session: AsyncSession, user_id: UUID) -> None:
        now = datetime.now(UTC)
        await session.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
            .values(used_at=now)
        )

    @staticmethod
    async def create_reset_token(
        session: AsyncSession,
        *,
        user_id: UUID,
        token_hash: str,
        expires_at: datetime,
    ) -> PasswordResetToken:
        prt = PasswordResetToken(
            user_id=user_id,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        session.add(prt)
        await session.flush()
        return prt

    @staticmethod
    async def get_user_id_by_reset_token_hash(
        session: AsyncSession, token_hash: str
    ) -> UUID | None:
        """Read unexpired, unused reset token's user_id without mutating it."""
        now = datetime.now(UTC)
        stmt = select(PasswordResetToken.user_id).where(
            PasswordResetToken.token_hash == token_hash,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > now,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def consume_reset_token(session: AsyncSession, token_hash: str) -> UUID | None:
        """Atomically consume a single-use, unexpired password reset token."""
        now = datetime.now(UTC)
        stmt = (
            update(PasswordResetToken)
            .where(
                PasswordResetToken.token_hash == token_hash,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(PasswordResetToken.user_id)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

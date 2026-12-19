import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pwdlib import PasswordHash
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models import AccountStatus, OtpChallenge, RefreshToken, User, UserRole

password_hasher = PasswordHash.recommended()
bearer_scheme = HTTPBearer(auto_error=True)


def hash_password(password: str) -> str:
    return password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return password_hasher.verify(password, password_hash)


def generate_otp_code() -> str:
    """Generate a cryptographically random 6-digit numeric OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(phone: str, purpose: str, otp: str) -> str:
    msg = f"otp:{phone}:{purpose}:{otp}".encode()
    return hmac.new(settings.jwt_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_otp_hash(phone: str, purpose: str, otp: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(phone, purpose, otp), expected_hash)


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_refresh_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_refresh_token(raw)


def create_access_token(user_id: uuid.UUID, role: UserRole) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "role": role.value,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.access_token_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


async def issue_refresh_token(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> tuple[str, RefreshToken]:
    issued_at = now or datetime.now(UTC)
    raw_token, token_hash = generate_refresh_token()
    record = RefreshToken(
        user_id=user_id,
        token_hash=token_hash,
        expires_at=issued_at + timedelta(days=settings.refresh_token_expire_days),
    )
    db.add(record)
    await db.flush()
    return raw_token, record


async def revoke_all_user_refresh_tokens(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    revoked_at = now or datetime.now(UTC)
    res = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=revoked_at)
        .returning(RefreshToken.id)
    )
    return len(res.scalars().all())


async def purge_expired_auth_artifacts(
    db: AsyncSession,
    *,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Delete expired OTP challenges and expired refresh tokens; called by arq cron."""
    cutoff = now_utc or datetime.now(UTC)
    otp_res = await db.execute(
        delete(OtpChallenge)
        .where(OtpChallenge.expires_at <= cutoff)
        .returning(OtpChallenge.id)
    )
    rt_res = await db.execute(
        delete(RefreshToken)
        .where(RefreshToken.expires_at <= cutoff)
        .returning(RefreshToken.id)
    )
    return {
        "expired_otps_purged": len(otp_res.scalars().all()),
        "expired_refresh_tokens_purged": len(rt_res.scalars().all()),
    }


async def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    try:
        payload = jwt.decode(
            creds.credentials, settings.jwt_secret, algorithms=[settings.jwt_algorithm]
        )
        user_id = uuid.UUID(payload["sub"])
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
        ) from exc

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user or user.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Account inactive or not found"
        )
    return user


def require_roles(*allowed_roles: UserRole):
    async def _guard(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role.value}' is not permitted for this action",
            )
        return user

    return _guard
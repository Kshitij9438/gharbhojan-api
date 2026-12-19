import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    generate_otp_code,
    get_current_user,
    hash_otp,
    hash_password,
    hash_refresh_token,
    issue_refresh_token,
    require_roles,
    revoke_all_user_refresh_tokens,
    verify_otp_hash,
    verify_password,
)
from app.integrations import ProviderError, get_sms_provider
from app.models import (
    AccountStatus,
    CustomerAddress,
    OtpChallenge,
    OtpPurpose,
    RefreshToken,
    User,
    UserRole,
)
from app.schemas.patch3 import UserProfileUpdate
from app.schemas.slice1 import (
    AddressCreate,
    AddressOut,
    AddressUpdate,
    LoginRequest,
    LogoutRequest,
    OtpRequest,
    OtpRequestResponse,
    OtpVerifyRequest,
    RefreshTokenRequest,
    RegisterRequest,
    TokenResponse,
    UserOut,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, db: AsyncSession = Depends(get_db)):
    if body.role not in (UserRole.CUSTOMER, UserRole.KITCHEN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customer and kitchen accounts can self-register",
        )

    existing = (await db.execute(select(User).where(User.phone == body.phone))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Phone number already registered")

    if body.email is not None:
        email_conflict = (await db.execute(select(User).where(User.email == body.email))).scalar_one_or_none()
        if email_conflict:
            raise HTTPException(status_code=409, detail="Email is already registered")

    user = User(
        full_name=body.full_name,
        phone=body.phone,
        email=body.email,
        role=body.role,
        password_hash=hash_password(body.password),
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc

    refresh_token, _ = await issue_refresh_token(db, user_id=user.id)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc

    await db.refresh(user)
    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=refresh_token,
        user=UserOut.model_validate(user),
    )


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, db: AsyncSession = Depends(get_db)):
    user = (await db.execute(select(User).where(User.phone == body.phone))).scalar_one_or_none()
    if not user or not user.password_hash or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid phone or password")
    if user.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Account is {user.status.value} and cannot sign in",
        )

    refresh_token, _ = await issue_refresh_token(db, user_id=user.id)
    await db.commit()
    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=refresh_token,
        user=UserOut.model_validate(user),
    )


@router.post("/otp/request", response_model=OtpRequestResponse)
async def request_phone_otp(body: OtpRequest, db: AsyncSession = Depends(get_db)):
    """OQ-013: Issue a 6-digit HMAC-hashed SMS OTP with per-phone resend cooldown."""
    phone = body.phone.strip()
    now = datetime.now(UTC)

    existing_user = (await db.execute(select(User).where(User.phone == phone))).scalar_one_or_none()
    if body.purpose == OtpPurpose.LOGIN:
        if not existing_user:
            raise HTTPException(status_code=404, detail="No account registered with this phone number")
        if existing_user.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Account is {existing_user.status.value} and cannot sign in",
            )
    else:
        if existing_user:
            raise HTTPException(status_code=409, detail="Phone number already registered")

    latest = (
        await db.execute(
            select(OtpChallenge)
            .where(OtpChallenge.phone == phone, OtpChallenge.purpose == body.purpose)
            .order_by(OtpChallenge.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is not None:
        cooldown_until = latest.created_at + timedelta(seconds=settings.otp_cooldown_seconds)
        if now < cooldown_until:
            retry_after = max(1, int((cooldown_until - now).total_seconds()) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Please wait {retry_after}s before requesting another OTP",
                headers={"Retry-After": str(retry_after)},
            )

    otp_code = generate_otp_code()
    ttl_minutes = max(1, settings.otp_ttl_seconds // 60)

    try:
        sms_result = await get_sms_provider().send_otp(
            phone=phone,
            otp=otp_code,
            purpose=body.purpose.value,
            ttl_minutes=ttl_minutes,
        )
    except ProviderError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"SMS provider unavailable: {exc.message}",
        ) from exc

    # Invalidate any prior unconsumed challenges for this phone + purpose
    await db.execute(
        update(OtpChallenge)
        .where(
            OtpChallenge.phone == phone,
            OtpChallenge.purpose == body.purpose,
            OtpChallenge.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    db.add(
        OtpChallenge(
            phone=phone,
            purpose=body.purpose,
            otp_hash=hash_otp(phone, body.purpose.value, otp_code),
            attempts=0,
            max_attempts=settings.otp_max_attempts,
            expires_at=now + timedelta(seconds=settings.otp_ttl_seconds),
        )
    )
    await db.commit()

    return OtpRequestResponse(
        phone=phone,
        purpose=body.purpose,
        expires_in=settings.otp_ttl_seconds,
        cooldown_seconds=settings.otp_cooldown_seconds,
        provider=sms_result.provider,
    )


@router.post("/otp/verify", response_model=TokenResponse)
async def verify_phone_otp(body: OtpVerifyRequest, db: AsyncSession = Depends(get_db)):
    """OQ-013: Verify single-use SMS OTP under row lock, verify phone, and issue JWT + refresh token."""
    phone = body.phone.strip()
    now = datetime.now(UTC)

    challenge = (
        await db.execute(
            select(OtpChallenge)
            .where(
                OtpChallenge.phone == phone,
                OtpChallenge.purpose == body.purpose,
                OtpChallenge.consumed_at.is_(None),
            )
            .order_by(OtpChallenge.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if challenge is None:
        raise HTTPException(status_code=401, detail="Invalid or expired OTP")

    if now > challenge.expires_at:
        challenge.consumed_at = now
        await db.commit()
        raise HTTPException(status_code=401, detail="OTP has expired; please request a new one")

    if challenge.attempts >= challenge.max_attempts:
        challenge.consumed_at = now
        await db.commit()
        raise HTTPException(status_code=401, detail="Maximum OTP attempts exceeded; please request a new one")

    if not verify_otp_hash(phone, body.purpose.value, body.otp, challenge.otp_hash):
        challenge.attempts += 1
        if challenge.attempts >= challenge.max_attempts:
            challenge.consumed_at = now
        await db.commit()
        raise HTTPException(status_code=401, detail="Invalid OTP")

    if body.purpose == OtpPurpose.REGISTER:
        if body.role not in (UserRole.CUSTOMER, UserRole.KITCHEN):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only customer and kitchen accounts can self-register",
            )
        if not body.full_name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="full_name is required when registering with OTP",
            )
        existing = (await db.execute(select(User).where(User.phone == phone))).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=409, detail="Phone number already registered")
        if body.email is not None:
            email_conflict = (
                await db.execute(select(User).where(User.email == body.email))
            ).scalar_one_or_none()
            if email_conflict:
                raise HTTPException(status_code=409, detail="Email is already registered")

        user = User(
            full_name=body.full_name,
            phone=phone,
            phone_verified_at=now,
            email=body.email,
            role=body.role,
            password_hash=None,
        )
        db.add(user)
        try:
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc
    else:
        found_user = (await db.execute(select(User).where(User.phone == phone))).scalar_one_or_none()
        if not found_user:
            raise HTTPException(status_code=404, detail="No account registered with this phone number")
        if found_user.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Account is {found_user.status.value} and cannot sign in",
            )
        if found_user.phone_verified_at is None:
            found_user.phone_verified_at = now
        user = found_user

    challenge.consumed_at = now
    refresh_token, _ = await issue_refresh_token(db, user_id=user.id, now=now)
    await db.commit()
    await db.refresh(user)
    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=refresh_token,
        user=UserOut.model_validate(user),
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_session(body: RefreshTokenRequest, db: AsyncSession = Depends(get_db)):
    """OQ-013: Rotate refresh token and revoke all user sessions on reuse detection."""
    now = datetime.now(UTC)
    token_hash = hash_refresh_token(body.refresh_token)
    token_row = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if token_row is None:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    if token_row.revoked_at is not None:
        # Possible token theft / replay: revoke every active session for this user
        await revoke_all_user_refresh_tokens(db, user_id=token_row.user_id, now=now)
        await db.commit()
        raise HTTPException(
            status_code=401,
            detail="Refresh token was already used or revoked; all sessions revoked",
        )

    if now >= token_row.expires_at:
        token_row.revoked_at = now
        await db.commit()
        raise HTTPException(status_code=401, detail="Refresh token has expired")

    user = (await db.execute(select(User).where(User.id == token_row.user_id))).scalar_one_or_none()
    if not user or user.status != AccountStatus.ACTIVE:
        await revoke_all_user_refresh_tokens(db, user_id=token_row.user_id, now=now)
        await db.commit()
        raise HTTPException(status_code=401, detail="Account inactive or not found")

    new_raw, new_row = await issue_refresh_token(db, user_id=user.id, now=now)
    token_row.revoked_at = now
    token_row.replaced_by_token_id = new_row.id
    await db.commit()

    return TokenResponse(
        access_token=create_access_token(user.id, user.role),
        refresh_token=new_raw,
        user=UserOut.model_validate(user),
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    body: LogoutRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """OQ-013: Revoke the caller's refresh token."""
    token_hash = hash_refresh_token(body.refresh_token)
    token_row = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash, RefreshToken.user_id == user.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if token_row is not None and token_row.revoked_at is None:
        token_row.revoked_at = datetime.now(UTC)
        await db.commit()


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)):
    return user


@router.patch("/me", response_model=UserOut)
async def update_my_profile(
    body: UserProfileUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """FR-006 & FR-092: Update profile details and notification preferences."""
    updates = body.model_dump(exclude_unset=True)
    if "email" in updates and updates["email"] is not None and updates["email"] != user.email:
        conflict = (
            await db.execute(select(User).where(User.email == updates["email"], User.id != user.id))
        ).scalar_one_or_none()
        if conflict:
            raise HTTPException(status_code=409, detail="Email is already in use")

    for field, value in updates.items():
        setattr(user, field, value)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Email is already in use") from exc

    await db.refresh(user)
    return user


@router.post("/addresses", response_model=AddressOut, status_code=status.HTTP_201_CREATED)
async def add_address(
    body: AddressCreate,
    user: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    addr = CustomerAddress(user_id=user.id, **body.model_dump())
    db.add(addr)
    await db.commit()
    await db.refresh(addr)
    return addr


@router.get("/addresses", response_model=list[AddressOut])
async def list_addresses(
    user: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(select(CustomerAddress).where(CustomerAddress.user_id == user.id))
    ).scalars().all()
    return list(rows)


@router.patch("/addresses/{address_id}", response_model=AddressOut)
async def update_address(
    address_id: uuid.UUID,
    body: AddressUpdate,
    user: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """FR-005: Edit a saved customer delivery address."""
    addr = (
        await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.id == address_id, CustomerAddress.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if not addr:
        raise HTTPException(status_code=404, detail="Address not found")

    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(addr, field, value)
    await db.commit()
    await db.refresh(addr)
    return addr


@router.delete("/addresses/{address_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_address(
    address_id: uuid.UUID,
    user: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    """FR-005: Delete a saved customer delivery address."""
    addr = (
        await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.id == address_id, CustomerAddress.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if not addr:
        raise HTTPException(status_code=404, detail="Address not found")

    await db.delete(addr)
    await db.commit()
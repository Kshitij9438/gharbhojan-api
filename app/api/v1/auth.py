import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import (
    create_access_token,
    get_current_user,
    hash_password,
    require_roles,
    verify_password,
)
from app.models import AccountStatus, CustomerAddress, User, UserRole
from app.schemas.patch3 import UserProfileUpdate
from app.schemas.slice1 import (
    AddressCreate,
    AddressOut,
    AddressUpdate,
    LoginRequest,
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
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Phone number or email is already registered") from exc

    await db.refresh(user)
    return TokenResponse(access_token=create_access_token(user.id, user.role), user=UserOut.model_validate(user))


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

    return TokenResponse(access_token=create_access_token(user.id, user.role), user=UserOut.model_validate(user))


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
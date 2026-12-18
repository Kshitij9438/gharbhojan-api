import uuid
from enum import StrEnum

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.security import get_current_user
from app.integrations import get_storage_provider
from app.models import User, UserRole

router = APIRouter(prefix="/uploads", tags=["uploads"])


class UploadPurpose(StrEnum):
    VERIFICATION_DOCUMENT = "verification_document"
    KITCHEN_COVER = "kitchen_cover"
    MENU_ITEM_PHOTO = "menu_item_photo"
    REVIEW_PHOTO = "review_photo"


_CONTENT_TYPE_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}

_PURPOSE_RULES: dict[UploadPurpose, tuple[set[UserRole], set[str], int, str]] = {
    UploadPurpose.VERIFICATION_DOCUMENT: (
        {UserRole.KITCHEN},
        {"image/jpeg", "image/png", "image/webp", "application/pdf"},
        10 * 1024 * 1024,  # 10 MB
        "private/verification",
    ),
    UploadPurpose.KITCHEN_COVER: (
        {UserRole.KITCHEN},
        {"image/jpeg", "image/png", "image/webp"},
        5 * 1024 * 1024,  # 5 MB
        "public/kitchens/covers",
    ),
    UploadPurpose.MENU_ITEM_PHOTO: (
        {UserRole.KITCHEN},
        {"image/jpeg", "image/png", "image/webp"},
        5 * 1024 * 1024,  # 5 MB
        "public/kitchens/menu",
    ),
    UploadPurpose.REVIEW_PHOTO: (
        {UserRole.CUSTOMER},
        {"image/jpeg", "image/png", "image/webp"},
        5 * 1024 * 1024,  # 5 MB
        "public/reviews",
    ),
}


class PresignedUploadRequest(BaseModel):
    purpose: UploadPurpose
    content_type: str = Field(min_length=3, max_length=100)
    file_size_bytes: int = Field(gt=0)


class PresignedUploadResponse(BaseModel):
    file_key: str
    upload_url: str
    method: str
    headers: dict[str, str]
    expires_in: int
    public_url: str | None = None


@router.post("/presign", response_model=PresignedUploadResponse, status_code=status.HTTP_201_CREATED)
async def create_presigned_upload(
    body: PresignedUploadRequest,
    user: User = Depends(get_current_user),
):
    """Issue a scoped presigned PUT URL with server-owned key prefix, MIME allowlist, and size ceiling."""
    allowed_roles, allowed_mimes, max_bytes, prefix = _PURPOSE_RULES[body.purpose]
    if user.role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Role '{user.role.value}' is not permitted to upload '{body.purpose.value}' files",
        )

    content_type = body.content_type.strip().lower()
    if content_type not in allowed_mimes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported content_type '{content_type}'. Allowed: {sorted(allowed_mimes)}",
        )
    if body.file_size_bytes > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB",
        )

    ext = _CONTENT_TYPE_EXT[content_type]
    file_key = f"{prefix}/{user.id}/{uuid.uuid4().hex}.{ext}"

    presigned = get_storage_provider().create_presigned_upload(
        file_key=file_key,
        content_type=content_type,
        max_bytes=max_bytes,
    )
    return PresignedUploadResponse(
        file_key=presigned.file_key,
        upload_url=presigned.upload_url,
        method=presigned.method,
        headers=presigned.headers,
        expires_in=presigned.expires_in,
        public_url=presigned.public_url,
    )
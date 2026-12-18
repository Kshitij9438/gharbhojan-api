import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.idempotency import IdempotencyKey

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(slots=True)
class IdempotencyClaim:
    record: IdempotencyKey | None = None
    replay_response: JSONResponse | None = None


def validate_idempotency_key(raw_key: str | None) -> str | None:
    if raw_key is None:
        return None
    cleaned = raw_key.strip()
    if not _IDEMPOTENCY_KEY_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency-Key must be 1-128 characters using letters, digits, '.', '_', ':', or '-'",
        )
    return cleaned


def compute_request_hash(body: BaseModel | dict[str, Any]) -> str:
    payload = body.model_dump(mode="json") if isinstance(body, BaseModel) else body
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_existing_record(existing: IdempotencyKey, request_hash: str) -> JSONResponse:
    if existing.request_hash != request_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used with a different request payload",
        )
    if existing.status_code is None or existing.response_body is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A request with this Idempotency-Key is currently in progress",
        )
    return JSONResponse(
        status_code=existing.status_code,
        content=existing.response_body,
        headers={"X-Idempotency-Replayed": "true"},
    )


async def claim_idempotency_key(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    endpoint: str,
    raw_key: str | None,
    body: BaseModel | dict[str, Any],
    ttl_hours: int | None = None,
) -> IdempotencyClaim:
    """
    Validate and claim a scoped Idempotency-Key inside the active transaction.
    Returns either a replay JSONResponse or an uncommitted IdempotencyKey row to populate before commit.
    """
    key = validate_idempotency_key(raw_key)
    if key is None:
        return IdempotencyClaim()

    request_hash = compute_request_hash(body)
    now = datetime.now(UTC)

    existing = (
        await db.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.user_id == user_id,
                IdempotencyKey.endpoint == endpoint,
                IdempotencyKey.key == key,
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        if existing.expires_at > now:
            return IdempotencyClaim(replay_response=_resolve_existing_record(existing, request_hash))
        await db.delete(existing)
        await db.flush()

    ttl = ttl_hours if ttl_hours is not None else settings.idempotency_ttl_hours
    record = IdempotencyKey(
        user_id=user_id,
        endpoint=endpoint,
        key=key,
        request_hash=request_hash,
        expires_at=now + timedelta(hours=ttl),
    )

    try:
        async with db.begin_nested():
            db.add(record)
            await db.flush()
    except IntegrityError as exc:
        raced = (
            await db.execute(
                select(IdempotencyKey).where(
                    IdempotencyKey.user_id == user_id,
                    IdempotencyKey.endpoint == endpoint,
                    IdempotencyKey.key == key,
                )
            )
        ).scalar_one_or_none()
        if raced is not None and raced.expires_at > now:
            return IdempotencyClaim(replay_response=_resolve_existing_record(raced, request_hash))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A request with this Idempotency-Key is currently in progress",
        ) from exc

    return IdempotencyClaim(record=record)


def complete_idempotency_record(
    record: IdempotencyKey | None,
    *,
    status_code: int,
    response_body: dict[str, Any],
) -> None:
    """Stamp final status code and serialized response body onto the claimed record prior to commit."""
    if record is None:
        return
    record.status_code = status_code
    record.response_body = response_body


async def purge_expired_idempotency_keys(db: AsyncSession, *, now_utc: datetime | None = None) -> int:
    """Delete expired idempotency records; called periodically by the arq maintenance cron."""
    cutoff = now_utc or datetime.now(UTC)
    result = await db.execute(
        delete(IdempotencyKey)
        .where(IdempotencyKey.expires_at <= cutoff)
        .returning(IdempotencyKey.id)
    )
    return len(result.scalars().all())
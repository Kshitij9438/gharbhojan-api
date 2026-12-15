from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.models import (
    Kitchen,
    Order,
    OrderStatus,
    Review,
    SupportTicket,
    TicketStatus,
    User,
    UserRole,
)
from app.schemas.slice4 import (
    ReviewCreateRequest,
    ReviewOut,
    TicketCreateRequest,
    TicketOut,
    TicketResolveRequest,
)

router = APIRouter(tags=["reviews_and_support"])


# --- Reviews (FR-073 to FR-075; NO kitchen-owner reply endpoint) ---
@router.post("/reviews", response_model=ReviewOut, status_code=status.HTTP_201_CREATED)
async def create_review(
    body: ReviewCreateRequest,
    customer: User = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    order = (
        await db.execute(select(Order).where(Order.id == body.order_id, Order.customer_id == customer.id))
    ).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != OrderStatus.DELIVERED:
        raise HTTPException(
            status_code=403,
            detail="Reviews can only be submitted after an order is delivered",
        )

    existing = (await db.execute(select(Review).where(Review.order_id == order.id))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="This order has already been reviewed")

    review = Review(
        order_id=order.id,
        customer_id=customer.id,
        kitchen_id=order.kitchen_id,
        rating=body.rating,
        comment=body.comment,
        photo_url=body.photo_url,
    )
    db.add(review)
    await db.flush()

    # Recalculate kitchen average rating
    avg_val, cnt_val = (
        await db.execute(
            select(func.avg(Review.rating), func.count(Review.id)).where(Review.kitchen_id == order.kitchen_id)
        )
    ).one()
    kitchen = (await db.execute(select(Kitchen).where(Kitchen.id == order.kitchen_id))).scalar_one()
    kitchen.rating_avg = Decimal(str(avg_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    kitchen.review_count = int(cnt_val)

    await db.commit()
    await db.refresh(review)
    return review


@router.get("/reviews/kitchen/{kitchen_id}", response_model=list[ReviewOut])
async def list_kitchen_reviews(kitchen_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    rows = (
        await db.execute(
            select(Review).where(Review.kitchen_id == kitchen_id).order_by(Review.created_at.desc())
        )
    ).scalars().all()
    return list(rows)


# --- Support Tickets (FR-076 to FR-078) ---
@router.post("/support/tickets", response_model=TicketOut, status_code=status.HTTP_201_CREATED)
async def create_ticket(
    body: TicketCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ticket = SupportTicket(
        ticket_code=f"SUP-{secrets.token_hex(3).upper()}",
        requester_id=user.id,
        **body.model_dump(),
    )
    db.add(ticket)
    await db.commit()
    await db.refresh(ticket)
    return ticket


@router.get("/support/tickets", response_model=list[TicketOut])
async def list_tickets(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(SupportTicket).order_by(SupportTicket.created_at.desc())
    if user.role not in (UserRole.SUPPORT, UserRole.ADMIN):
        stmt = stmt.where(SupportTicket.requester_id == user.id)
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


@router.post("/support/tickets/{ticket_id}/resolve", response_model=TicketOut)
async def update_or_resolve_ticket(
    ticket_id: uuid.UUID,
    body: TicketResolveRequest,
    staff: User = Depends(require_roles(UserRole.SUPPORT, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    ticket = (await db.execute(select(SupportTicket).where(SupportTicket.id == ticket_id))).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Support ticket not found")

    ticket.status = body.status
    ticket.assigned_staff_id = staff.id
    ticket.resolution_note = body.resolution_note
    if body.status == TicketStatus.RESOLVED:
        ticket.resolved_at = datetime.now(timezone.utc)

    record_audit(
        db,
        actor=staff,
        action=f"support_ticket.{body.status.value}",
        target_type="support_ticket",
        target_id=str(ticket.id),
        reason=body.resolution_note,
    )
    await db.commit()
    await db.refresh(ticket)
    return ticket
import secrets
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.audit import record_audit
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.models import (
    Kitchen,
    Order,
    OrderStatus,
    Review,
    SupportTicket,
    SupportTicketNote,
    TicketStatus,
    User,
    UserRole,
)
from app.schemas.patch3 import TicketDetailOut, TicketNoteCreate, TicketNoteOut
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
    if body.order_id is not None and user.role not in (UserRole.SUPPORT, UserRole.ADMIN):
        order = (await db.execute(select(Order).where(Order.id == body.order_id))).scalar_one_or_none()
        if not order:
            raise HTTPException(status_code=404, detail="Referenced order not found")
        if user.role == UserRole.CUSTOMER and order.customer_id != user.id:
            raise HTTPException(status_code=403, detail="Cannot open a ticket for another customer's order")
        if user.role == UserRole.KITCHEN:
            kitchen = (await db.execute(select(Kitchen).where(Kitchen.owner_id == user.id))).scalar_one_or_none()
            if not kitchen or order.kitchen_id != kitchen.id:
                raise HTTPException(status_code=403, detail="Cannot open a ticket for another kitchen's order")
    if body.kitchen_id is not None:
        kitchen_exists = (await db.execute(select(Kitchen.id).where(Kitchen.id == body.kitchen_id))).scalar_one_or_none()
        if not kitchen_exists:
            raise HTTPException(status_code=404, detail="Referenced kitchen not found")
    if body.review_id is not None:
        review_exists = (await db.execute(select(Review.id).where(Review.id == body.review_id))).scalar_one_or_none()
        if not review_exists:
            raise HTTPException(status_code=404, detail="Referenced review not found")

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
    status_filter: TicketStatus | None = Query(default=None, alias="status"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(SupportTicket).order_by(SupportTicket.created_at.desc())
    if user.role not in (UserRole.SUPPORT, UserRole.ADMIN):
        stmt = stmt.where(SupportTicket.requester_id == user.id)
    if status_filter:
        stmt = stmt.where(SupportTicket.status == status_filter)
    rows = (await db.execute(stmt)).scalars().all()
    return list(rows)


@router.get("/support/tickets/{ticket_id}", response_model=TicketDetailOut)
async def get_ticket_detail(
    ticket_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ticket = (
        await db.execute(
            select(SupportTicket)
            .where(SupportTicket.id == ticket_id)
            .options(selectinload(SupportTicket.notes))
        )
    ).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Support ticket not found")

    is_staff = user.role in (UserRole.SUPPORT, UserRole.ADMIN)
    if not is_staff and ticket.requester_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")

    visible_notes = [n for n in ticket.notes if is_staff or not n.is_internal]
    base = TicketOut.model_validate(ticket).model_dump()
    return TicketDetailOut(**base, notes=[TicketNoteOut.model_validate(n) for n in visible_notes])


@router.post("/support/tickets/{ticket_id}/notes", response_model=TicketNoteOut, status_code=status.HTTP_201_CREATED)
async def add_ticket_note(
    ticket_id: uuid.UUID,
    body: TicketNoteCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ticket = (await db.execute(select(SupportTicket).where(SupportTicket.id == ticket_id))).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Support ticket not found")

    is_staff = user.role in (UserRole.SUPPORT, UserRole.ADMIN)
    if not is_staff and ticket.requester_id != user.id:
        raise HTTPException(status_code=403, detail="Access denied")
    if body.is_internal and not is_staff:
        raise HTTPException(status_code=403, detail="Only support or admin staff can add internal notes")

    note = SupportTicketNote(
        ticket_id=ticket.id,
        author_id=user.id,
        author_role=user.role.value,
        body=body.body,
        is_internal=body.is_internal,
    )
    db.add(note)
    await db.commit()
    await db.refresh(note)
    return note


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
        ticket.resolved_at = datetime.now(UTC)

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


@router.get("/support/search")
async def support_case_search(
    phone: str | None = None,
    order_code: str | None = None,
    reason: str = Query(default="Support case investigation", min_length=3, max_length=300),
    staff: User = Depends(require_roles(UserRole.SUPPORT, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    """FR-078: Search orders and tickets by customer phone or order code with mandatory access auditing."""
    if not phone and not order_code:
        raise HTTPException(status_code=422, detail="Provide at least 'phone' or 'order_code'")

    matched_user: User | None = None
    orders: list[Order] = []
    tickets: list[SupportTicket] = []

    if phone:
        matched_user = (await db.execute(select(User).where(User.phone == phone))).scalar_one_or_none()
        if matched_user:
            orders = list(
                (
                    await db.execute(
                        select(Order).where(Order.customer_id == matched_user.id).order_by(Order.created_at.desc()).limit(20)
                    )
                ).scalars().all()
            )
            tickets = list(
                (
                    await db.execute(
                        select(SupportTicket)
                        .where(SupportTicket.requester_id == matched_user.id)
                        .order_by(SupportTicket.created_at.desc())
                        .limit(20)
                    )
                ).scalars().all()
            )

    if order_code:
        code_order = (
            await db.execute(select(Order).where(Order.order_code == order_code.strip().upper()))
        ).scalar_one_or_none()
        if code_order and all(o.id != code_order.id for o in orders):
            orders.insert(0, code_order)
        if code_order:
            code_tickets = (
                await db.execute(select(SupportTicket).where(SupportTicket.order_id == code_order.id))
            ).scalars().all()
            for t in code_tickets:
                if all(existing.id != t.id for existing in tickets):
                    tickets.append(t)

    record_audit(
        db,
        actor=staff,
        action="support.case_search",
        target_type="support_lookup",
        target_id=order_code or phone or "unknown",
        reason=reason,
        details={"phone": phone, "order_code": order_code, "orders_found": len(orders)},
    )
    await db.commit()

    return {
        "user": (
            {"id": str(matched_user.id), "full_name": matched_user.full_name, "phone": matched_user.phone, "role": matched_user.role.value}
            if matched_user
            else None
        ),
        "orders": [
            {
                "id": str(o.id),
                "order_code": o.order_code,
                "status": o.status.value,
                "payment_status": o.payment_status.value,
                "total_amount": str(o.total_amount),
                "created_at": o.created_at.isoformat(),
            }
            for o in orders
        ],
        "tickets": [TicketOut.model_validate(t).model_dump() for t in tickets],
    }
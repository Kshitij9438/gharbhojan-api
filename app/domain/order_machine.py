from datetime import UTC, datetime, timedelta

from app.models.orders import Order, OrderStatus, PaymentMethod, PaymentStatus, PlatformConfig
from app.models.users import User


class DomainRuleError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def utcnow() -> datetime:
    return datetime.now(UTC)


def customer_cancel_before_acceptance(order: Order, now: datetime) -> None:
    # FR-066 & FR-067: Allowed only before kitchen acceptance (including unpaid payment_pending orders)
    if order.status not in (OrderStatus.PAYMENT_PENDING, OrderStatus.WAITING_ACCEPTANCE):
        raise DomainRuleError(
            "CANCEL_NOT_ALLOWED",
            "Customer cancellation is only permitted before kitchen acceptance.",
        )
    order.status = OrderStatus.CANCELLED
    order.failure_reason = "Cancelled by customer before kitchen acceptance"


def kitchen_accept(order: Order, cfg: PlatformConfig, now: datetime) -> bool:
    """Returns True if payment is already satisfied (e.g. subscription order in manual-accept mode)."""
    if order.status != OrderStatus.WAITING_ACCEPTANCE:
        raise DomainRuleError("INVALID_STATE", f"Cannot accept order in state '{order.status}'")
    # FR-036 & NFR-004: Authoritative server-clock check
    if now > order.acceptance_deadline_at:
        order.status = OrderStatus.REJECTED
        order.failure_reason = "2-minute kitchen acceptance window expired"
        raise DomainRuleError("ACCEPTANCE_EXPIRED", "Order expired after 2-minute kitchen window.")

    order.accepted_at = now
    # Bug 3: Subscription orders with verified UPI or selected COD skip PAYMENT_PENDING
    if order.payment_status in (PaymentStatus.PAID, PaymentStatus.COD_SELECTED):
        order.status = OrderStatus.PAYMENT_CONFIRMED
        order.payment_deadline_at = None
        return True

    # FR-044 & BR-008: Payment requested only after kitchen acceptance
    order.status = OrderStatus.PAYMENT_PENDING
    order.payment_deadline_at = now + timedelta(seconds=cfg.upi_payment_seconds)
    return False


def kitchen_reject(order: Order, reason: str) -> None:
    if order.status != OrderStatus.WAITING_ACCEPTANCE:
        raise DomainRuleError("INVALID_STATE", f"Cannot reject order in state '{order.status}'")
    order.status = OrderStatus.REJECTED
    order.failure_reason = reason


def assert_payment_window_open(order: Order, now: datetime) -> None:
    if order.status != OrderStatus.PAYMENT_PENDING:
        raise DomainRuleError(
            "INVALID_STATE",
            f"Payment selection is only allowed in 'payment_pending' (current: '{order.status}')",
        )
    if order.payment_deadline_at and now > order.payment_deadline_at:
        order.status = OrderStatus.CANCELLED
        order.payment_status = PaymentStatus.EXPIRED
        order.failure_reason = "5-minute payment window expired"
        raise DomainRuleError("PAYMENT_WINDOW_EXPIRED", "5-minute payment window has expired.")


def validate_cod_eligibility(
    order: Order,
    customer: User,
    completed_orders_count: int,
    cfg: PlatformConfig,
    now: datetime,
) -> None:
    # FR-095 & BR-027: Configurable COD safeguards
    if order.total_amount > cfg.max_cod_amount:
        raise DomainRuleError(
            "COD_LIMIT_EXCEEDED",
            f"COD is not available for orders above ₹{cfg.max_cod_amount}. Please pay via UPI.",
            status_code=400,
        )
    if cfg.cod_require_prepaid_first_order and completed_orders_count == 0:
        raise DomainRuleError(
            "COD_NEW_CUSTOMER_BLOCKED",
            "First order must be prepaid via UPI.",
            status_code=400,
        )
    if customer.cod_suspended_until and customer.cod_suspended_until > now:
        raise DomainRuleError(
            "COD_SUSPENDED",
            "COD is temporarily unavailable due to prior refused or failed COD deliveries.",
            status_code=400,
        )


def kitchen_start_preparing(order: Order) -> None:
    # FR-094 & BR-026: Hard gate — no prep until UPI verified or COD selected
    if order.status != OrderStatus.PAYMENT_CONFIRMED or order.payment_status not in (
        PaymentStatus.PAID,
        PaymentStatus.COD_SELECTED,
    ):
        raise DomainRuleError(
            "PAYMENT_REQUIRED",
            "Cannot start preparation until UPI payment is verified or COD is selected.",
        )
    order.status = OrderStatus.PREPARING


def kitchen_mark_ready(order: Order) -> None:
    if order.status != OrderStatus.PREPARING:
        raise DomainRuleError("INVALID_STATE", "Only an order in 'preparing' can be marked ready.")
    order.status = OrderStatus.READY_FOR_PICKUP


def kitchen_cancel_post_acceptance(order: Order, reason: str) -> bool:
    """FR-069: Post-acceptance kitchen cancel returns True if a paid UPI refund must be created."""
    if order.status not in (
        OrderStatus.PAYMENT_PENDING,
        OrderStatus.PAYMENT_CONFIRMED,
        OrderStatus.PREPARING,
    ) or (order.status == OrderStatus.PAYMENT_PENDING and order.accepted_at is None):
        raise DomainRuleError("INVALID_STATE", f"Kitchen cannot cancel order in state '{order.status}'")
    order.status = OrderStatus.CANCELLED
    order.failure_reason = f"Cancelled by kitchen: {reason}"
    return order.payment_method == PaymentMethod.UPI and order.payment_status == PaymentStatus.PAID
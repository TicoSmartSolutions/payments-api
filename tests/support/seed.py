"""Direct insertion of orders in a given state (the Arrange of tests that start mid-flow).

``seed_order`` writes the aggregate with the ORM models, bypassing the services, so a test can
begin with an expired order, a PIX waiting for payment or an order already being settled (items
in any status) without replaying the whole flow.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.domain.attempt_state import AttemptStatus
from app.domain.order_state import DEBT_RELEASING_STATUSES
from app.models import Order, OrderItem, PaymentAttempt
from vehicle_debts_common.contracts.debts import InternalDebt
from vehicle_debts_common.contracts.enums import (
    ItemStatus,
    OrderStatus,
    PaymentForm,
    PaymentOption,
)
from vehicle_debts_common.db import SessionFactory, session_scope

from tests.support.builders import (
    NOW,
    PIX_CODE,
    PLATE,
    PROTOCOL,
    TOTAL_BASE,
    build_fine,
    build_ipva,
)

PIX_TOTAL = Decimal("2238.13")
EXPIRY = timedelta(minutes=30)


@dataclass(frozen=True, slots=True)
class AttemptSeed:
    """A payment attempt to insert. ``idempotency_key`` defaults to a unique value."""

    status: AttemptStatus = AttemptStatus.PENDENTE
    method: PaymentForm = PaymentForm.PIX
    installments: int | None = None
    gateway: str | None = None
    gateway_payment_id: str | None = None
    amount: Decimal = PIX_TOTAL
    status_reason: str | None = None
    pix_code: str | None = None
    next_gateway: str | None = None
    idempotency_key: str | None = None
    attempt_id: uuid.UUID | None = None

    @classmethod
    def pix_waiting(cls, gateway_payment_id: str = "pay-pix") -> "AttemptSeed":
        """A PIX that was issued and waits for the customer to pay."""

        return cls(
            status=AttemptStatus.PIX_PENDENTE,
            gateway="pix-gateway",
            gateway_payment_id=gateway_payment_id,
            pix_code=PIX_CODE,
        )


async def seed_order(
    session_factory: SessionFactory,
    *,
    status: OrderStatus = OrderStatus.AGUARDANDO_PAGAMENTO,
    protocol: str = PROTOCOL,
    plate: str = PLATE,
    option: PaymentOption = PaymentOption.TOTAL,
    debts: Sequence[InternalDebt] | None = None,
    attempts: Sequence[AttemptSeed] | None = None,
    item_status: ItemStatus = ItemStatus.PENDENTE,
    holds_debt: bool | None = None,
    created_at: datetime = NOW,
    expires_at: datetime | None = None,
    paid_at: datetime | None = None,
    total_amount: Decimal = PIX_TOTAL,
    base_amount: Decimal = TOTAL_BASE,
) -> uuid.UUID:
    """Inserts an order with its items and attempts and returns the order id.

    Args:
        session_factory: Factory of database sessions.
        status: Status of the order.
        protocol: Protocol of the search.
        plate: Plate of the vehicle.
        option: Chosen payment option.
        debts: Debts of the items (default: the IPVA and the fine of the acceptance numbers).
        attempts: Attempts, oldest first (default: one pending PIX attempt).
        item_status: Status given to every item.
        holds_debt: Whether the items hold their debt (default: ``False`` for the statuses that
            release it, ``True`` otherwise).
        created_at: Creation instant.
        expires_at: Expiry instant (default: 30 minutes after ``created_at``).
        paid_at: Instant of the payment, when paid.
        total_amount: Amount the customer pays.
        base_amount: Sum of the updated amounts.
    """

    keeps_debt = status not in DEBT_RELEASING_STATUSES if holds_debt is None else holds_debt
    order = Order(
        id=uuid.uuid4(),
        protocol_id=protocol,
        plate=plate,
        option=option,
        status=status,
        base_amount=base_amount,
        total_amount=total_amount,
        provider_responded_at=created_at,
        expires_at=expires_at if expires_at is not None else created_at + EXPIRY,
        paid_at=paid_at,
        created_at=created_at,
        updated_at=created_at,
    )
    order.items = [
        OrderItem(
            id=uuid.uuid4(),
            position=position,
            plate=plate,
            debt_type=debt.type,
            due_date=debt.due_date,
            original_amount=debt.original_amount,
            updated_amount=debt.updated_amount,
            fetcher=debt.fetcher,
            family=debt.family,
            holds_debt=keeps_debt,
            status=item_status,
            created_at=created_at,
            updated_at=created_at,
        )
        for position, debt in enumerate(debts or [build_ipva(), build_fine()], 1)
    ]
    order.attempts = [
        PaymentAttempt(
            id=seed.attempt_id or uuid.uuid4(),
            sequence=sequence,
            idempotency_key=seed.idempotency_key or f"seed-{uuid.uuid4()}",
            request_fingerprint="seed-fingerprint",
            method=seed.method,
            installments=seed.installments,
            gateway=seed.gateway,
            amount=seed.amount,
            status=seed.status,
            status_reason=seed.status_reason,
            gateway_payment_id=seed.gateway_payment_id,
            pix_code=seed.pix_code,
            next_gateway=seed.next_gateway,
            created_at=created_at,
            updated_at=created_at,
        )
        for sequence, seed in enumerate(attempts or [AttemptSeed()], 1)
    ]
    async with session_scope(session_factory) as session:
        session.add(order)

    return order.id

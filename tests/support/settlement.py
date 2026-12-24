"""Starting points and messages of the settlement tests (bills, settlements and item retries).

* ``start_settlement`` pays a PIX order through the real consumer, so the first item really starts
  (``GERANDO_BOLETO`` with its ``request_id`` and the ``bills.requested`` in the outbox);
* ``seed_settling_order`` inserts an order already ``EM_LIQUIDACAO`` with the items in any status,
  and ``update_item`` adjusts the columns of one item (counters, bill, schedule);
* the envelope builders write the messages the workers send back (``bills.completed``,
  ``settlement.completed``) and the scheduled ``payments.item.retry``.
"""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from app.commands.base import ItemCommand
from app.domain.attempt_state import AttemptStatus
from app.models import BillRawResponse, Order, OrderItem
from app.repository import OrderRepository
from app.wiring import OrderFlow
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.debts import InternalDebt
from vehicle_debts_common.contracts.enums import (
    BillStatus,
    ItemStatus,
    OrderStatus,
    PaymentStatus,
    RetryStep,
    SettlementResult,
)
from vehicle_debts_common.contracts.events import (
    BILLS_COMPLETED,
    PAYMENT_STATUS_CHANGED,
    PAYMENTS_ITEM_RETRY,
    SETTLEMENT_COMPLETED,
    BillsCompletedData,
    ItemRetryData,
    PaymentStatusChangedData,
    RawResponse,
    SettlementCompletedData,
)
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import FETCHER, NOW
from tests.support.seed import AttemptSeed, seed_order

PIX_GATEWAY: Final = "pix-gateway"
PIX_PAYMENT_ID: Final = "pay-pix"
BARCODE: Final = "34191790010104351004791020150008291070026000"
BILL_AMOUNT: Final = Decimal("1800.00")
CHANGED_AMOUNT: Final = Decimal("1950.00")
BANK: Final = "bank-a"
RECEIPT: Final = "receipt-0001"
FIRST_POSITION: Final = 1
SECOND_POSITION: Final = 2
BODY: Final = '{"valor": "1800.00"}'


def raw_response(attempt: int = 1, fetcher: str = FETCHER) -> RawResponse:
    """A raw answer of the provider, as the bill worker reports it."""

    return RawResponse(
        fetcher=fetcher,
        attempt=attempt,
        status_code=200,
        content_type="application/json",
        body=BODY,
        received_at=NOW,
    )


def payment_confirmed(order_id: uuid.UUID) -> Envelope:
    """The webhook that says the PIX of ``start_settlement`` was paid."""

    data = PaymentStatusChangedData(
        order_id=str(order_id),
        gateway=PIX_GATEWAY,
        gateway_payment_id=PIX_PAYMENT_ID,
        status=PaymentStatus.PAID,
    )

    return Envelope.create(PAYMENT_STATUS_CHANGED, data.to_data())


def bills_completed(
    item_id: uuid.UUID,
    request_id: str,
    status: BillStatus = BillStatus.ISSUED,
    *,
    barcode: str | None = None,
    amount: Decimal | None = None,
    fetcher: str | None = None,
    raw_responses: Sequence[RawResponse] = (),
    event_id: uuid.UUID | None = None,
) -> Envelope:
    """``bills.completed`` with the given answer of the bill worker."""

    data = BillsCompletedData(
        request_id=request_id,
        item_id=str(item_id),
        status=status,
        barcode=barcode,
        amount=amount,
        fetcher=fetcher,
        raw_responses=list(raw_responses),
    )

    return Envelope.create(BILLS_COMPLETED, data.to_data(), event_id=event_id)


def bill_issued(
    item_id: uuid.UUID,
    request_id: str,
    *,
    amount: Decimal = BILL_AMOUNT,
    fetcher: str = FETCHER,
    raw_responses: Sequence[RawResponse] = (),
    event_id: uuid.UUID | None = None,
) -> Envelope:
    """``bills.completed`` of an issued bill."""

    return bills_completed(
        item_id,
        request_id,
        BillStatus.ISSUED,
        barcode=BARCODE,
        amount=amount,
        fetcher=fetcher,
        raw_responses=raw_responses,
        event_id=event_id,
    )


def settlement_completed(
    item_id: uuid.UUID,
    attempt: int,
    result: SettlementResult,
    *,
    bank: str | None = None,
    receipt: str | None = None,
    retry_at: datetime | None = None,
    reason: str | None = None,
    event_id: uuid.UUID | None = None,
) -> Envelope:
    """``settlement.completed`` with the given answer of the bank worker."""

    data = SettlementCompletedData(
        item_id=str(item_id),
        attempt=attempt,
        result=result,
        bank=bank,
        receipt=receipt,
        retry_at=retry_at,
        reason=reason,
    )

    return Envelope.create(SETTLEMENT_COMPLETED, data.to_data(), event_id=event_id)


def settled(item_id: uuid.UUID, attempt: int = 1, *, event_id: uuid.UUID | None = None) -> Envelope:
    """``settlement.completed`` saying that the bank paid."""

    return settlement_completed(
        item_id, attempt, SettlementResult.SETTLED, bank=BANK, receipt=RECEIPT, event_id=event_id
    )


def item_retry(
    item_id: uuid.UUID | str,
    step: RetryStep,
    attempt: int,
    *,
    event_id: uuid.UUID | None = None,
) -> Envelope:
    """``payments.item.retry``, the scheduled retry of a step."""

    data = ItemRetryData(item_id=str(item_id), step=step, attempt=attempt)

    return Envelope.create(PAYMENTS_ITEM_RETRY, data.to_data(), event_id=event_id)


async def start_settlement(
    flow: OrderFlow,
    session_factory: SessionFactory,
    debts: Sequence[InternalDebt] | None = None,
) -> uuid.UUID:
    """Pays a PIX order through the real consumer and returns its id (first item generating)."""

    order_id = await seed_order(
        session_factory,
        debts=debts,
        attempts=[AttemptSeed.pix_waiting(PIX_PAYMENT_ID)],
    )
    await flow.payment_status_consumer.handle(payment_confirmed(order_id))

    return order_id


async def seed_settling_order(
    session_factory: SessionFactory,
    statuses: Sequence[ItemStatus] = (ItemStatus.PENDENTE, ItemStatus.PENDENTE),
    *,
    order_status: OrderStatus = OrderStatus.EM_LIQUIDACAO,
) -> uuid.UUID:
    """Inserts a paid order whose items (by position) have the given statuses."""

    order_id = await seed_order(
        session_factory,
        status=order_status,
        paid_at=NOW,
        attempts=[AttemptSeed(status=AttemptStatus.APROVADA)],
    )
    for position, status in enumerate(statuses, FIRST_POSITION):
        await update_item(session_factory, order_id, position, status=status)

    return order_id


async def update_item(
    session_factory: SessionFactory, order_id: uuid.UUID, position: int, **fields: Any
) -> None:
    """Sets columns of the item at ``position`` (counters, bill, schedule, status...)."""

    async with session_scope(session_factory) as session:
        await session.execute(
            update(OrderItem)
            .where(OrderItem.order_id == order_id, OrderItem.position == position)
            .values(**fields)
        )


async def get_item(
    session_factory: SessionFactory, order_id: uuid.UUID, position: int = FIRST_POSITION
) -> OrderItem:
    """Reads the item at ``position`` of the order straight from the database."""

    async with session_scope(session_factory) as session:
        order = await OrderRepository(session).get_order(order_id)

    assert order is not None, f"Order {order_id} not found."

    return order.items[position - FIRST_POSITION]


async def raw_response_rows(session_factory: SessionFactory) -> list[BillRawResponse]:
    """Reads the stored raw bill responses (oldest first)."""

    async with session_scope(session_factory) as session:
        result = await session.execute(select(BillRawResponse).order_by(BillRawResponse.id))

        return list(result.scalars())


async def run_in_order[T](
    session_factory: SessionFactory,
    order_id: uuid.UUID,
    action: Callable[[AsyncSession, Order], Awaitable[T]],
) -> T:
    """Runs an action in one transaction over the order locked ``FOR UPDATE`` and commits."""

    async with session_scope(session_factory) as session:
        order = await OrderRepository(session).get_order(order_id, for_update=True)
        assert order is not None, f"Order {order_id} not found."

        return await action(session, order)


async def execute_command(
    session_factory: SessionFactory,
    command: ItemCommand,
    order_id: uuid.UUID,
    position: int = FIRST_POSITION,
) -> list[StatusChanged]:
    """Executes an item command on the item at ``position`` in its own committed transaction."""

    async def action(session: AsyncSession, order: Order) -> list[StatusChanged]:
        return await command.execute(session, order, order.items[position - FIRST_POSITION])

    return await run_in_order(session_factory, order_id, action)

"""Command that asks the fetchers for the bill of an item (``bills.requested``, RN-17)."""

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.contracts.events import BILLS_REQUESTED, BillDebt, BillsRequestedData
from vehicle_debts_common.events_bus import StatusChanged
from vehicle_debts_common.messaging.ports import Envelope
from vehicle_debts_common.outbox import OutboxWriter

from app.commands.base import clear_retry
from app.domain.item_state import ItemStateMachine
from app.models import Order, OrderItem


class GenerateBillCommand:
    """Starts a bill attempt: ``PENDENTE`` or ``AGENDADO`` (no bill yet) -> ``GERANDO_BOLETO``.

    Every attempt has its own ``request_id`` (stored in the item), so the answer of an old
    attempt can be told apart and ignored. The request carries the family of the fetcher that
    found the debt, because the bill must come from the same family (RN-17).
    """

    step = RetryStep.BILL

    def __init__(self, writer: OutboxWriter, items: ItemStateMachine, clock: Clock) -> None:
        """Creates the command.

        Args:
            writer: Outbox writer (``bills.requested`` goes out with the status change).
            items: State machine of the item.
            clock: Real clock (``occurred_at`` of the event).
        """

        self._writer = writer
        self._items = items
        self._clock = clock

    def is_runnable(self, item: OrderItem) -> bool:
        """Returns whether the item waits to start (``PENDENTE``) or to retry the bill."""

        if item.status is ItemStatus.PENDENTE:
            return True

        return item.status is ItemStatus.AGENDADO and item.retry_step is RetryStep.BILL

    async def execute(
        self, session: AsyncSession, order: Order, item: OrderItem
    ) -> list[StatusChanged]:
        """Moves the item to ``GERANDO_BOLETO`` and writes ``bills.requested`` to the outbox.

        Raises:
            InvalidTransitionError: If the item cannot start a bill from its status.
        """

        event = self._items.transition(item, ItemStatus.GERANDO_BOLETO)
        clear_retry(item)
        item.bill_attempts += 1
        item.bill_request_id = build_bill_request_id(item)

        data = BillsRequestedData(
            request_id=item.bill_request_id,
            order_id=str(order.id),
            item_id=str(item.id),
            protocol_id=order.protocol_id,
            plate=item.plate,
            family=item.family,
            debt=BillDebt(
                type=item.debt_type,
                original_amount=item.original_amount,
                due_date=item.due_date,
            ),
        )
        envelope = Envelope.create(BILLS_REQUESTED, data.to_data(), occurred_at=self._clock.now())
        await self._writer.add(session, BILLS_REQUESTED, envelope, routing_key=order.protocol_id)

        return [event]


def build_bill_request_id(item: OrderItem) -> str:
    """Returns the id of the current bill attempt: unique per item and attempt number."""

    return f"{item.id}-bill-{item.bill_attempts}"

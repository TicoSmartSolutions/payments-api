"""Command that asks the settlement worker to pay the bill of an item (``settlement.requested``)."""

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.contracts.events import SETTLEMENT_REQUESTED, SettlementRequestedData
from vehicle_debts_common.events_bus import StatusChanged
from vehicle_debts_common.messaging.ports import Envelope
from vehicle_debts_common.outbox import OutboxWriter

from app.commands.base import clear_retry
from app.domain.item_state import ItemStateMachine
from app.models import Order, OrderItem


class SettleItemCommand:
    """Starts a settlement attempt: ``PRONTO`` (or ``AGENDADO`` with a bill) -> ``LIQUIDANDO``.

    ``settlement_id`` is always the ``item_id``: the worker uses it as the idempotency key of the
    bank payment, so no attempt ever creates a new key, even when the previous outcome is
    uncertain (RN-16). The routing key is the protocol, which keeps every settlement of a
    protocol in the same queue of the worker.
    """

    step = RetryStep.SETTLEMENT

    def __init__(self, writer: OutboxWriter, items: ItemStateMachine, clock: Clock) -> None:
        """Creates the command.

        Args:
            writer: Outbox writer (``settlement.requested`` goes out with the status change).
            items: State machine of the item.
            clock: Real clock (``occurred_at`` of the event).
        """

        self._writer = writer
        self._items = items
        self._clock = clock

    def is_runnable(self, item: OrderItem) -> bool:
        """Returns whether the item has a bill to pay and waits to start or to retry."""

        if item.barcode is None or item.bill_amount is None:
            return False

        if item.status is ItemStatus.PRONTO:
            return True

        return item.status is ItemStatus.AGENDADO and item.retry_step is RetryStep.SETTLEMENT

    async def execute(
        self, session: AsyncSession, order: Order, item: OrderItem
    ) -> list[StatusChanged]:
        """Moves the item to ``LIQUIDANDO`` and writes ``settlement.requested`` to the outbox.

        Raises:
            ValueError: If the item has no bill (a bug: the bill comes before the settlement).
            InvalidTransitionError: If the item cannot start a settlement from its status.
        """

        if item.barcode is None or item.bill_amount is None:
            raise ValueError(f"Item {item.id} has no bill to settle.")

        events = self._move_to_settling(item)
        clear_retry(item)
        item.settlement_attempts += 1

        data = SettlementRequestedData(
            settlement_id=str(item.id),
            order_id=str(order.id),
            item_id=str(item.id),
            protocol_id=order.protocol_id,
            debt_type=item.debt_type,
            amount=item.bill_amount,
            barcode=item.barcode,
            attempt=item.settlement_attempts,
        )
        envelope = Envelope.create(
            SETTLEMENT_REQUESTED, data.to_data(), occurred_at=self._clock.now()
        )
        await self._writer.add(
            session, SETTLEMENT_REQUESTED, envelope, routing_key=order.protocol_id
        )

        return events

    def _move_to_settling(self, item: OrderItem) -> list[StatusChanged]:
        """Goes through ``PRONTO`` when the item comes back from a schedule."""

        events: list[StatusChanged] = []
        if item.status is ItemStatus.AGENDADO:
            events.append(self._items.transition(item, ItemStatus.PRONTO))

        events.append(self._items.transition(item, ItemStatus.LIQUIDANDO))

        return events

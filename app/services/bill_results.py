"""Applies ``bills.completed`` to the item (RF-17, RN-17).

The answer is applied only when it belongs to the **current** bill attempt (same ``request_id``),
the item is still ``GERANDO_BOLETO`` and the order is ``EM_LIQUIDACAO``. Anything else is an
answer of an old attempt or of an incompatible state and is ignored. The raw responses are
audit data, so they are stored whenever the item exists, even for an ignored answer.

* ``ISSUED``          -> bill stored, item ``PRONTO`` and the settlement starts right away;
* ``AMOUNT_CHANGED``  -> ``MANUAL`` (the debt is not the one the customer paid for);
* ``ALREADY_PAID``    -> ``MANUAL`` (nothing to settle, a person checks the money);
* ``FAILED``          -> reschedule the bill with a wait, ``MANUAL`` when attempts run out.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import BillStatus, ItemStatus, OrderStatus, RetryStep
from vehicle_debts_common.contracts.events import BillsCompletedData
from vehicle_debts_common.events_bus import StatusChanged

from app.commands.base import ItemCommand
from app.commands.reschedule import ItemRescheduler
from app.domain.item_state import ItemStateMachine
from app.domain.reasons import ReasonCode
from app.models import IDENTIFIER_MAX_LENGTH, Order, OrderItem
from app.repository import OrderRepository
from app.services.item_context import ItemUpdate, LockedItem, fit_column, lock_item
from app.services.order_progress import OrderProgress

logger = logging.getLogger(__name__)

# Final answers of the provider that send the item to MANUAL, with the reason of each.
MANUAL_BILL_REASONS = {
    BillStatus.AMOUNT_CHANGED: ReasonCode.BILL_AMOUNT_CHANGED,
    BillStatus.ALREADY_PAID: ReasonCode.BILL_ALREADY_PAID,
}


class BillResults:
    """Handler of the bill answers."""

    def __init__(
        self,
        items: ItemStateMachine,
        settle_item: ItemCommand,
        rescheduler: ItemRescheduler,
        progress: OrderProgress,
    ) -> None:
        """Creates the handler.

        Args:
            items: State machine of the item.
            settle_item: Command that starts the settlement of an issued bill.
            rescheduler: Retry policy of the bill step.
            progress: Queue of the items of the order (next item, order closing).
        """

        self._items = items
        self._settle_item = settle_item
        self._rescheduler = rescheduler
        self._progress = progress

    async def apply(self, session: AsyncSession, data: BillsCompletedData) -> ItemUpdate:
        """Applies one answer inside the consumer's transaction.

        Returns:
            The status changes to publish after the commit.
        """

        locked = await lock_item(session, data.item_id)
        if locked is None:
            logger.warning("bill_result_for_unknown_item", extra={"request_id": data.request_id})
            return ItemUpdate()

        await OrderRepository(session).add_raw_responses(
            locked.item, data.request_id, data.raw_responses
        )
        if not _is_current_attempt(locked, data):
            logger.info(
                "bill_result_ignored",
                extra={
                    "request_id": data.request_id,
                    "item_status": locked.item.status.value,
                    "order_status": locked.order.status.value,
                },
            )
            return ItemUpdate(locked.order.protocol_id)

        events = await self._apply_current(session, locked, data)

        return ItemUpdate(locked.order.protocol_id, events)

    async def _apply_current(
        self, session: AsyncSession, locked: LockedItem, data: BillsCompletedData
    ) -> list[StatusChanged]:
        """Applies the answer of the current attempt by its status."""

        order, item = locked.order, locked.item
        if data.status is BillStatus.ISSUED:
            return await self._start_settlement(session, order, item, data)

        if data.status is BillStatus.FAILED:
            events = await self._rescheduler.reschedule(
                session, order, item, RetryStep.BILL, ReasonCode.BILL_PROVIDER_UNAVAILABLE
            )
            # Attempts exhausted leaves the item final, so the queue must move on.
            events.extend(await self._progress.advance(session, order))

            return events

        return await self._send_to_manual(session, order, item, data)

    async def _start_settlement(
        self, session: AsyncSession, order: Order, item: OrderItem, data: BillsCompletedData
    ) -> list[StatusChanged]:
        """Stores the issued bill and asks for its settlement."""

        item.barcode = data.barcode
        item.bill_amount = data.amount
        item.bill_fetcher = fit_column(data.fetcher, IDENTIFIER_MAX_LENGTH)
        events = [self._items.transition(item, ItemStatus.PRONTO)]
        events.extend(await self._settle_item.execute(session, order, item))

        return events

    async def _send_to_manual(
        self, session: AsyncSession, order: Order, item: OrderItem, data: BillsCompletedData
    ) -> list[StatusChanged]:
        """The debt changed or is already paid: the item waits for a person, the queue moves."""

        item.bill_amount = data.amount
        item.bill_fetcher = fit_column(data.fetcher, IDENTIFIER_MAX_LENGTH)
        events = [self._items.transition(item, ItemStatus.MANUAL, MANUAL_BILL_REASONS[data.status])]
        events.extend(await self._progress.advance(session, order))

        return events


def _is_current_attempt(locked: LockedItem, data: BillsCompletedData) -> bool:
    """Returns whether the answer fits the item's current bill attempt and states."""

    return (
        locked.order.status is OrderStatus.EM_LIQUIDACAO
        and locked.item.status is ItemStatus.GERANDO_BOLETO
        and locked.item.bill_request_id == data.request_id
    )

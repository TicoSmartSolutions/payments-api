"""Queue of the items of an order, one at a time (RN-14, decision 15), and the order closing.

* An order that just got paid starts its first item (lowest ``position``, i.e. earliest due date).
* When an item is final (``LIQUIDADO`` or ``MANUAL``) the next ``PENDENTE`` item starts.
* ``AGENDADO`` holds the queue: while any item is in progress, no other item starts.
* When every item is final, the order closes: ``LIQUIDADO`` or ``PENDENCIA_MANUAL`` (section 9.4).

The service is also the in-transaction observer of "order paid" (``OrderPaidNotifier``): the first
item starts atomically with the payment confirmation, so a paid order always starts settling.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus
from vehicle_debts_common.events_bus import StatusChanged

from app.commands.base import ItemCommand
from app.domain.item_state import has_item_in_progress
from app.domain.order_state import OrderStateMachine, resolve_order_outcome
from app.domain.reasons import ReasonCode
from app.models import Order, OrderItem


class OrderProgress:
    """Moves an order forward after its payment or after an item became final."""

    def __init__(self, orders: OrderStateMachine, generate_bill: ItemCommand) -> None:
        """Creates the service.

        Args:
            orders: State machine of the order.
            generate_bill: Command that starts the bill of the next item.
        """

        self._orders = orders
        self._generate_bill = generate_bill

    async def on_order_paid(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """``OrderPaidObserver``: starts the first item of the order that was just paid."""

        return await self.advance(session, order)

    async def advance(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """Starts the next item, or closes the order when every item is final.

        Safe to call again: it does nothing while an item is in progress, so a repeated call
        (redelivered message, retried transaction) never starts a second item.

        Args:
            session: Session of the transaction (the caller commits).
            order: The order, locked with ``get_order(for_update=True)``.

        Returns:
            The status changes to publish after the commit.
        """

        if order.status is not OrderStatus.EM_LIQUIDACAO:
            return []

        if has_item_in_progress(item.status for item in order.items):
            return []

        next_item = _next_pending_item(order)
        if next_item is not None:
            return await self._generate_bill.execute(session, order, next_item)

        return self._close(order)

    def _close(self, order: Order) -> list[StatusChanged]:
        """Closes the order when every item is final; otherwise there is nothing to do."""

        outcome = resolve_order_outcome(item.status for item in order.items)
        if outcome is None:
            return []

        reason = ReasonCode.ITEMS_NEED_REVIEW if outcome is OrderStatus.PENDENCIA_MANUAL else None

        return [self._orders.transition(order, outcome, reason)]


def _next_pending_item(order: Order) -> OrderItem | None:
    """Returns the first item (by position) that has not started yet."""

    pending = (item for item in order.items if item.status is ItemStatus.PENDENTE)

    return min(pending, key=lambda item: item.position, default=None)

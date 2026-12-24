"""Confirmation of a payment: the order goes to ``EM_LIQUIDACAO`` and the settlement starts.

One place decides what a confirmed payment does to an order, whatever told us about it (card
approval in the checkout answer, PIX webhook), so the rules of RN-13 are not duplicated:

* ``AGUARDANDO_PAGAMENTO`` -> ``EM_LIQUIDACAO``.
* ``EXPIRADO`` (a PIX paid after the order expired is never ignored): take the debts again; free
  -> ``EM_LIQUIDACAO``; held by another order -> ``PENDENCIA_MANUAL`` (the money was received and
  the settlement cannot run, so a person decides). Each debt is taken on its own: a conflicting
  one never leaves the others unblocked (RN-12).
* any other status: nothing to do (already confirmed, refused or finished).
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.events_bus import StatusChanged

from app.domain.order_state import OrderStateMachine
from app.domain.reasons import ReasonCode
from app.models import Order
from app.observers import OrderPaidNotifier
from app.repository import OrderRepository

logger = logging.getLogger(__name__)


class PaymentConfirmation:
    """Applies a confirmed payment to an order inside the caller's transaction."""

    def __init__(
        self, orders: OrderStateMachine, notifier: OrderPaidNotifier, clock: Clock
    ) -> None:
        """Creates the service.

        Args:
            orders: State machine of the order.
            notifier: In-transaction observers of a paid order (the settlement start, T-25).
            clock: Real clock (``paid_at``).
        """

        self._orders = orders
        self._notifier = notifier
        self._clock = clock

    async def confirm(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """Moves a locked order after a confirmed payment.

        Args:
            session: Session of the transaction (the caller commits).
            order: The order, locked with ``get_order(for_update=True)``.

        Returns:
            The status changes to publish after the commit (empty when nothing changed).
        """

        if order.status is OrderStatus.AGUARDANDO_PAGAMENTO:
            return await self._start_settlement(session, order, reason=None)

        if order.status is OrderStatus.EXPIRADO:
            return await self._confirm_expired(session, order)

        logger.info("payment_confirmation_ignored", extra={"order_status": order.status.value})

        return []

    async def _confirm_expired(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """Takes the debts of an expired order again, or sends it to manual handling."""

        self._mark_paid(order)
        conflicts = await OrderRepository(session).reclaim_debts(order)
        if conflicts == 0:
            return await self._start_settlement(session, order, reason=ReasonCode.PAID_AFTER_EXPIRY)

        # The debts that could be taken stay blocked; only the conflicting ones stay free (RN-12).
        logger.warning("paid_after_expiry_debt_taken", extra={"conflicting_items": conflicts})

        return [
            self._orders.transition(
                order, OrderStatus.PENDENCIA_MANUAL, ReasonCode.DEBT_IN_ANOTHER_ORDER
            )
        ]

    async def _start_settlement(
        self, session: AsyncSession, order: Order, reason: str | None
    ) -> list[StatusChanged]:
        """Moves the order to ``EM_LIQUIDACAO`` and lets the observers start the settlement."""

        self._mark_paid(order)
        events = [self._orders.transition(order, OrderStatus.EM_LIQUIDACAO, reason)]
        events.extend(await self._notifier.notify(session, order))

        return events

    def _mark_paid(self, order: Order) -> None:
        """Records the first confirmation instant."""

        if order.paid_at is None:
            order.paid_at = self._clock.now()

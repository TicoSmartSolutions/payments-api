"""Expiry of unpaid orders (RN-13, RN-19): schedules the expiry and applies it.

Every order writes a delayed ``payments.order.expiry`` event in the outbox in the same transaction
that creates it, so an order never exists without its expiry. When the event arrives:

* the order is still ``AGUARDANDO_PAGAMENTO`` and its time is over -> ``EXPIRADO`` (frees the
  debts) and its open PIX attempts become ``EXPIRADA``;
* it arrives before the time (clock skew, redelivery) -> it is scheduled again for ``expires_at``;
* the time is over but an attempt is still ``PENDENTE`` (unknown outcome: the customer may have
  been charged) -> it is scheduled again shortly, so the reconciliation of the attempt decides
  first (``AttemptReconciliation``); a PIX waiting for the payment (``PIX_PENDENTE``) is not
  protected, it expires with the order;
* the order has any other status (paid, refused...) -> nothing to do.

A PIX paid after this still confirms the order (``PaymentConfirmation``).
"""

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.contracts.events import PAYMENTS_ORDER_EXPIRY, OrderExpiryData
from vehicle_debts_common.events_bus import StatusChanged
from vehicle_debts_common.messaging.ports import Envelope
from vehicle_debts_common.outbox import OutboxWriter

from app.domain.attempt_state import AttemptStateMachine, AttemptStatus
from app.domain.order_state import OrderStateMachine
from app.domain.reasons import ReasonCode
from app.models import Order
from app.repository import OrderRepository

logger = logging.getLogger(__name__)

PENDING_ATTEMPT_RECHECK_SECONDS = 60
"""Wait before looking again at an order whose time is over but has an unresolved attempt."""


class OrderExpiry:
    """Schedules and applies the expiry of orders."""

    def __init__(
        self,
        writer: OutboxWriter,
        orders: OrderStateMachine,
        attempts: AttemptStateMachine,
        clock: Clock,
    ) -> None:
        """Creates the service.

        Args:
            writer: Outbox writer (the expiry is a delayed event).
            orders: State machine of the order.
            attempts: State machine of the payment attempt.
            clock: Real clock (``expires_at`` is compared with the real instant).
        """

        self._writer = writer
        self._orders = orders
        self._attempts = attempts
        self._clock = clock

    async def schedule(
        self, session: AsyncSession, order_id: uuid.UUID, protocol_id: str, at: datetime
    ) -> None:
        """Writes the delayed expiry event in the caller's transaction."""

        data = OrderExpiryData(order_id=str(order_id))
        envelope = Envelope.create(PAYMENTS_ORDER_EXPIRY, data.to_data())
        await self._writer.add(
            session, PAYMENTS_ORDER_EXPIRY, envelope, routing_key=protocol_id, deliver_at=at
        )

    async def expire(self, session: AsyncSession, order_id: uuid.UUID) -> list[StatusChanged]:
        """Handles the expiry event of an order inside the consumer's transaction.

        Returns:
            The status changes to publish after the commit.
        """

        order = await OrderRepository(session).get_order(order_id, for_update=True)
        if order is None or order.status is not OrderStatus.AGUARDANDO_PAGAMENTO:
            return []

        if self._clock.now() < order.expires_at:
            await self.schedule(session, order.id, order.protocol_id, order.expires_at)
            return []

        if _has_unknown_outcome(order):
            # The customer may have been charged: the reconciliation decides, expiring now could
            # release the debts of a paid order. Look again after it had time to run.
            logger.warning("order_expiry_postponed", extra={"order_id": str(order.id)})
            recheck_at = self._clock.now() + timedelta(seconds=PENDING_ATTEMPT_RECHECK_SECONDS)
            await self.schedule(session, order.id, order.protocol_id, recheck_at)
            return []

        return self._expire_order(order)

    def _expire_order(self, order: Order) -> list[StatusChanged]:
        """Moves the order and its open PIX attempts to the expired statuses."""

        events = [self._orders.transition(order, OrderStatus.EXPIRADO, ReasonCode.ORDER_EXPIRED)]
        for attempt in order.attempts:
            if attempt.status is AttemptStatus.PIX_PENDENTE:
                events.append(
                    self._attempts.transition(
                        attempt, AttemptStatus.EXPIRADA, ReasonCode.ORDER_EXPIRED
                    )
                )

        return events


def _has_unknown_outcome(order: Order) -> bool:
    """Whether an attempt may have charged the customer without us knowing yet.

    Only ``PENDENTE`` counts. A ``PIX_PENDENTE`` attempt is a PIX legitimately waiting for the
    payment (the code was issued and nothing was charged), so it keeps expiring with the order.
    """

    return any(attempt.status is AttemptStatus.PENDENTE for attempt in order.attempts)

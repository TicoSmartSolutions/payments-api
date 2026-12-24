"""Applies ``payment.status_changed`` (PIX confirmation or chargeback) to the order (RF-14, RN-13).

The gateway webhook can arrive before the charge answer is stored (the attempt still has no
``gateway_payment_id``). Dropping the event would lose a payment, so an unknown payment id raises
``PaymentNotFoundYetError``: the transaction rolls back, the broker redelivers with a pause and,
by then, the answer is stored. After the delivery limit the message goes to the DLQ for a person
to look at, which is the right place for a payment that never matches an order.
"""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import PaymentStatus
from vehicle_debts_common.contracts.events import PaymentStatusChangedData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.logging import log_context
from vehicle_debts_common.messaging.ports import Envelope

from app.domain.attempt_state import AttemptStateMachine, AttemptStatus
from app.models import Order, PaymentAttempt
from app.observers import publish_status_changes
from app.repository import OrderRepository
from app.services.payment_confirmation import PaymentConfirmation

logger = logging.getLogger(__name__)

CONSUMER_NAME = "payments-api.payment.status_changed"

# A PIX can be confirmed while waiting, or after the order expired (RN-13). Any other attempt
# status means the payment was already applied (or never was a PIX): a repeat must do nothing.
CONFIRMABLE_ATTEMPT_STATUSES = frozenset({AttemptStatus.PIX_PENDENTE, AttemptStatus.EXPIRADA})


class PaymentNotFoundYetError(LookupError):
    """The gateway payment id matches no stored attempt (yet): retry the delivery."""


class PaymentOrderMismatchError(ValueError):
    """The event names another order than the one that owns the payment id."""


class PaymentStatusConsumer:
    """Consumer of ``payments-api.payment.status_changed``."""

    def __init__(
        self,
        session_factory: SessionFactory,
        inbox: Inbox,
        confirmation: PaymentConfirmation,
        attempts: AttemptStateMachine,
        publisher: DomainEventPublisher,
        clock: Clock,
    ) -> None:
        """Creates the consumer.

        Args:
            session_factory: Factory of database sessions.
            inbox: Records processed events (idempotent consumer).
            confirmation: Applies a confirmed payment to the order.
            attempts: State machine of the payment attempt.
            publisher: Publisher of the in-memory status change events (after the commit).
            clock: Real clock (``chargeback_at``).
        """

        self._session_factory = session_factory
        self._inbox = inbox
        self._confirmation = confirmation
        self._attempts = attempts
        self._publisher = publisher
        self._clock = clock

    async def handle(self, envelope: Envelope) -> None:
        """Processes one event once; raises when it must be redelivered."""

        data = PaymentStatusChangedData.model_validate(envelope.data)
        events: list[StatusChanged] = []
        protocol_ids: list[str] = []

        async def effect(session: AsyncSession) -> None:
            order, attempt = await self._find(session, data)
            protocol_ids.append(order.protocol_id)
            with log_context(protocol_id=order.protocol_id, gateway=data.gateway):
                events.extend(await self._apply(session, data, order, attempt))

        processed = await self._inbox.process(
            self._session_factory, CONSUMER_NAME, envelope, effect
        )
        if processed:
            publish_status_changes(self._publisher, events, protocol_ids[0])

    async def _find(
        self, session: AsyncSession, data: PaymentStatusChangedData
    ) -> tuple[Order, PaymentAttempt]:
        """Returns the locked order that owns the gateway payment id, with that attempt.

        Raises:
            PaymentNotFoundYetError: If no attempt has the payment id (yet).
            PaymentOrderMismatchError: If the payment belongs to another order than the event's.
        """

        repository = OrderRepository(session)
        found = await repository.find_order_by_gateway_payment(data.gateway_payment_id)
        if found is None:
            raise PaymentNotFoundYetError(data.gateway_payment_id)

        if str(found.id) != data.order_id:
            raise PaymentOrderMismatchError(data.gateway_payment_id)

        order = await repository.get_order(uuid.UUID(data.order_id), for_update=True)
        if order is None:
            raise PaymentNotFoundYetError(data.gateway_payment_id)

        attempt = next(
            item for item in order.attempts if item.gateway_payment_id == data.gateway_payment_id
        )

        return order, attempt

    async def _apply(
        self,
        session: AsyncSession,
        data: PaymentStatusChangedData,
        order: Order,
        attempt: PaymentAttempt,
    ) -> list[StatusChanged]:
        """Applies a confirmation or records a chargeback."""

        if data.status is PaymentStatus.CHARGEBACK:
            self._record_chargeback(order)
            return []

        if attempt.status not in CONFIRMABLE_ATTEMPT_STATUSES:
            logger.info(
                "payment_confirmation_repeated", extra={"attempt_status": attempt.status.value}
            )
            return []

        events = [self._attempts.transition(attempt, AttemptStatus.APROVADA)]
        events.extend(await self._confirmation.confirm(session, order))

        return events

    def _record_chargeback(self, order: Order) -> None:
        """Records the chargeback without changing the status (it needs a person, RN-15)."""

        if order.chargeback_at is None:
            order.chargeback_at = self._clock.now()

        logger.warning("chargeback_received", extra={"order_status": order.status.value})

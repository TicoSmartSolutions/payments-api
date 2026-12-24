"""New payment attempt of an existing order: ``POST /pedidos/{id}/pagamentos`` (RF-13, RN-19).

Used when the previous attempt got ``next_gateway`` (the customer tokenizes the card again on
another gateway), when it was unavailable, or when the customer changes the payment method while
the order still waits. The order is locked, so two simultaneous requests cannot both create an
attempt, and no attempt is created while another one could still charge: a second charge for the
same order would be a double payment.
"""

import logging
import uuid
from dataclasses import dataclass

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.logging import log_context

from app.domain.attempt_state import AttemptStatus
from app.domain.order_state import PAYABLE_STATUSES
from app.errors import OrderNotFoundError, OrderNotPayableError, PaymentInProgressError
from app.models import Order
from app.repository import DuplicateIdempotencyKeyError, OrderRepository
from app.services.attempt_factory import build_attempt
from app.services.attempt_reconciliation import AttemptReconciliation
from app.services.get_order import GetOrderFacade
from app.services.idempotency import IdempotentCharges, StoredAttempt
from app.services.payment_request import PaymentRequest, request_fingerprint
from app.services.pricing import PaymentPricer

logger = logging.getLogger(__name__)

PAY_SCOPE = "pay_order"

# While an attempt is in one of these statuses another one could charge the customer twice.
BLOCKING_ATTEMPT_STATUSES = frozenset(
    {AttemptStatus.PENDENTE, AttemptStatus.PIX_PENDENTE, AttemptStatus.APROVADA}
)


@dataclass(frozen=True, slots=True)
class PayOrderCommand:
    """A customer request to pay an existing order.

    Attributes:
        idempotency_key: ``Idempotency-Key`` header.
        order_id: Order to pay.
        payment: How to pay.
    """

    idempotency_key: str
    order_id: uuid.UUID
    payment: PaymentRequest

    def fingerprint(self) -> str:
        """Returns the hash that identifies this request body (scoped to the order)."""

        return request_fingerprint(
            f"{PAY_SCOPE}:{self.order_id}", payment=self.payment.fingerprint_parts()
        )


class PayOrderFacade:
    """Creates a new payment attempt for an order that still waits for payment."""

    def __init__(
        self,
        session_factory: SessionFactory,
        charges: IdempotentCharges,
        reconciliation: AttemptReconciliation,
        pricer: PaymentPricer,
        reader: GetOrderFacade,
        clock: Clock,
    ) -> None:
        """Creates the facade.

        Args:
            session_factory: Factory of database sessions.
            charges: Idempotent replay and charge of attempts.
            reconciliation: Schedules the lookup that resolves the attempt if it stays
                ``PENDENTE``.
            pricer: Prices the order with the chosen payment method.
            reader: Reloads the order to answer.
            clock: Real clock.
        """

        self._session_factory = session_factory
        self._charges = charges
        self._reconciliation = reconciliation
        self._pricer = pricer
        self._reader = reader
        self._clock = clock

    async def pay(self, command: PayOrderCommand) -> Order:
        """Creates the attempt (or resumes the one of the same key) and charges it.

        Returns:
            The order after the charge (see ``CreateOrderFacade.create`` for a checkout timeout).

        Raises:
            OrderNotFoundError: Unknown order (404).
            OrderNotPayableError: The order is not waiting for payment or its time is over (409).
            PaymentInProgressError: Another attempt is pending, waiting for PIX or approved (409).
            InvalidPaymentError: Installments out of the allowed range (422).
            IdempotencyKeyReusedError: The key was used with another request (422).
        """

        fingerprint = command.fingerprint()
        stored = await self._charges.find(command.idempotency_key, fingerprint)
        if stored is None:
            stored = await self._place_attempt(command, fingerprint)

        with log_context(protocol_id=stored.protocol_id):
            await self._charges.charge_if_pending(stored, command.payment)

        return await self._reader.get(command.order_id)

    async def _place_attempt(self, command: PayOrderCommand, fingerprint: str) -> StoredAttempt:
        """Stores the next attempt; a concurrent request with the same key resumes that one."""

        try:
            return await self._store_attempt(command, fingerprint)
        except DuplicateIdempotencyKeyError:
            stored = await self._charges.find(command.idempotency_key, fingerprint)
            if stored is None:
                raise

            return stored

    async def _store_attempt(self, command: PayOrderCommand, fingerprint: str) -> StoredAttempt:
        """Checks the order accepts a payment and inserts the attempt, with the order locked."""

        async with session_scope(self._session_factory) as session:
            repository = OrderRepository(session)
            order = await repository.get_order(command.order_id, for_update=True)
            if order is None:
                raise OrderNotFoundError

            self._ensure_payable(order)
            now = self._clock.now()
            amount = self._pricer.price(order.base_amount, command.payment, order.protocol_id)
            attempt = build_attempt(
                order_id=order.id,
                sequence=max(item.sequence for item in order.attempts) + 1,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
                payment=command.payment,
                amount=amount,
                now=now,
            )
            await repository.add_attempt(attempt)
            await self._reconciliation.schedule(session, attempt.id, order.id, order.protocol_id)
            order.total_amount = amount
            order.updated_at = now

        logger.info(
            "attempt_created",
            extra={"order_id": str(order.id), "attempt_sequence": attempt.sequence},
        )

        return StoredAttempt(order.id, order.protocol_id, attempt.id, attempt.status, amount)

    def _ensure_payable(self, order: Order) -> None:
        """Rejects an order that is not waiting for payment or already has a live attempt."""

        if order.status not in PAYABLE_STATUSES or self._clock.now() >= order.expires_at:
            raise OrderNotPayableError(order.protocol_id)

        if any(attempt.status in BLOCKING_ATTEMPT_STATUSES for attempt in order.attempts):
            raise PaymentInProgressError(order.protocol_id)

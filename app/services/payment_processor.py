"""Sends a payment attempt to the checkout and applies the answer (RF-12, RF-13, RN-19, RN-21).

The attempt is already stored (``PENDENTE``, committed) when this runs. The checkout call happens
**outside any transaction**, so a slow card gateway never holds a database connection or a lock.
Then a short transaction locks the order, re-reads the attempt and applies the answer
(``CheckoutOutcomeApplier``: approved, PIX pending, declined or gateway unavailable).

An outcome that is unknown (timeout, network, 5xx, a ``payment_outcome_unknown`` answer, or **any**
error of a resend, which may have reached the gateway before) changes nothing: the attempt stays
``PENDENTE``. It is resolved without the customer by ``AttemptReconciliation`` (a lookup that never
charges, scheduled when the attempt was stored); a resend of the same request also calls the
checkout again with the same ``attempt_id``, which makes the repeat safe on its side. The card
token is not stored, so only the customer's resend can repeat a card charge.

The attempt status is checked again after locking the order: a concurrent resend or webhook may
have decided it first, and then this answer is dropped instead of overwriting it.
"""

import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal

from vehicle_debts_common.contracts.checkout import CheckoutRequest, CheckoutResponse
from vehicle_debts_common.contracts.enums import PaymentForm
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.logging import log_context

from app.clients.checkout import CheckoutCallError, CheckoutClient
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.observers import publish_status_changes
from app.repository import OrderRepository
from app.services.checkout_outcome import CheckoutOutcomeApplier
from app.services.payment_request import PaymentRequest

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChargeRequest:
    """What the processor needs to charge one stored attempt.

    Attributes:
        order_id: Order of the attempt.
        protocol_id: Protocol of the search (for the checkout and the logs).
        attempt_id: Id of the stored attempt: the idempotency key of the checkout.
        amount: Amount to charge (total with discount or interest).
        payment: How to pay (carries the card token, which is never stored or logged).
        resend: Whether the attempt may already have been sent to the checkout.
    """

    order_id: uuid.UUID
    protocol_id: str
    attempt_id: uuid.UUID
    amount: Decimal
    payment: PaymentRequest
    resend: bool = False


class PaymentProcessor:
    """Charges an attempt through the checkout and records the result."""

    def __init__(
        self,
        session_factory: SessionFactory,
        checkout: CheckoutClient,
        outcomes: CheckoutOutcomeApplier,
        publisher: DomainEventPublisher,
    ) -> None:
        """Creates the processor.

        Args:
            session_factory: Factory of database sessions.
            checkout: Client of ``checkout``.
            outcomes: Applies a checkout answer to the attempt and the order.
            publisher: Publisher of the in-memory status change events (after the commit).
        """

        self._session_factory = session_factory
        self._checkout = checkout
        self._outcomes = outcomes
        self._publisher = publisher

    async def charge(self, request: ChargeRequest) -> None:
        """Calls the checkout and stores the result; never raises for a checkout failure.

        Args:
            request: The stored attempt to charge.

        Raises:
            Exception: Only for infrastructure failures of this service (database, observers):
                the transaction rolls back and the attempt stays ``PENDENTE``.
        """

        with log_context(protocol_id=request.protocol_id):
            outcome = await self._call_checkout(request)
            if outcome is None:
                return

            events = await self._record(request, outcome)

        publish_status_changes(self._publisher, events, request.protocol_id)

    async def _call_checkout(
        self, request: ChargeRequest
    ) -> CheckoutResponse | CheckoutCallError | None:
        """Returns the answer, the known failure, or ``None`` when the outcome is unknown.

        On a resend every error is an unknown outcome: the first send may have reached the gateway,
        so an error that only describes this call (circuit open, 4xx) proves nothing about it.
        """

        try:
            response = await self._checkout.charge(_to_checkout_request(request))
        except CheckoutCallError as error:
            if request.resend or not error.outcome_known:
                logger.warning("checkout_outcome_unknown", extra={"reason": error.reason})
                return None

            logger.warning("checkout_call_failed", extra={"reason": error.reason})

            return error

        # The checkout answered, but could not tell whether the gateway charged: allowing a new
        # attempt now could charge the customer twice.
        if response.reason == ReasonCode.PAYMENT_OUTCOME_UNKNOWN:
            logger.warning("checkout_outcome_unknown", extra={"reason": response.reason})
            return None

        return response

    async def _record(
        self, request: ChargeRequest, outcome: CheckoutResponse | CheckoutCallError
    ) -> list[StatusChanged]:
        """Applies the answer in one transaction, with the order locked."""

        async with session_scope(self._session_factory) as session:
            order = await OrderRepository(session).get_order(request.order_id, for_update=True)
            attempt = order.find_attempt(request.attempt_id) if order is not None else None
            if order is None or attempt is None:
                logger.error("charge_result_without_order")
                return []

            if attempt.status is not AttemptStatus.PENDENTE:
                logger.info("charge_result_dropped", extra={"attempt_status": attempt.status.value})
                return []

            if isinstance(outcome, CheckoutCallError):
                return [
                    self._outcomes.mark_unavailable(attempt, None, _reason_of_call_error(outcome))
                ]

            return await self._outcomes.apply(session, order, attempt, outcome)


def _to_checkout_request(request: ChargeRequest) -> CheckoutRequest:
    """Builds the checkout request; the attempt id is its idempotency key."""

    payment = request.payment

    return CheckoutRequest(
        order_id=str(request.order_id),
        protocol_id=request.protocol_id,
        attempt_id=str(request.attempt_id),
        amount=request.amount,
        method=payment.form,
        installments=payment.installments if payment.form is PaymentForm.CARTAO_CREDITO else None,
        card_token=payment.card_token,
        gateway=payment.gateway,
        resend=request.resend,
    )


def _reason_of_call_error(error: CheckoutCallError) -> str:
    """Stored reason of a failure where the checkout certainly did not charge."""

    if error.reason == "circuit_open":
        return ReasonCode.CHECKOUT_UNAVAILABLE

    return ReasonCode.CHECKOUT_REJECTED

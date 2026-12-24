"""Applies a checkout answer to a payment attempt (and to the order when it decides it).

Shared by every path that learns the result of a charge: the answer of the charge itself
(``PaymentProcessor``) and the answer of the lookup that resolves an unknown outcome
(``AttemptReconciliation``). One place means both paths treat an answer exactly the same:

* ``APPROVED``            -> attempt ``APROVADA`` and the payment is confirmed;
* ``PENDING_PIX``         -> attempt ``PIX_PENDENTE`` with the code to show to the customer;
* ``DECLINED``            -> attempt ``RECUSADA`` and order ``RECUSADO`` (frees the debts);
* ``GATEWAY_UNAVAILABLE`` -> attempt ``INDISPONIVEL``; the order keeps waiting and the customer is
  told which gateway to tokenize on next (``next_gateway``, RN-19).

It runs inside the caller's transaction, with the order locked and the attempt ``PENDENTE``.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.checkout import CheckoutResponse
from vehicle_debts_common.contracts.enums import CheckoutStatus, OrderStatus
from vehicle_debts_common.events_bus import StatusChanged

from app.domain.attempt_state import AttemptStateMachine, AttemptStatus
from app.domain.order_state import OrderStateMachine
from app.domain.reasons import ReasonCode
from app.models import Order, PaymentAttempt
from app.services.payment_confirmation import PaymentConfirmation


class CheckoutOutcomeApplier:
    """Moves an attempt and its order according to a checkout answer."""

    def __init__(
        self,
        orders: OrderStateMachine,
        attempts: AttemptStateMachine,
        confirmation: PaymentConfirmation,
    ) -> None:
        """Creates the applier.

        Args:
            orders: State machine of the order.
            attempts: State machine of the payment attempt.
            confirmation: Applies a confirmed payment to the order.
        """

        self._orders = orders
        self._attempts = attempts
        self._confirmation = confirmation

    async def apply(
        self,
        session: AsyncSession,
        order: Order,
        attempt: PaymentAttempt,
        response: CheckoutResponse,
    ) -> list[StatusChanged]:
        """Applies a checkout answer to the attempt (and the order when it decides it).

        Returns:
            The status changes to publish after the commit.
        """

        attempt.gateway = response.gateway
        # Kept for every outcome: card chargebacks are matched to the order by this id.
        attempt.gateway_payment_id = response.gateway_payment_id
        match response.status:
            case CheckoutStatus.APPROVED:
                events = [self._attempts.transition(attempt, AttemptStatus.APROVADA)]
                events.extend(await self._confirmation.confirm(session, order))
                return events
            case CheckoutStatus.PENDING_PIX:
                return [self._wait_for_pix(attempt, response)]
            case CheckoutStatus.DECLINED:
                return self._decline(order, attempt, response)
            case CheckoutStatus.GATEWAY_UNAVAILABLE:
                return [
                    self.mark_unavailable(
                        attempt,
                        response.next_gateway,
                        response.reason or ReasonCode.CHECKOUT_UNAVAILABLE,
                    )
                ]

    def mark_unavailable(
        self, attempt: PaymentAttempt, next_gateway: str | None, reason: str
    ) -> StatusChanged:
        """The attempt did not charge: the customer may try again (RN-19)."""

        attempt.next_gateway = next_gateway

        return self._attempts.transition(attempt, AttemptStatus.INDISPONIVEL, reason)

    def _wait_for_pix(self, attempt: PaymentAttempt, response: CheckoutResponse) -> StatusChanged:
        """Stores the PIX code; the webhook will confirm (or the order expires)."""

        attempt.pix_code = response.pix_code
        attempt.pix_expires_at = response.expires_at

        return self._attempts.transition(attempt, AttemptStatus.PIX_PENDENTE)

    def _decline(
        self, order: Order, attempt: PaymentAttempt, response: CheckoutResponse
    ) -> list[StatusChanged]:
        """A declined payment refuses the order, unless it was already decided by something else."""

        events = [self._attempts.transition(attempt, AttemptStatus.RECUSADA, response.reason)]
        if order.status is OrderStatus.AGUARDANDO_PAGAMENTO:
            events.append(self._orders.transition(order, OrderStatus.RECUSADO, response.reason))

        return events

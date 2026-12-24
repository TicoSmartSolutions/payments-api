"""Idempotent charges (RF-13): the same ``Idempotency-Key`` never creates or charges twice.

The key is stored in the payment attempt together with the fingerprint of the request body.

* Same key, same body -> the stored attempt is found. If it is still ``PENDENTE`` (the previous
  request timed out or the service stopped before the answer was saved) the checkout is called
  again with the **same** ``attempt_id``, so the checkout answers the same result instead of
  charging twice. Any other status means the previous request already finished: nothing to redo.
* If the order can no longer be paid (expired, or not waiting for payment) the charging ``POST`` is
  never sent again, whatever the body: only the lookup runs (``AttemptReconciliation``), because
  a charge of an expired order would take the customer's money for an order that cannot be paid.
* Same key, different body -> 422 (a client bug that must not charge something else).
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.db import SessionFactory, session_scope

from app.domain.attempt_state import AttemptStatus
from app.domain.order_state import PAYABLE_STATUSES
from app.errors import IdempotencyKeyReusedError
from app.repository import OrderRepository
from app.services.attempt_reconciliation import AttemptReconciliation
from app.services.payment_processor import ChargeRequest, PaymentProcessor
from app.services.payment_request import PaymentRequest


@dataclass(frozen=True, slots=True)
class StoredAttempt:
    """The attempt a previous request created.

    ``payable`` is whether its order still accepts a charge (waiting for payment and not expired).
    """

    order_id: uuid.UUID
    protocol_id: str
    attempt_id: uuid.UUID
    status: AttemptStatus
    amount: Decimal
    resend: bool = False
    payable: bool = True


class IdempotentCharges:
    """Finds the attempt of an ``Idempotency-Key`` and charges it when still pending."""

    def __init__(
        self,
        session_factory: SessionFactory,
        processor: PaymentProcessor,
        reconciliation: AttemptReconciliation,
        clock: Clock,
    ) -> None:
        """Creates the service.

        Args:
            session_factory: Factory of database sessions.
            processor: Charges a stored attempt through the checkout.
            reconciliation: Looks a charge up without charging.
            clock: Real clock (``expires_at`` is compared with the real instant).
        """

        self._session_factory = session_factory
        self._processor = processor
        self._reconciliation = reconciliation
        self._clock = clock

    async def find(self, key: str, fingerprint: str) -> StoredAttempt | None:
        """Returns the attempt created with the key, or ``None`` for a new key.

        Raises:
            IdempotencyKeyReusedError: If the key was used with a different request.
        """

        async with session_scope(self._session_factory) as session:
            repository = OrderRepository(session)
            attempt = await repository.get_attempt_by_idempotency_key(key)
            if attempt is None:
                return None

            if attempt.request_fingerprint != fingerprint:
                raise IdempotencyKeyReusedError

            order = await repository.get_order(attempt.order_id)

        if order is None:
            return None

        return StoredAttempt(
            order_id=order.id,
            protocol_id=order.protocol_id,
            attempt_id=attempt.id,
            status=attempt.status,
            amount=attempt.amount,
            resend=True,
            payable=order.status in PAYABLE_STATUSES and self._clock.now() < order.expires_at,
        )

    async def charge_if_pending(self, stored: StoredAttempt, payment: PaymentRequest) -> None:
        """Calls the checkout for an attempt that has no answer yet; otherwise does nothing.

        An order that can no longer be paid is never charged: only the lookup runs.
        """

        if stored.status is not AttemptStatus.PENDENTE:
            return

        if not stored.payable:
            await self._reconciliation.resolve_now(stored.attempt_id)
            return

        await self._processor.charge(
            ChargeRequest(
                order_id=stored.order_id,
                protocol_id=stored.protocol_id,
                attempt_id=stored.attempt_id,
                amount=stored.amount,
                payment=payment,
                resend=stored.resend,
            )
        )

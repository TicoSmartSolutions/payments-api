"""Builds payment attempts (shared by the order creation and the new-attempt use case)."""

import uuid
from datetime import datetime
from decimal import Decimal

from vehicle_debts_common.tracing import current_trace_context

from app.domain.attempt_state import AttemptStatus
from app.models import PaymentAttempt
from app.services.payment_request import PaymentRequest


def current_trace_id() -> str | None:
    """Returns the trace id of the request being served, when there is one."""

    context = current_trace_context()

    return context.trace_id if context is not None else None


def build_attempt(
    *,
    order_id: uuid.UUID,
    sequence: int,
    idempotency_key: str,
    fingerprint: str,
    payment: PaymentRequest,
    amount: Decimal,
    now: datetime,
) -> PaymentAttempt:
    """Creates a ``PENDENTE`` attempt. The card token is deliberately not copied (RN-22).

    Args:
        order_id: Order of the attempt.
        sequence: Position among the attempts of the order, starting at 1.
        idempotency_key: ``Idempotency-Key`` of the customer request.
        fingerprint: Hash of the request body.
        payment: How the customer wants to pay.
        amount: Amount to charge.
        now: Creation instant.
    """

    return PaymentAttempt(
        id=uuid.uuid4(),
        order_id=order_id,
        sequence=sequence,
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        method=payment.form,
        installments=payment.installments,
        gateway=payment.gateway,
        amount=amount,
        status=AttemptStatus.PENDENTE,
        trace_id=current_trace_id(),
        created_at=now,
        updated_at=now,
    )

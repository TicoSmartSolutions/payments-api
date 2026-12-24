"""Consumer of the charge reconciliation: asks the checkout again about charges without answer."""

import uuid

import pytest
from app.consumers.attempt_reconcile import AttemptReconcileConsumer
from app.domain.attempt_state import AttemptStatus
from app.events import PAYMENTS_ATTEMPT_RECONCILE, AttemptReconcileData
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import approved, gateway_unavailable
from tests.support.database import load_order, outbox_rows
from tests.support.fakes import FakeCheckout
from tests.support.seed import AttemptSeed, seed_order

CARD_PENDING = AttemptSeed(method=PaymentForm.CARTAO_CREDITO, installments=6, gateway="gateway-a")


def _envelope(
    order_id: uuid.UUID,
    attempt_id: uuid.UUID,
    round_number: int = 1,
    event_id: uuid.UUID | None = None,
) -> Envelope:
    data = AttemptReconcileData(
        attempt_id=str(attempt_id), order_id=str(order_id), round=round_number
    )

    return Envelope.create(PAYMENTS_ATTEMPT_RECONCILE, data.to_data(), event_id=event_id)


@pytest.fixture
def consumer(flow: OrderFlow) -> AttemptReconcileConsumer:
    """The consumer of the charge reconciliation."""

    return flow.attempt_reconcile_consumer


async def _pending_card(session_factory: SessionFactory) -> tuple[uuid.UUID, uuid.UUID]:
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])

    return order_id, (await load_order(session_factory, order_id)).attempts[0].id


async def test_charge_found_as_approved_confirms_the_order(
    consumer: AttemptReconcileConsumer, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Quando o checkout informa que a cobrança do cartão foi aprovada, o pedido segue para liquidação."""
    # Arrange
    order_id, attempt_id = await _pending_card(session_factory)
    fake_checkout.on_lookup(approved("gateway-a", "pay-found"))

    # Act
    await consumer.handle(_envelope(order_id, attempt_id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert order.attempts[0].gateway_payment_id == "pay-found"
    assert len(fake_checkout.lookups) == 1


async def test_charge_still_unknown_schedules_the_next_round(
    consumer: AttemptReconcileConsumer, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout ainda não sabe da cobrança, uma nova conferência é agendada para a rodada seguinte."""
    # Arrange
    order_id, attempt_id = await _pending_card(session_factory)
    fake_checkout.on_lookup(gateway_unavailable(next_gateway=None, reason="payment_processing"))

    # Act
    await consumer.handle(_envelope(order_id, attempt_id, round_number=2))

    # Assert
    [row] = await outbox_rows(session_factory, PAYMENTS_ATTEMPT_RECONCILE)
    assert row["envelope"]["data"]["round"] == 3
    assert (await load_order(session_factory, order_id)).attempts[
        0
    ].status is AttemptStatus.PENDENTE


async def test_attempt_already_resolved_is_not_looked_up_again(
    consumer: AttemptReconcileConsumer, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se a cobrança já foi resolvida por outro caminho, o checkout nem é consultado."""
    # Arrange
    order_id = await seed_order(
        session_factory, attempts=[AttemptSeed(status=AttemptStatus.APROVADA)]
    )
    attempt_id = (await load_order(session_factory, order_id)).attempts[0].id

    # Act
    await consumer.handle(_envelope(order_id, attempt_id))

    # Assert
    assert fake_checkout.lookups == []
    assert await outbox_rows(session_factory, PAYMENTS_ATTEMPT_RECONCILE) == []


async def test_unknown_attempt_is_ignored(
    consumer: AttemptReconcileConsumer, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Uma conferência de cobrança que não existe é ignorada sem consultar o checkout."""
    # Arrange
    envelope = _envelope(uuid.uuid4(), uuid.uuid4())

    # Act
    await consumer.handle(envelope)

    # Assert
    assert fake_checkout.lookups == []


async def test_same_event_delivered_twice_schedules_only_one_next_round(
    consumer: AttemptReconcileConsumer, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se a mesma conferência chega duas vezes, só uma conferência seguinte é agendada."""
    # Arrange
    order_id, attempt_id = await _pending_card(session_factory)
    fake_checkout.on_lookup(
        gateway_unavailable(next_gateway=None, reason="payment_processing"),
        gateway_unavailable(next_gateway=None, reason="payment_processing"),
    )
    envelope = _envelope(order_id, attempt_id)
    await consumer.handle(envelope)

    # Act
    await consumer.handle(envelope)

    # Assert
    assert len(await outbox_rows(session_factory, PAYMENTS_ATTEMPT_RECONCILE)) == 1

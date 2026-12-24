"""Consumer of the order expiry: frees the debts of unpaid orders when their time is over."""

import uuid

import pytest
from app.consumers.order_expiry import OrderExpiryConsumer
from app.domain.attempt_state import AttemptStatus
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.contracts.events import PAYMENTS_ORDER_EXPIRY, OrderExpiryData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.clock import ControllableNow
from tests.support.database import load_order, outbox_rows
from tests.support.seed import AttemptSeed, seed_order

PIX_WAITING = AttemptSeed.pix_waiting()


def _envelope(order_id: uuid.UUID, event_id: uuid.UUID | None = None) -> Envelope:
    data = OrderExpiryData(order_id=str(order_id))

    return Envelope.create(PAYMENTS_ORDER_EXPIRY, data.to_data(), event_id=event_id)


@pytest.fixture
def consumer(flow: OrderFlow) -> OrderExpiryConsumer:
    """The consumer of the order expiry."""

    return flow.order_expiry_consumer


async def test_unpaid_order_expires_and_frees_its_debts(
    consumer: OrderExpiryConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Passados 30 minutos sem pagamento, o pedido expira, a espera do PIX acaba e os débitos ficam livres."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[PIX_WAITING])
    now.advance(minutes=31)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EXPIRADO
    assert order.attempts[0].status is AttemptStatus.EXPIRADA
    assert not any(item.holds_debt for item in order.items)


async def test_expiry_before_the_time_is_scheduled_again(
    consumer: OrderExpiryConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Se o aviso de expiração chega antes da hora, o pedido continua aguardando e o aviso é reagendado."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[PIX_WAITING])
    now.advance(minutes=10)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert len(await outbox_rows(session_factory, PAYMENTS_ORDER_EXPIRY)) == 1


async def test_paid_order_is_not_expired(
    consumer: OrderExpiryConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Um pedido que já foi pago não expira quando o aviso de expiração chega."""
    # Arrange
    order_id = await seed_order(session_factory, status=OrderStatus.EM_LIQUIDACAO)
    now.advance(minutes=31)

    # Act
    await consumer.handle(_envelope(order_id))

    # Assert
    assert (await load_order(session_factory, order_id)).status is OrderStatus.EM_LIQUIDACAO


async def test_same_expiry_event_delivered_twice_is_applied_once(
    consumer: OrderExpiryConsumer, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Se o mesmo aviso de expiração chega duas vezes, só a primeira vez é aplicada."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[PIX_WAITING])
    now.advance(minutes=10)
    envelope = _envelope(order_id)
    await consumer.handle(envelope)

    # Act
    await consumer.handle(envelope)

    # Assert
    assert len(await outbox_rows(session_factory, PAYMENTS_ORDER_EXPIRY)) == 1
